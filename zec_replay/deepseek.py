import json
import os
import ssl
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener, urlopen

from dotenv import dotenv_values

from .config import DISPLAY_ZONE, INTERVAL, PROJECT_DIR, SYMBOL
from .data import Candle
from .evidence import Breakout
from .price_action import describe_price_action

API_URL = "https://api.deepseek.com/chat/completions"
DEFAULT_MODEL = "deepseek-flash"
MAX_STRUCTURE_CHARS = 28
MAX_HIGHLIGHT_CHARS = 75
REVIEW_CACHE = PROJECT_DIR / "data" / "deepseek_reviews"
SYSTEM_PROMPT = f"""你在陪用户逐根复盘已收盘的 K 线。只使用给定窗口的 OHLCV 和可核对的数据，时间均为北京时间。
输出 JSON，只用四个字符串字段：structure、highlight、downside、upside。
structure 写当前走势的一句短语，优先说方向和形态，最多 {MAX_STRUCTURE_CHARS} 字。
highlight 只写一件值得注意的事，一句话，最多 {MAX_HIGHLIGHT_CHARS} 字。优先写有意义的突破、失守、回踩或节奏变化，并给出一处关键依据。
没有足够重要的变化时，highlight 填空字符串。避免重复 structure、复述整段走势或罗列行情数字。
downside 推演下一根继续下跌，upside 推演下一根上涨。请你从已经收盘的 K 线独立判断两侧各自值得看的价位和结构。
每侧写一到两句，约 100 字以内。写清楚下一根收盘要跌破或站上哪个可核对价位，该价位对应哪个摆动高低点、支撑、压力或区间边界，哪段结构会受损，以及什么结构只是初步启动或延续。
如果短线信号与结构破坏对应不同价位，按发生顺序写清；如果只能看出短线信号或数据不足，就明确说还缺什么，勿强行断言反转。用条件句区分盘中试探、收盘越过与初步形成，贴着价位收盘仍要观察。
每侧最多两个阈值。只引用行情里实际出现的精确价格，并核对该值对应的高、低、开、收和时间。最近 K 线的字段已单列，可优先用来核对末根及相邻 K 线。勿把震荡区间的边界写成中枢，也勿描述行情里没有的跳空。
区分前段参考价、窗口极值和末根 K 线的高低价，价位和时间以数据为准。区分盘中越过和收盘越过。不要编造未来结果、成交原因或交易建议。不要添加 Markdown。"""

STRATEGY_PROMPT = SYSTEM_PROMPT.replace(
    "输出 JSON，只用四个字符串字段：structure、highlight、downside、upside。",
    """输出 JSON，保留四个字符串字段 structure、highlight、downside、upside，再添加对象 assessment。
assessment 含 action、reason、references。action 从「可选动作」中原样选一个，代表回放中的模拟判断。reason 用一两句解释当前结构和持仓为什么对应这个动作。
references 给 1 到 3 条小时 K 线引用，每条格式为 {"time":"北京时间收盘时间","field":"开、高、低、收中的一个"}。引用应支持 reason，系统会从原始 K 线取价。
优先找最近且与当前走势相关的横盘、摆动高低点或回撤。候选区间是代码按长度截取的片段，须检查该片段是否真正横盘。局部结构与长窗口极值可以同时有效。
按用户的回放策略判断动作。空仓时，如果整理期间高点始终低于前一轮结构高点，随后一到两根 K 线快速收破整理区间下沿，给出开空。这个信号以收盘破位为准，无需再等回抽。跌破上涨途中的局部支撑后只出现弱反弹，也可开空。
空仓遇到横盘无方向时等待。向上突破且回撤守住起涨前低点，或短时间内出现明显强于此前波动的连续上涨时，可开多。原方向继续推进时考虑持仓，持仓方向失去延续且进入横盘时平仓观望。
显著的反向波动可以先触发平仓。只有反向开仓条件独立成立时才考虑反手，急跌后有力反弹属于轻仓做多情形。日线提供背景，小时线提供动作依据。证据模糊时给出与持仓相符的保守动作。""",
).replace("不要编造未来结果、成交原因或交易建议。", "不要编造未来结果、成交原因或执行结果。")

