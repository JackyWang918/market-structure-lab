import json
import sqlite3
import sys
from math import isfinite
from uuid import uuid4

from .candles import MINUTE_MS, SYMBOL
from .streams import CollectionCounts, messages

LEVELS = 20
SAMPLE_MS = 1_000
MAX_GAP_MS = 2_000
STREAM = f"wss://fstream.binance.com/public/ws/{SYMBOL.lower()}@depth{LEVELS}"
METRICS = ("bid_depth_usdt", "ask_depth_usdt", "spread_bps", "depth_imbalance")
FIELDS = (
    "book_sample_count", "book_coverage_ms", "book_coverage_ratio",
    *(f"book_tw_{metric}" for metric in METRICS),
    "book_min_bid_depth_usdt", "book_min_ask_depth_usdt", "book_max_spread_bps",
)


def parse_levels(levels: list, *, descending: bool) -> list[tuple[float, float]]:
    parsed = [(float(price), float(qty)) for price, qty in levels]
    if len(parsed) != LEVELS or not all(isfinite(p) and isfinite(q) and p > 0 and q > 0 for p, q in parsed):
        raise ValueError("盘口档位无效或不足")
    prices = [price for price, _ in parsed]
    if len(set(prices)) != LEVELS or prices != sorted(prices, reverse=descending):
        raise ValueError("盘口价格未按档位排序")
    return parsed


def snapshot_record(event: dict, session: str) -> tuple:
    if event["e"] != "depthUpdate" or event["s"] != SYMBOL or event.get("st", 1) != 1:
        raise ValueError("盘口消息与采集市场不符")
    stamp = int(event["T"])
    bids = parse_levels(event["b"], descending=True)
    asks = parse_levels(event["a"], descending=False)
    best_bid, best_ask = bids[0][0], asks[0][0]
    if best_bid >= best_ask:
        raise ValueError("盘口买一价不低于卖一价")
    bid_depth = sum(price * qty for price, qty in bids)
    ask_depth = sum(price * qty for price, qty in asks)
    return (
        stamp // SAMPLE_MS * SAMPLE_MS, stamp, session, int(event["u"]),
        json.dumps((event["b"], event["a"]), separators=(",", ":")),
        bid_depth, ask_depth, (best_ask - best_bid) / ((best_ask + best_bid) / 2) * 10_000,
        (bid_depth - ask_depth) / (bid_depth + ask_depth),
    )


async def collect(db: sqlite3.Connection, counts: CollectionCounts) -> None:
    connection = session = last_update = None
    last_bucket = -1
    async for current_connection, event in messages(STREAM, "盘口"):
        try:
            if connection != current_connection or event["pu"] != last_update:
                # Leave an uncovered interval across reconnects and missing updates.
                session = uuid4().hex
                connection = current_connection
            last_update = event["u"]
            bucket = int(event["T"]) // SAMPLE_MS * SAMPLE_MS
            if bucket <= last_bucket:
                continue
            row = snapshot_record(event, session)
        except (ValueError, KeyError, TypeError, OverflowError) as exc:
            print(f"跳过异常盘口消息：{exc}", file=sys.stderr, flush=True)
            connection = None
            continue
        with db:
            cursor = db.execute("INSERT OR IGNORE INTO book_samples VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", row)
        counts.book_samples += cursor.rowcount
        last_bucket = bucket


def summarize(rows: list, start: int) -> tuple:
    end = start + MINUTE_MS
    sample_count = sum(start <= stamp < end for stamp, *_ in rows)
    coverage = 0
    weighted = [0.0] * len(METRICS)
    min_bid = min_ask = float("inf")
    max_spread = 0.0
    for (stamp, session, *metrics), (next_stamp, next_session, *_) in zip(rows, rows[1:]):
        if session != next_session or not 0 < next_stamp - stamp <= MAX_GAP_MS:
            continue
        duration = min(end, next_stamp) - max(start, stamp)
        if duration <= 0:
            continue
        coverage += duration
        for idx, value in enumerate(metrics):
            weighted[idx] += value * duration
        bid, ask, spread, _ = metrics
        min_bid = min(min_bid, bid)
        min_ask = min(min_ask, ask)
        max_spread = max(max_spread, spread)
    values = (*[value / coverage for value in weighted], min_bid, min_ask, max_spread) if coverage else (None,) * 7
    return sample_count, coverage, coverage / MINUTE_MS, *values
