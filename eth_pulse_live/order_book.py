"""20 档永续合约盘口深度模块（沿用 eth_minute 口径，轻量 REST 快照版）。"""

from __future__ import annotations

from datetime import UTC, datetime
from math import isfinite

from .config import SYMBOL
from .exchange import _public_get

DEFAULT_LEVELS = 20


def parse_order_book(raw: dict, *, symbol: str = SYMBOL) -> dict:
    """解析币安 /fapi/v1/depth 响应，计算 20 档深度、点差、失衡度与最大买/卖墙。"""
    raw_bids = raw.get("bids") or []
    raw_asks = raw.get("asks") or []
    if not raw_bids or not raw_asks:
        raise ValueError("盘口档位为空")

    bids: list[dict] = []
    cum_bid = 0.0
    for price_s, qty_s in raw_bids:
        p, q = float(price_s), float(qty_s)
        if not (isfinite(p) and isfinite(q) and p > 0 and q > 0):
            continue
        notional = p * q
        cum_bid += notional
        bids.append({"price": p, "qty": q, "usdt": notional, "cum_usdt": cum_bid})

    asks: list[dict] = []
    cum_ask = 0.0
    for price_s, qty_s in raw_asks:
        p, q = float(price_s), float(qty_s)
        if not (isfinite(p) and isfinite(q) and p > 0 and q > 0):
            continue
        notional = p * q
        cum_ask += notional
        asks.append({"price": p, "qty": q, "usdt": notional, "cum_usdt": cum_ask})

    if not bids or not asks:
        raise ValueError("有效盘口档位为空")

    best_bid = bids[0]["price"]
    best_ask = asks[0]["price"]
    mid = (best_bid + best_ask) / 2.0
    spread_usdt = max(0.0, best_ask - best_bid)
    spread_bps = (spread_usdt / mid * 10_000.0) if mid > 0 else 0.0

    bid_depth = cum_bid
    ask_depth = cum_ask
    total_depth = bid_depth + ask_depth
    imbalance = (bid_depth - ask_depth) / total_depth if total_depth > 0 else 0.0

    top_bid_wall = max(bids, key=lambda x: x["usdt"])
    top_ask_wall = max(asks, key=lambda x: x["usdt"])
    ts_ms = int(raw.get("T") or raw.get("E") or int(datetime.now(UTC).timestamp() * 1000))

    return {
        "symbol": symbol,
        "timestamp_utc": datetime.fromtimestamp(ts_ms / 1000, tz=UTC).isoformat(),
        "levels": min(len(bids), len(asks)),
        "best_bid": best_bid,
        "best_ask": best_ask,
        "mid_price": mid,
        "spread_usdt": spread_usdt,
        "spread_bps": spread_bps,
        "bid_depth_usdt": bid_depth,
        "ask_depth_usdt": ask_depth,
        "depth_imbalance": imbalance,
        "top_bid_wall": {"price": top_bid_wall["price"], "qty": top_bid_wall["qty"], "usdt": top_bid_wall["usdt"]},
        "top_ask_wall": {"price": top_ask_wall["price"], "qty": top_ask_wall["qty"], "usdt": top_ask_wall["usdt"]},
        "bids": bids,
        "asks": asks,
    }


def fetch_order_book_snapshot(symbol: str = SYMBOL, limit: int = DEFAULT_LEVELS) -> dict:
    raw = _public_get("/fapi/v1/depth", symbol=symbol, limit=limit)
    if not isinstance(raw, dict):
        raise ValueError("币安盘口返回格式无效")
    return parse_order_book(raw, symbol=symbol)


def format_order_book_line(book: dict | None) -> str | None:
    if not book:
        return None
    bid_m = book["bid_depth_usdt"] / 1e6
    ask_m = book["ask_depth_usdt"] / 1e6
    imb = book["depth_imbalance"] * 100.0
    bps = book["spread_bps"]
    bw = book["top_bid_wall"]
    aw = book["top_ask_wall"]
    return (
        f"盘口{book['levels']}档：买 {bid_m:.2f}M / 卖 {ask_m:.2f}M · 失衡 {imb:+.1f}% · 点差 {bps:.2f}bps"
        f"（最大买墙 {bw['price']:.2f} [{bw['usdt']/1e6:.2f}M] / 卖墙 {aw['price']:.2f} [{aw['usdt']/1e6:.2f}M]）"
    )
