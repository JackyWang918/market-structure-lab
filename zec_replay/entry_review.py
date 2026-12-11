"""Read-only reconstruction of external opening fills and their pre-fill market evidence."""

import json
import logging
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .config import BAR_DURATION, DISPLAY_ZONE, SYMBOL
from .data import DataError, EPOCH, MILLISECOND, _download_range, normalize, request_json
from .deepseek import DeepSeekConfig, DeepSeekError, request_completion
from .live import BinanceCredentials, LiveError, hour_open, read_server_time, signed_request, signed_rows

LOGGER = logging.getLogger(__name__)
MINUTE = timedelta(minutes=1)
TRADE_LIMIT = 1000
SCHEMA = """CREATE TABLE IF NOT EXISTS entry_reviews (
    trade_id TEXT PRIMARY KEY, fill_ms INTEGER NOT NULL, review_hour TEXT NOT NULL, record TEXT NOT NULL
)"""
PROMPT = """你在写成交后的开仓复盘。只使用输入中的已收盘证据和确认的成交时刻。
用一两句话交代当时支持这个方向的证据及尚未满足的确认。不能推测下单者真实意图，不要建议下单、平仓或止损。
避免重复具体数字和时间，页面会直接显示可核对的证据。不要根据后市走势评价。若证据不足，明确说明。
返回 JSON 对象，只包含 review 字段，值为简体中文文本。"""


def _ms(stamp: datetime) -> int:
    return (stamp - EPOCH) // MILLISECOND


def _stamp(ms: int) -> datetime:
    return EPOCH + ms * MILLISECOND


def _label(stamp: datetime) -> str:
    return stamp.astimezone(DISPLAY_ZONE).strftime("%Y-%m-%d %H:%M")


def account_trades(credentials: BinanceCredentials, start_ms: int, end_ms: int) -> list[dict]:
    """Get complete fills for the half-open interval, splitting if Binance hits its row limit."""
    server_ms, _ = read_server_time()
    rows = signed_rows(credentials, "/fapi/v1/userTrades", server_ms, symbol=SYMBOL,
                       startTime=str(start_ms), endTime=str(end_ms - 1), limit=str(TRADE_LIMIT))
    if len(rows) < TRADE_LIMIT:
        return [row for row in rows if start_ms <= row["time"] < end_ms]
    if end_ms - start_ms <= 1:
        raise LiveError("成交明细达到单毫秒返回上限，无法确认该时段完整。")
    middle = (start_ms + end_ms) // 2
    return account_trades(credentials, start_ms, middle) + account_trades(credentials, middle, end_ms)


def _opening_side(row: dict) -> str | None:
    # In hedge mode the position side and the execution side together prove exposure increased.
    # BOTH cannot distinguish opening, closing and reversing without prior signed exposure.
    return {("LONG", "BUY"): "LONG", ("SHORT", "SELL"): "SHORT"}.get((row.get("positionSide"), row.get("side")))


def _order_origin(credentials: BinanceCredentials, order_id: int, known_ids: set[str]) -> str | None:
    if str(order_id) in known_ids:
        return None
    server_ms, _ = read_server_time()
    detail = signed_request(credentials, "/fapi/v1/order", server_ms, symbol=SYMBOL, orderId=str(order_id))
    if (not isinstance(detail, dict) or detail.get("symbol") != SYMBOL or detail.get("orderId") != order_id
            or not isinstance(client_id := detail.get("clientOrderId"), str) or not client_id):
        raise LiveError("无法核对成交对应的订单来源。")
    return None if client_id.startswith("lab-eth-hour-") else "external"


def _number(raw) -> str:
    number = Decimal(str(raw))
    if not number.is_finite() or number <= 0:
        raise ValueError("成交价格或数量无效。")
    return str(number)


