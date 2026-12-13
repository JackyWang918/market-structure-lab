import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal, DecimalException

from .streams import CollectionCounts, messages

SYMBOL = "ETHUSDT"
MINUTE_MS = 60_000
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
STREAM = f"wss://fstream.binance.com/market/ws/{SYMBOL.lower()}@kline_1m"
UPSERT = "REPLACE INTO candles VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
FIELDS = (
    "open_time_ms", "open", "high", "low", "close", "volume_eth", "volume_usdt", "trade_count",
    "taker_buy_eth", "taker_buy_usdt", "taker_sell_eth", "taker_sell_usdt",
)


def utc_time(timestamp: int) -> datetime:
    return EPOCH + timedelta(milliseconds=timestamp)


def stream_record(event: dict) -> tuple[bool, int, tuple]:
    kline = event["k"]
    if event["e"] != "kline" or event["s"] != SYMBOL or kline["i"] != "1m" or not isinstance(kline["x"], bool):
        raise ValueError("K 线消息与采集市场或周期不符")
    open_time = int(kline["t"])
    if open_time % MINUTE_MS or int(kline["T"]) + 1 != open_time + MINUTE_MS:
        raise ValueError("K 线时间未按分钟对齐")
    total_eth, total_usdt, buy_eth, buy_usdt = (Decimal(kline[key]) for key in ("v", "q", "V", "Q"))
    if not (0 <= buy_eth <= total_eth and 0 <= buy_usdt <= total_usdt):
        raise ValueError("主动买入量超出总成交量")
    row = (
        open_time, *(kline[key] for key in ("o", "h", "l", "c", "v", "q")), int(kline["n"]),
        kline["V"], kline["Q"], format(total_eth - buy_eth, "f"), format(total_usdt - buy_usdt, "f"),
    )
    return kline["x"], int(event["E"]), row


async def collect(db: sqlite3.Connection, counts: CollectionCounts) -> None:
    last_preview = -1
    async for _, event in messages(STREAM, "K 线"):
        try:
            closed, event_time, row = stream_record(event)
        except (ValueError, KeyError, TypeError, DecimalException) as exc:
            print(f"跳过异常 K 线消息：{exc}", file=sys.stderr, flush=True)
            continue
        if closed:
            with db:
                db.execute(UPSERT, row)
                db.execute("DELETE FROM current_candle WHERE open_time_ms <= ?", (row[0],))
            counts.closed_candles += 1
        elif event_time // 1000 > last_preview:
            with db:
                db.execute("REPLACE INTO current_candle VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                           (event_time, *row))
            last_preview = event_time // 1000
