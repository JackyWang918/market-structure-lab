"""免费公开行情采集：518880 实时/日K（腾讯主源 + 新浪备源）与国际金价（新浪）。"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass
from typing import Any

import requests

LOGGER = logging.getLogger(__name__)

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
}
SINA_HEADERS = {
    **DEFAULT_HEADERS,
    "Referer": "https://finance.sina.com.cn",
}


class MarketDataError(RuntimeError):
    """行情拉取或解析失败。"""


@dataclass(frozen=True)
class EtfQuote:
    symbol: str
    name: str
    price: float
    prev_close: float
    open: float
    high: float
    low: float
    change: float
    change_pct: float
    volume: float
    trade_date: str  # YYYY-MM-DD
    quote_time: str  # HH:MM:SS
    source: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DailyBar:
    date: str  # YYYY-MM-DD
    open: float
    high: float
    low: float
    close: float
    volume: float
    source: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class IntlGoldQuote:
    code: str  # hf_XAU / hf_GC
    name: str
    price: float
    prev_close: float
    high: float
    low: float
    change_pct: float
    trade_date: str
    quote_time: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def parse_tencent_etf_quote(raw_text: str, symbol: str) -> EtfQuote:
    match = re.search(r'="([^"]+)"', raw_text)
    if not match:
        raise MarketDataError("腾讯实时行情响应格式异常")
    parts = match.group(1).split("~")
    if len(parts) < 35:
        raise MarketDataError(f"腾讯实时行情字段不足: {len(parts)}")

    name = parts[1].strip() or symbol
    price = _safe_float(parts[3])
    prev_close = _safe_float(parts[4])
    open_price = _safe_float(parts[5])
    volume = _safe_float(parts[6])
    ts_raw = parts[30].strip()  # YYYYMMDDHHMMSS
    change = _safe_float(parts[31])
    change_pct = _safe_float(parts[32])
    high = _safe_float(parts[33])
    low = _safe_float(parts[34])

    if price <= 0 or prev_close <= 0:
        raise MarketDataError(f"腾讯实时价格异常: price={price}, prev_close={prev_close}")

    if len(ts_raw) >= 14 and ts_raw[:14].isdigit():
        trade_date = f"{ts_raw[0:4]}-{ts_raw[4:6]}-{ts_raw[6:8]}"
        quote_time = f"{ts_raw[8:10]}:{ts_raw[10:12]}:{ts_raw[12:14]}"
    else:
        raise MarketDataError(f"腾讯实时时间戳异常: {ts_raw!r}")

    return EtfQuote(
        symbol=symbol,
        name=name,
        price=price,
        prev_close=prev_close,
        open=open_price,
        high=high or price,
        low=low or price,
        change=round(change, 4),
        change_pct=round(change_pct, 2),
        volume=volume,
        trade_date=trade_date,
        quote_time=quote_time,
        source="tencent",
    )


def parse_sina_etf_quote(raw_text: str, symbol: str) -> EtfQuote:
    match = re.search(r'="([^"]+)"', raw_text)
    if not match:
        raise MarketDataError("新浪实时行情响应格式异常")
    parts = match.group(1).split(",")
    if len(parts) < 32:
        raise MarketDataError(f"新浪实时行情字段不足: {len(parts)}")

    name = parts[0].strip() or symbol
    open_price = _safe_float(parts[1])
    prev_close = _safe_float(parts[2])
    price = _safe_float(parts[3])
    high = _safe_float(parts[4])
    low = _safe_float(parts[5])
    volume = _safe_float(parts[8])
    trade_date = parts[30].strip()
    quote_time = parts[31].strip()

    if price <= 0 or prev_close <= 0:
        raise MarketDataError(f"新浪实时价格异常: price={price}, prev_close={prev_close}")

    change = round(price - prev_close, 4)
    change_pct = round((change / prev_close) * 100.0, 2)

    return EtfQuote(
        symbol=symbol,
        name=name,
        price=price,
        prev_close=prev_close,
        open=open_price,
        high=high or price,
        low=low or price,
        change=change,
        change_pct=change_pct,
        volume=volume,
        trade_date=trade_date,
        quote_time=quote_time,
        source="sina",
    )


def fetch_etf_quote(symbol: str, timeout: int = 12) -> EtfQuote:
    """拉取 518880 实时行情：腾讯为主，新浪自动兜底。"""
    errors: list[str] = []

    try:
        resp = requests.get(
            f"https://qt.gtimg.cn/q={symbol}",
            headers=DEFAULT_HEADERS,
            timeout=timeout,
        )
        resp.raise_for_status()
        resp.encoding = "gbk"
        return parse_tencent_etf_quote(resp.text, symbol)
    except Exception as exc:
        errors.append(f"tencent: {exc}")
        LOGGER.warning("腾讯实时行情拉取失败，切换新浪备用源: %s", exc)

    try:
        resp = requests.get(
            f"https://hq.sinajs.cn/list={symbol}",
            headers=SINA_HEADERS,
            timeout=timeout,
        )
        resp.raise_for_status()
        resp.encoding = "gbk"
        return parse_sina_etf_quote(resp.text, symbol)
    except Exception as exc:
        errors.append(f"sina: {exc}")

    raise MarketDataError("实时行情主备源均失败: " + " | ".join(errors))


def parse_tencent_daily_bars(payload: dict[str, Any], symbol: str) -> list[DailyBar]:
    stock_node = (payload.get("data") or {}).get(symbol) or {}
    rows = stock_node.get("qfqday") or stock_node.get("day") or []
    bars: list[DailyBar] = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            continue
        date_str = str(row[0]).strip()
        open_p = _safe_float(row[1])
        close_p = _safe_float(row[2])
        high_p = _safe_float(row[3])
        low_p = _safe_float(row[4])
        vol = _safe_float(row[5])
        if not date_str or close_p <= 0:
            continue
        bars.append(
            DailyBar(
                date=date_str,
                open=open_p,
                high=high_p,
                low=low_p,
                close=close_p,
                volume=vol,
                source="tencent",
            )
        )
    if not bars:
        raise MarketDataError("腾讯日K数据为空")
    bars.sort(key=lambda b: b.date)
    return bars


def parse_sina_daily_bars(rows: list[dict[str, Any]]) -> list[DailyBar]:
    bars: list[DailyBar] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        date_str = str(row.get("day") or "").strip()
        open_p = _safe_float(row.get("open"))
        high_p = _safe_float(row.get("high"))
        low_p = _safe_float(row.get("low"))
        close_p = _safe_float(row.get("close"))
        vol = _safe_float(row.get("volume"))
        if not date_str or close_p <= 0:
            continue
        bars.append(
            DailyBar(
                date=date_str,
                open=open_p,
                high=high_p,
                low=low_p,
                close=close_p,
                volume=vol,
                source="sina",
            )
        )
    if not bars:
        raise MarketDataError("新浪日K数据为空")
    bars.sort(key=lambda b: b.date)
    return bars


def fetch_daily_bars(symbol: str, limit: int = 40, timeout: int = 12) -> list[DailyBar]:
    """拉取前复权历史日 K：腾讯为主，新浪自动兜底。"""
    errors: list[str] = []

    try:
        resp = requests.get(
            f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={symbol},day,,,{limit},qfq",
            headers=DEFAULT_HEADERS,
            timeout=timeout,
        )
        resp.raise_for_status()
        return parse_tencent_daily_bars(resp.json(), symbol)
    except Exception as exc:
        errors.append(f"tencent: {exc}")
        LOGGER.warning("腾讯日K拉取失败，切换新浪备用源: %s", exc)

    try:
        resp = requests.get(
            (
                "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                f"CN_MarketData.getKLineData?symbol={symbol}&scale=240&ma=no&datalen={limit}"
            ),
            headers=SINA_HEADERS,
            timeout=timeout,
        )
        resp.raise_for_status()
        return parse_sina_daily_bars(json.loads(resp.text))
    except Exception as exc:
        errors.append(f"sina: {exc}")

    raise MarketDataError("日K主备源均失败: " + " | ".join(errors))


def parse_sina_intl_gold(raw_text: str) -> list[IntlGoldQuote]:
    """解析新浪外盘黄金（hf_XAU 伦敦金、hf_GC 纽约COMEX金）。"""
    results: list[IntlGoldQuote] = []
    for line in raw_text.splitlines():
        m = re.match(r'\s*var\s+hq_str_(hf_[A-Z]+)="([^"]+)"', line.strip())
        if not m:
            continue
        code, payload = m.group(1), m.group(2)
        parts = payload.split(",")
        if len(parts) < 14:
            continue
        price = _safe_float(parts[0])
        high = _safe_float(parts[4])
        low = _safe_float(parts[5])
        quote_time = parts[6].strip()
        prev_close = _safe_float(parts[7])
        trade_date = parts[12].strip()
        name = parts[13].strip() or code
        if price <= 0 or prev_close <= 0:
            continue
        change_pct = round(((price - prev_close) / prev_close) * 100.0, 2)
        results.append(
            IntlGoldQuote(
                code=code,
                name=name,
                price=price,
                prev_close=prev_close,
                high=high or price,
                low=low or price,
                change_pct=change_pct,
                trade_date=trade_date,
                quote_time=quote_time,
            )
        )
    return results


def fetch_intl_gold_quotes(timeout: int = 12) -> list[IntlGoldQuote]:
    """拉取伦敦金与纽约金实时报价（失败时返回空列表，不阻断主流程）。"""
    try:
        resp = requests.get(
            "https://hq.sinajs.cn/list=hf_XAU,hf_GC",
            headers=SINA_HEADERS,
            timeout=timeout,
        )
        resp.raise_for_status()
        resp.encoding = "gbk"
        return parse_sina_intl_gold(resp.text)
    except Exception as exc:
        LOGGER.warning("国际金价拉取失败（不影响国内ETF简报）: %s", exc)
        return []