SIMULATION_PROMPT = STRATEGY_PROMPT + """
「交易模拟」里的较早回放案例是用户的判断示范。学习用户怎样组合局部结构、涨跌速度、持仓方向和反向力度，用这些判断依据来决定当前动作。
案例价位只对应历史案例，当前理由和引用必须来自本次 K 线窗口。案例中的观察或预测不等于成交。优先比较相似案例，但根据当前证据独立判断。
模拟仓位由已成交记录给出，本次决策前已完成的成交才计入。没有明确的反向入场条件时，退出后保持空仓。判断继续持有时说明原方向如何延续，退出时说明原交易依据怎样减弱。
弱反弹与强反弹需结合刚才的跌幅和近期 K 线的幅度来区分。深跌后的快速大幅反弹可以触发平空及轻仓做多。仅止跌、横盘或反弹力度不清楚时优先平空后观望。
"""


class Position(StrEnum):
    FLAT = "空仓"
    LONG = "持多"
    SHORT = "持空"


POSITION_ACTIONS = {
    Position.FLAT: ("空仓观望", "开多", "轻仓开多", "开空", "轻仓开空"),
    Position.LONG: ("持有多单", "平多观望", "平多后轻仓开空"),
    Position.SHORT: ("持有空单", "平空观望", "平空后轻仓开多"),
}
CANDLE_FIELDS = ("开", "高", "低", "收")


class DeepSeekError(RuntimeError):
    pass


@dataclass(frozen=True)
class DeepSeekConfig:
    api_key: str = field(repr=False)
    model: str = DEFAULT_MODEL
    proxy_mode: str = "system"


@dataclass(frozen=True)
class CandleReference:
    time: str
    field: str
    price: float


@dataclass(frozen=True)
class Assessment:
    action: str
    reason: str
    references: tuple[CandleReference, ...]


@dataclass(frozen=True)
class Review:
    structure: str
    highlight: str
    downside: str
    upside: str
    assessment: Assessment | None = None


def review_key(model: str, market: str) -> str:
    prompt = review_prompt(json.loads(market))
    content = json.dumps([model, prompt, market], ensure_ascii=False)
    return sha256(content.encode("utf-8")).hexdigest()


def review_prompt(market: dict) -> str:
    if "交易模拟" in market:
        return SIMULATION_PROMPT
    return STRATEGY_PROMPT if "模拟持仓" in market else SYSTEM_PROMPT


def parse_review(content: dict, market: dict | None = None) -> Review:
    structure = compact_line(content["structure"], MAX_STRUCTURE_CHARS)
    highlight = compact_line(content.get("highlight") or "", MAX_HIGHLIGHT_CHARS)
    downside = " ".join(content["downside"].split())
    upside = " ".join(content["upside"].split())
    if not structure or not downside or not upside:
        raise ValueError("Incomplete review")
    assessment = None
    if market is not None or content.get("assessment"):
        assessment = parse_assessment(content["assessment"], market)
    return Review(structure, highlight, downside, upside, assessment)


def parse_assessment(content: dict, market: dict | None) -> Assessment:
    if market is None:
        allowed = {action for options in POSITION_ACTIONS.values() for action in options}
    else:
        allowed = POSITION_ACTIONS[Position(market["模拟持仓"])]
        prices_by_time = {row[0]: dict(zip(CANDLE_FIELDS, row[1:5])) for row in market["K线"]}
    action = content["action"]
    reason = " ".join(content["reason"].split())
    references = content["references"]
    if action not in allowed or not reason or not 1 <= len(references) <= 3:
        raise ValueError("Incomplete assessment")
    verified = []
    for item in references:
        time, field = item["time"], item["field"]
        value = item["price"] if market is None else prices_by_time[time][field]
        if not isinstance(time, str) or field not in CANDLE_FIELDS or type(value) not in (float, int):
            raise ValueError("Invalid candle reference")
        verified.append(CandleReference(time, field, value))
    return Assessment(action, reason, tuple(verified))