def _range_fact(cutoff: datetime, interval: str, bars: list[dict]) -> dict:
    previous, last = bars[:-1], bars[-1]
    low = min(previous, key=lambda item: Decimal(item["low"]))
    high = max(previous, key=lambda item: Decimal(item["high"]))
    close = Decimal(last["close"])
    relation = "below" if close < Decimal(low["low"]) else "above" if close > Decimal(high["high"]) else "inside"
    return {"interval": interval, "lookback": len(previous), "cutoff": cutoff.isoformat(),
            "close": last["close"], "previous_close": previous[-1]["close"], "low": low["low"], "high": high["high"],
            "low_time": low["ended"], "high_time": high["ended"], "relation": relation}


def market_evidence(filled: datetime) -> list[dict]:
    minute_cutoff = filled.replace(second=0, microsecond=0)
    rows = request_json("/fapi/v1/klines", symbol=SYMBOL, interval="1m", limit=13,
                        startTime=_ms(minute_cutoff - 13 * MINUTE), endTime=_ms(minute_cutoff) - 1)
    minute_bars = {}
    if not isinstance(rows, list):
        raise DataError("开仓复盘的一分钟行情格式无效。")
    for row in rows:
        ended = _stamp(int(row[6]) + 1)
        if ended <= minute_cutoff:
            bar = {"ended": ended.isoformat(), "high": _number(row[2]), "low": _number(row[3]),
                   "close": _number(row[4])}
            if ended in minute_bars and minute_bars[ended] != bar:
                raise DataError("成交前的一分钟行情有冲突。")
            minute_bars[ended] = bar
    minute_times = [minute_cutoff - n * MINUTE for n in range(12, -1, -1)]
    if any(stamp not in minute_bars for stamp in minute_times):
        raise DataError("成交前的一分钟行情有缺口。")
    minute = _range_fact(minute_cutoff, "1m", [minute_bars[stamp] for stamp in minute_times])

    hour_cutoff = hour_open(filled)
    hours = normalize(_download_range(hour_cutoff - 9 * BAR_DURATION, hour_cutoff), hour_cutoff)
    if len(hours) != 9 or hours[-1].close_time != hour_cutoff:
        raise DataError("成交前的小时行情有缺口。")
    hourly = _range_fact(hour_cutoff, "1h", [
        {"ended": bar.close_time.isoformat(), "high": _number(bar.high), "low": _number(bar.low),
         "close": _number(bar.close)} for bar in hours
    ])
    return [minute, hourly]


def evidence_lines(facts: list[dict]) -> list[str]:
    labels = {"below": "低于区间下沿", "above": "高于区间上沿", "inside": "仍在区间内"}
    return [
        f"{'1 分钟' if fact['interval'] == '1m' else '1 小时'} · "
        f"{_label(datetime.fromisoformat(fact['cutoff']))} 收盘 {Decimal(fact['close']):,.2f}，"
        f"{labels[fact['relation']]}。前 {fact['lookback']} 根区间 "
        f"{Decimal(fact['low']):,.2f}–{Decimal(fact['high']):,.2f}。"
        for fact in facts
    ]


def _model_review(config: DeepSeekConfig, record: dict) -> str:
    payload = {"方向": "开多" if record["side"] == "LONG" else "开空",
               "成交价": record["price"],
               "成交时间（北京时间）": _stamp(record["fill_ms"]).astimezone(DISPLAY_ZONE).isoformat(timespec="milliseconds"),
               "已核对证据": evidence_lines(record["facts"])}
    result = request_completion(config, json.dumps(payload, ensure_ascii=False), PROMPT, max_tokens=350)
    review = result.get("review")
    if not isinstance(review, str) or not review.strip() or len(review) > 600:
        raise DeepSeekError("开仓复盘返回的文字格式无效。")
    return review.strip()


