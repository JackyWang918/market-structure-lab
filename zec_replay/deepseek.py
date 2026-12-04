import json
import os
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from dotenv import dotenv_values

from .config import DISPLAY_ZONE, INTERVAL, PROJECT_DIR, SYMBOL
from .data import Candle
from .evidence import Breakout

API_URL = "https://api.deepseek.com/chat/completions"
DEFAULT_MODEL = "deepseek-flash"
MAX_STRUCTURE_CHARS = 28
MAX_HIGHLIGHT_CHARS = 75
SYSTEM_PROMPT = f"""你在陪用户逐根复盘已收盘的 K 线。只使用给定窗口的 OHLCV 和可核对的数据，时间均为北京时间。
输出 JSON，只用两个字段，例如 {{"structure":"低位反弹，突破前高后回落","highlight":"最新收盘回落，但仍守在突破价上方。"}}。
structure 写当前走势的一句短语，优先说方向和形态，最多 {MAX_STRUCTURE_CHARS} 字。
highlight 只写一件值得注意的事，一句话，最多 {MAX_HIGHLIGHT_CHARS} 字。优先写有意义的突破、失守、回踩或节奏变化，并给出一处关键依据。
没有足够重要的变化时，highlight 填空字符串。避免重复 structure、复述整段走势或罗列行情数字。
区分前段参考价、窗口极值和末根 K 线的高低价，价位和时间以数据为准。区分盘中越过和收盘越过。不要编造未来结果、成交原因或交易建议。不要添加 Markdown。"""


class DeepSeekError(RuntimeError):
    pass


@dataclass(frozen=True)
class DeepSeekConfig:
    api_key: str = field(repr=False)
    model: str = DEFAULT_MODEL


@dataclass(frozen=True)
class Review:
    structure: str
    highlight: str = ""


def read_config(path: Path = PROJECT_DIR / ".env") -> DeepSeekConfig:
    values = dotenv_values(path, interpolate=False, encoding="utf-8-sig")
    api_key = os.getenv("DEEPSEEK_API_KEY", "").strip() or (values.get("DEEPSEEK_API_KEY") or "").strip()
    model = os.getenv("DEEPSEEK_MODEL", "").strip() or (values.get("DEEPSEEK_MODEL") or "").strip()
    return DeepSeekConfig(api_key, model or DEFAULT_MODEL)


def candle_time(candle: Candle) -> str:
    return candle.close_time.astimezone(DISPLAY_ZONE).strftime("%Y-%m-%d %H:%M")


def market_payload(candles: Sequence[Candle], breakouts: Sequence[Breakout]) -> str:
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
    return json.dumps({
        "标的": SYMBOL, "周期": INTERVAL, "回放截止": candle_time(current),
        "窗口最高": {"时间": candle_time(highest), "价格": highest.high},
        "窗口最低": {"时间": candle_time(lowest), "价格": lowest.low},
        "当前K线": {"时间": candle_time(current), "高": current.high, "低": current.low, "收": current.close},
        "前段高低位核对": evidence,
        "字段": ["北京时间收盘", "开", "高", "低", "收", "成交量"],
        "K线": [[candle_time(c), c.open, c.high, c.low, c.close, c.volume] for c in candles],
    }, ensure_ascii=False, separators=(",", ":"))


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
    body = json.dumps({
        "model": config.model,
        "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": market}],
        "response_format": {"type": "json_object"},
        "thinking": {"type": "disabled"},
        "max_tokens": 512,
    }).encode("utf-8")
    request = Request(API_URL, data=body, headers={
        "Authorization": f"Bearer {config.api_key}", "Content-Type": "application/json",
    })
    try:
        with urlopen(request, timeout=60) as response:
            result = json.load(response)
    except HTTPError as exc:
        with exc:
            message = {
                401: "DeepSeek 未通过认证，请检查 .env 中的 API Key。",
                402: "DeepSeek 账户余额不足。",
                429: "DeepSeek 请求太频繁，请稍后再试。",
            }.get(exc.code, f"DeepSeek 请求失败（HTTP {exc.code}）。")
        raise DeepSeekError(message) from None
    except OSError:
        raise DeepSeekError("连接 DeepSeek 失败或超时，请检查网络后重试。") from None
    except ValueError:
        raise DeepSeekError("DeepSeek 返回了无法解析的响应。") from None

    try:
        choice = result["choices"][0]
        if choice.get("finish_reason") == "length":
            raise DeepSeekError("DeepSeek 解读未完成，可以重新生成。")
        content = json.loads(choice["message"]["content"])
        structure = compact_line(content["structure"], MAX_STRUCTURE_CHARS)
        raw_highlight = content.get("highlight")
        highlight = "" if raw_highlight is None else compact_line(raw_highlight, MAX_HIGHLIGHT_CHARS)
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        raise DeepSeekError("DeepSeek 没有给出可显示的解读，可以重新生成。") from None
    if not structure:
        raise DeepSeekError("DeepSeek 返回了空解读，可以重新生成。")
    return Review(structure, highlight)
