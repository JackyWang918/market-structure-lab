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
SYSTEM_PROMPT = """你在陪用户逐根复盘已收盘的 K 线。只使用给定窗口的 OHLCV 和可核对的数据，所有时间都是北京时间。
先指出此刻最值得注意的一件事，再解释它为什么改变了对这段走势的理解。
如果右侧行情越过了窗口前段的高位或低位，具体说明参考价、首次收盘突破的时刻，以及此刻是守在该位置之外还是已经收回区间。
区分影线试探、收盘越过和后续收盘失守。不要把包含突破结果的窗口最高价当成突破前的门槛。
回看这波走势从哪里起步、推进节奏如何、最后几根说明了什么。只挑一到两个重要发现，避免机械地复述涨跌根数和全部价位。
有关键数字就引用原数据，不编造价位、未来结果、成交原因或交易建议。证据不足时可以直说。
用自然中文写一个短标题和一段简洁解读。输出 JSON，格式为 {"headline":"简短标题","body":"解读正文"}，不加 Markdown。"""


class DeepSeekError(RuntimeError):
    pass


@dataclass(frozen=True)
class DeepSeekConfig:
    api_key: str = field(repr=False)
    model: str = DEFAULT_MODEL


@dataclass(frozen=True)
class Review:
    headline: str
    body: str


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
    return json.dumps({
        "标的": SYMBOL, "周期": INTERVAL, "回放截止": candle_time(candles[-1]),
        "前段高低位核对": evidence,
        "字段": ["北京时间收盘", "开", "高", "低", "收", "成交量"],
        "K线": [[candle_time(c), c.open, c.high, c.low, c.close, c.volume] for c in candles],
    }, ensure_ascii=False, separators=(",", ":"))


def request_review(config: DeepSeekConfig, market: str) -> Review:
    if not config.api_key:
        raise DeepSeekError("请先在 .env 填写 DEEPSEEK_API_KEY。")
    body = json.dumps({
        "model": config.model,
        "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": market}],
        "response_format": {"type": "json_object"},
        "thinking": {"type": "enabled"},
        "reasoning_effort": "low",
        "max_tokens": 2000,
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
        headline, body = content["headline"].strip(), content["body"].strip()
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        raise DeepSeekError("DeepSeek 没有给出可显示的解读，可以重新生成。") from None
    if not headline or not body:
        raise DeepSeekError("DeepSeek 返回了空解读，可以重新生成。")
    return Review(headline, body)
