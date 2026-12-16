"""组合 WebSocket 采集器：单连接实时接收 1m K 线 + 20 档盘口深度（零 REST 权重）。"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Thread
from urllib.request import getproxies

import websockets

from .config import DB_PATH, SYMBOL
from .order_book import parse_order_book
from .storage import save_ws_latest_book, set_state, upsert_ws_kline_1m

LOGGER = logging.getLogger(__name__)
BOOK_WRITE_INTERVAL_SEC = 1.0


def combined_stream_url(symbol: str = SYMBOL) -> str:
    s = symbol.lower()
    return f"wss://fstream.binance.com/public/stream?streams={s}@kline_1m/{s}@depth20"


def _resolve_proxy() -> str | None:
    proxies = getproxies()
    return proxies.get("https") or proxies.get("http") or None


def parse_ws_kline_1m(payload: dict) -> dict | None:
    k = payload.get("k")
    if not isinstance(k, dict) or k.get("i") != "1m":
        return None
    vol_eth = float(k["v"])
    vol_usdt = float(k["q"])
    buy_eth = float(k["V"])
    buy_usdt = float(k["Q"])
    return {
        "open_time_ms": int(k["t"]),
        "close_time_ms": int(k["T"]),
        "open": float(k["o"]),
        "high": float(k["h"]),
        "low": float(k["l"]),
        "close": float(k["c"]),
        "volume_eth": vol_eth,
        "volume_usdt": vol_usdt,
        "taker_buy_eth": buy_eth,
        "taker_buy_usdt": buy_usdt,
        "taker_sell_eth": max(0.0, vol_eth - buy_eth),
        "taker_sell_usdt": max(0.0, vol_usdt - buy_usdt),
        "is_closed": bool(k.get("x")),
    }


def parse_ws_depth20(payload: dict, *, symbol: str = SYMBOL) -> dict | None:
    bids = payload.get("b")
    asks = payload.get("a")
    if not bids or not asks:
        return None
    return parse_order_book(
        {"bids": bids, "asks": asks, "T": payload.get("T") or payload.get("E")},
        symbol=symbol,
    )


async def _stream_loop(stop: Event, *, symbol: str = SYMBOL, db_path: Path = DB_PATH) -> None:
    url = combined_stream_url(symbol)
    backoff = 1.0
    last_book_write = 0.0
    last_kline_write = 0.0

    while not stop.is_set():
        proxy = _resolve_proxy()
        try:
            LOGGER.info("连接币安 WebSocket (1m + depth20): %s (proxy=%s)", url, proxy or "direct")
            async with websockets.connect(
                url,
                proxy=proxy,
                ping_interval=20,
                ping_timeout=20,
                open_timeout=15,
            ) as ws:
                backoff = 1.0
                set_state("ws_status", {"connected": True, "updated_at": datetime.now(UTC).isoformat()}, db_path)
                while not stop.is_set():
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                    except asyncio.TimeoutError:
                        continue
                    msg = json.loads(raw)
                    stream = str(msg.get("stream", ""))
                    data = msg.get("data")
                    if not isinstance(data, dict):
                        continue

                    now_mono = time.monotonic()
                    if stream.endswith("@kline_1m"):
                        bar = parse_ws_kline_1m(data)
                        if bar and (bar["is_closed"] or now_mono - last_kline_write >= 2.0):
                            upsert_ws_kline_1m(bar, db_path)
                            last_kline_write = now_mono
                    elif "@depth" in stream:
                        if now_mono - last_book_write >= BOOK_WRITE_INTERVAL_SEC:
                            book = parse_ws_depth20(data, symbol=symbol)
                            if book:
                                save_ws_latest_book(book, db_path)
                                last_book_write = now_mono
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("WebSocket 断开，%.1f 秒后重连: %s", backoff, exc)
            set_state(
                "ws_status",
                {"connected": False, "error": str(exc), "updated_at": datetime.now(UTC).isoformat()},
                db_path,
            )
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2.0, 30.0)


def start_ws_feed_thread(stop: Event, *, symbol: str = SYMBOL, db_path: Path = DB_PATH) -> Thread:
    """在后台线程启动 1m + depth20 WebSocket 采集器。"""

    def _runner() -> None:
        asyncio.run(_stream_loop(stop, symbol=symbol, db_path=db_path))

    thread = Thread(target=_runner, name="eth-pulse-ws", daemon=True)
    thread.start()
    return thread


async def fetch_one_ws_depth20(*, symbol: str = SYMBOL, timeout: float = 8.0) -> dict:
    """单次通过 WebSocket 抓取一帧 20 档盘口（适合看板独立运行时备用，零 REST 权重）。"""
    url = f"wss://fstream.binance.com/public/ws/{symbol.lower()}@depth20"
    proxy = _resolve_proxy()
    async with websockets.connect(url, proxy=proxy, open_timeout=timeout) as ws:
        raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
        data = json.loads(raw)
        book = parse_ws_depth20(data, symbol=symbol)
        if not book:
            raise ValueError("WebSocket 盘口帧无效")
        return book