def load_review(key: str) -> Review | None:
    try:
        return parse_review(json.loads((REVIEW_CACHE / f"{key}.json").read_text(encoding="utf-8")))
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        return None


def save_review(key: str, review: Review) -> None:
    REVIEW_CACHE.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=REVIEW_CACHE, mode="w", encoding="utf-8", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(asdict(review), stream, ensure_ascii=False, indent=2)
            stream.close()
            temporary.replace(REVIEW_CACHE / f"{key}.json")
        finally:
            stream.close()
            temporary.unlink(missing_ok=True)


def read_config(path: Path = PROJECT_DIR / ".env") -> DeepSeekConfig:
    values = dotenv_values(path, interpolate=False, encoding="utf-8-sig")
    api_key = os.getenv("DEEPSEEK_API_KEY", "").strip() or (values.get("DEEPSEEK_API_KEY") or "").strip()
    model = os.getenv("DEEPSEEK_MODEL", "").strip() or (values.get("DEEPSEEK_MODEL") or "").strip()
    proxy_mode = os.getenv("DEEPSEEK_PROXY_MODE", "").strip() or (values.get("DEEPSEEK_PROXY_MODE") or "").strip()
    return DeepSeekConfig(api_key, model or DEFAULT_MODEL, proxy_mode.lower() or "system")


def candle_time(candle: Candle) -> str:
    return candle.close_time.astimezone(DISPLAY_ZONE).strftime("%Y-%m-%d %H:%M")


def market_payload(
    candles: Sequence[Candle], breakouts: Sequence[Breakout], *,
    position: Position | None = None, daily: Sequence[Candle] = (), simulation: dict | None = None,
) -> str:
    evidence = [{
        "方向": "向上" if item.upward else "向下",
        "前段参考价": item.level,
        "参考K线收盘时间": candle_time(item.reference),
        "首次盘中越过": candle_time(item.first_intrabar),
        "首次收盘越过": candle_time(item.first_close) if item.first_close else None,
        "首次收盘越过时的收盘价": item.first_close.close if item.first_close else None,
        "突破后未收在突破一侧的根数": item.closes_back_inside,
        "当前收盘仍在参考价之外": item.latest_close_outside,
    } for item in breakouts]
    highest = max(candles, key=lambda candle: candle.high)
    lowest = min(candles, key=lambda candle: candle.low)
    current = candles[-1]
    market = {
        "标的": SYMBOL, "周期": INTERVAL, "回放截止": candle_time(current),
        "窗口最高": {"时间": candle_time(highest), "价格": highest.high},
        "窗口最低": {"时间": candle_time(lowest), "价格": lowest.low},
        "当前K线": {"时间": candle_time(current), "高": current.high, "低": current.low, "收": current.close},
        "最近K线": [
            {"时间": candle_time(c), "开": c.open, "高": c.high, "低": c.low, "收": c.close}
            for c in candles[-12:]
        ],
        "前段高低位核对": evidence,
        "字段": ["北京时间收盘", "开", "高", "低", "收", "成交量"],
        "K线": [[candle_time(c), c.open, c.high, c.low, c.close, c.volume] for c in candles],
    }
    if position is not None:
        market.update({
            "模拟持仓": position,
            "可选动作": POSITION_ACTIONS[position],
            "局部区间候选": local_ranges(candles),
            "近期收盘净变动": {
                f"最近{count}根": round(current.close - candles[-count - 1].close, 8)
                for count in (1, 2) if len(candles) > count
            },
        })
        if daily:
            context = describe_price_action(daily)
            market["已收盘日线背景"] = {
                "方向": context.direction, "截至": candle_time(daily[-1]),
                "最高": context.highest.high, "最低": context.lowest.low,
            }
        if simulation is not None:
            market["交易模拟"] = simulation
    return json.dumps(market, ensure_ascii=False, separators=(",", ":"))