def recent_entry_reviews(ledger: Path, limit: int = 40) -> list[dict]:
    if not ledger.is_file():
        return []
    with closing(sqlite3.connect(f"{ledger.resolve().as_uri()}?mode=ro", uri=True, timeout=5)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='entry_reviews'").fetchone():
            return []
        rows = conn.execute("SELECT record FROM entry_reviews ORDER BY fill_ms DESC, trade_id DESC LIMIT ?", (limit,))
        return [json.loads(raw) for (raw,) in rows]


def review_external_entries(
    ledger: Path, credentials: BinanceCredentials, config: DeepSeekConfig, start: datetime, end: datetime, *,
    confirm_manual_order: int | None = None,
) -> list[dict]:
    """Only call read endpoints, and never update the existing hourly decision table."""
    if not start < end:
        raise ValueError("复盘起点必须早于终点。")
    fills = account_trades(credentials, _ms(start), _ms(end))
    if not fills:
        return []
    ledger.parent.mkdir(parents=True, exist_ok=True)
    saved = []
    seen = set()
    origins: dict[int, str | None] = {}
    with closing(sqlite3.connect(ledger, timeout=5)) as conn:
        conn.execute(SCHEMA)
        has_checks = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='checks'").fetchone()
        known_ids = {str(value) for (value,) in conn.execute(
            "SELECT json_extract(result, '$.order.order_id') FROM checks "
            "WHERE json_type(result, '$.order.order_id') IN ('integer', 'text')"
        )} if has_checks else set()
        for row in sorted(fills, key=lambda item: (item["time"], item["id"])):
            if not (side := _opening_side(row)):
                continue
            if row.get("symbol") != SYMBOL:
                continue
            trade_id, order_id, fill_ms = str(row["id"]), int(row["orderId"]), int(row["time"])
            if trade_id in seen:
                continue
            seen.add(trade_id)
            claimed = conn.execute("SELECT record FROM entry_reviews WHERE trade_id = ?", (trade_id,)).fetchone()
            if claimed:
                record = json.loads(claimed[0])
            else:
                if order_id not in origins:
                    origins[order_id] = _order_origin(credentials, order_id, known_ids)
                if origins[order_id] is None:
                    continue
                filled = _stamp(fill_ms)
                record = {
                    "trade_id": trade_id, "order_id": str(order_id), "side": side, "fill_ms": fill_ms,
                    "review_hour": (hour_open(filled) + BAR_DURATION).isoformat(),
                    "price": _number(row["price"]), "quantity": _number(row["qty"]),
                    "source": "external", "recorded_at": datetime.now(UTC).isoformat(),
                }
            if confirm_manual_order == order_id:
                record["source"] = "manual"
            if not record.get("facts"):
                try:
                    record["facts"] = market_evidence(_stamp(fill_ms))
                    record.pop("data_error", None)
                except (DataError, InvalidOperation, IndexError, KeyError, TypeError, ValueError):
                    LOGGER.warning("Could not reconstruct candles for an opening fill", exc_info=True)
                    record["data_error"] = "暂未取得连续且已收盘的成交前行情。"
            if record.get("facts") and not record.get("review") and config.api_key:
                try:
                    record["review"] = _model_review(config, record)
                except DeepSeekError:
                    LOGGER.warning("Could not generate AI opening review", exc_info=True)
            with conn:
                conn.execute(
                    """INSERT INTO entry_reviews VALUES (?, ?, ?, ?) ON CONFLICT(trade_id) DO UPDATE
                       SET record = json_patch(entry_reviews.record, CASE
                           WHEN json_extract(entry_reviews.record, '$.source') = 'manual'
                           THEN json_remove(excluded.record, '$.source')
                           ELSE excluded.record
                       END)
                       WHERE entry_reviews.record <> excluded.record""",
                    (trade_id, fill_ms, record["review_hour"], json.dumps(record, ensure_ascii=False)),
                )
                conn.execute("""UPDATE entry_reviews SET record = json_remove(record, '$.data_error')
                                WHERE trade_id = ? AND json_type(record, '$.facts') = 'array'
                                  AND json_type(record, '$.data_error') IS NOT NULL""", (trade_id,))
            saved.append(json.loads(conn.execute("SELECT record FROM entry_reviews WHERE trade_id = ?", (trade_id,)).fetchone()[0]))
    return saved
