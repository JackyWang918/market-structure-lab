import sqlite3
import sys
from decimal import Decimal, DecimalException

from .candles import SYMBOL
from .streams import messages

SECOND_MS = 1000
# Wait for trades near a second boundary before making that bucket visible to replay.
HOLD_MS = 2_000
STREAM = f"wss://fstream.binance.com/market/ws/{SYMBOL.lower()}@aggTrade"


def trade_record(event: dict) -> tuple[int, int, bool, Decimal]:
    if (event["e"] != "aggTrade" or event["s"] != SYMBOL or event.get("st", 1) != 1
            or not isinstance(event["m"], bool)):
        raise ValueError("成交消息与采集市场不符")
    stamp, trade_id = int(event["T"]), int(event["a"])
    price, quantity = Decimal(event["p"]), Decimal(event["q"])
    if stamp <= 0 or trade_id < 0 or not (price.is_finite() and quantity.is_finite() and price > 0 and quantity > 0):
        raise ValueError("成交时间、价格或数量无效")
    return stamp // SECOND_MS * SECOND_MS, trade_id, event["m"], price * quantity


async def collect(db: sqlite3.Connection) -> None:
    connection = last_id = None
    first = latest = -1
    buckets: dict[int, list[Decimal]] = {}
    async for current_connection, event in messages(STREAM, "成交"):
        try:
            second, trade_id, buyer_is_maker, amount = trade_record(event)
        except (ValueError, KeyError, TypeError, DecimalException) as exc:
            print(f"跳过异常成交消息：{exc}", file=sys.stderr, flush=True)
            connection = None
            continue
        if connection == current_connection and last_id is not None and trade_id <= last_id:
            continue
        if connection != current_connection or (last_id is not None and trade_id != last_id + 1):
            # Discard buckets whose complete trade stream we cannot establish.
            buckets.clear()
            connection = current_connection
            first = latest = second
        last_id = trade_id
        latest = max(latest, second)
        if first < second < latest - HOLD_MS:
            with db:
                db.execute("DELETE FROM trade_seconds WHERE bucket_ms = ?", (second,))
            continue
        if second > first:
            amounts = buckets.setdefault(second, [Decimal(0), Decimal(0)])
            amounts[1 if buyer_is_maker else 0] += amount
        ready = [bucket for bucket in buckets if bucket < latest - HOLD_MS]
        if ready:
            with db:
                db.executemany("INSERT OR IGNORE INTO trade_seconds VALUES (?, ?, ?)",
                               ((bucket, *map(str, buckets.pop(bucket))) for bucket in ready))