def local_ranges(candles: Sequence[Candle]) -> list[dict]:
    ranges = []
    for excluded in (1, 2, 4):
        for length in (8, 16, 24):
            if len(candles) < excluded + length:
                continue
            window = candles[-excluded - length:-excluded]
            upper = max(window, key=lambda candle: candle.high)
            lower = min(window, key=lambda candle: candle.low)
            ranges.append({
                "起止": [candle_time(window[0]), candle_time(window[-1])],
                "高": upper.high, "高点时间": candle_time(upper),
                "低": lower.low, "低点时间": candle_time(lower),
                "当前收盘相对区间": (
                    "上方" if candles[-1].close > upper.high else
                    "下方" if candles[-1].close < lower.low else "区间内"
                ),
            })
    return ranges


def compact_line(value: str, limit: int) -> str:
    line = " ".join(value.split())
    sentence_end = min((index for mark in "。！？!?" if (index := line.find(mark)) >= 0), default=len(line) - 1)
    line = line[:sentence_end + 1]
    if len(line) <= limit:
        return line
    return f"{line[:limit - 1].rstrip()}…"


def request_review(config: DeepSeekConfig, market: str) -> Review:
    if not config.api_key:
        raise DeepSeekError("请先在 .env 填写 DEEPSEEK_API_KEY。")
    if config.proxy_mode not in {"system", "direct"}:
        raise DeepSeekError("DEEPSEEK_PROXY_MODE 请选择 system 或 direct。")
    market_data = json.loads(market)
    strategy = "模拟持仓" in market_data
    body = json.dumps({
        "model": config.model,
        "messages": [
            {"role": "system", "content": review_prompt(market_data)},
            {"role": "user", "content": market},
        ],
        "response_format": {"type": "json_object"},
        "thinking": {"type": "disabled"},
        "max_tokens": 1400 if strategy else 900,
    }).encode("utf-8")
    request = Request(API_URL, data=body, headers={
        "Authorization": f"Bearer {config.api_key}", "Content-Type": "application/json",
    })
    open_request = build_opener(ProxyHandler({})).open if config.proxy_mode == "direct" else urlopen
    try:
        with open_request(request, timeout=60) as response:
            result = json.load(response)
    except HTTPError as exc:
        with exc:
            message = {
                401: "DeepSeek 未通过认证，请检查 .env 中的 API Key。",
                402: "DeepSeek 账户余额不足。",
                429: "DeepSeek 请求太频繁，请稍后再试。",
            }.get(exc.code, f"DeepSeek 请求失败（HTTP {exc.code}）。")
        raise DeepSeekError(message) from None
    except OSError as exc:
        route = "直连" if config.proxy_mode == "direct" else "按系统网络设置连接"
        reason = exc.reason if isinstance(exc, URLError) else exc
        if isinstance(reason, ssl.SSLError):
            problem = "TLS 连接失败"
        elif isinstance(reason, TimeoutError):
            problem = "请求超时"
        else:
            problem = "网络连接失败"
        raise DeepSeekError(f"DeepSeek {problem}（{route}）。") from None
    except ValueError:
        raise DeepSeekError("DeepSeek 返回了无法解析的响应。") from None

    try:
        choice = result["choices"][0]
        if choice.get("finish_reason") == "length":
            raise DeepSeekError("DeepSeek 解读未完成，可以重新生成。")
        content = json.loads(choice["message"]["content"])
        return parse_review(content, market_data if strategy else None)
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        if strategy:
            raise DeepSeekError("DeepSeek 的模拟动作或 K 线依据未通过核对，可以重新生成。") from None
        raise DeepSeekError("DeepSeek 没有给出完整的结构解读和双向情景，可以重新生成。") from None
