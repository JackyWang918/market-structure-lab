"""Binance 永续全市场单连接 WebSocket 推送器（!markPrice@arr + !bookTicker）。

彻底消除高频 REST 轮询经由本地代理频繁建立 TLS 握手导致的 SSLEOFError。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import json
from threading import Event, Lock, Thread
from urllib.request import getproxies

import websockets

from .market import BookTop, PremiumTicker

WS_URL = "wss://fstream.binance.com/stream?streams=!bookTicker"


def _resolve_proxy() -> str | None:
    proxies = getproxies()
    return proxies.get("https") or proxies.get("http") or None


class AllMarketWsFeed:
    def __init__(self, url: str = WS_URL) -> None:
        self._url = url
        self._lock = Lock()
        self._stop = Event()
        self._thread: Thread | None = None
        self._tickers: dict[str, PremiumTicker] = {}
        self._books: dict[str, BookTop] = {}
        self._last_mp_ms: int = 0
        self._connected: bool = False
        self._last_error: str = ""

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = Thread(target=self._run_thread, name="funding-ws-feed", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def snapshot(self, max_age_ms: int = 30_000) -> tuple[list[PremiumTicker] | None, dict[str, BookTop]]:
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        with self._lock:
            books_copy = dict(self._books)
            if self._tickers and (now_ms - self._last_mp_ms) <= max_age_ms:
                return list(self._tickers.values()), books_copy
            return None, books_copy

    @property
    def is_connected(self) -> bool:
        with self._lock:
            return self._connected

    @property
    def last_error(self) -> str:
        with self._lock:
            return self._last_error

    def _run_thread(self) -> None:
        asyncio.run(self._loop())

    async def _loop(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            proxy = _resolve_proxy()
            try:
                async with websockets.connect(
                    self._url,
                    proxy=proxy,
                    open_timeout=15,
                    ping_interval=20,
                    ping_timeout=20,
                    max_size=4 * 1024 * 1024,
                ) as ws:
                    with self._lock:
                        self._connected = True
                        self._last_error = ""
                    backoff = 1.0

                    while not self._stop.is_set():
                        raw = await asyncio.wait_for(ws.recv(), timeout=30)
                        msg = json.loads(raw)
                        stream = msg.get("stream", "")
                        data = msg.get("data")
                        if stream == "!markPrice@arr" and isinstance(data, list):
                            self._handle_mark_prices(data)
                        elif stream == "!bookTicker" and isinstance(data, dict):
                            self._handle_book_ticker(data)
            except Exception as exc:
                with self._lock:
                    self._connected = False
                    self._last_error = str(exc)[:240]
                if self._stop.is_set():
                    break
                await asyncio.sleep(backoff)
                backoff = min(15.0, backoff * 1.8)

    def _handle_mark_prices(self, items: list[dict]) -> None:
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        parsed: dict[str, PremiumTicker] = {}
        for it in items:
            sym = it.get("s", "")
            if not sym.endswith("USDT"):
                continue
            try:
                parsed[sym] = PremiumTicker(
                    symbol=sym,
                    mark_price=float(it["p"]),
                    index_price=float(it["i"]),
                    funding_rate=float(it["r"]),
                    next_funding_time_ms=int(it["T"]),
                    event_time_ms=int(it.get("E", now_ms)),
                )
            except (KeyError, ValueError, TypeError):
                continue
        if parsed:
            with self._lock:
                self._tickers = parsed
                self._last_mp_ms = now_ms

    def _handle_book_ticker(self, it: dict) -> None:
        sym = it.get("s", "")
        if not sym.endswith("USDT"):
            return
        try:
            book = BookTop(
                symbol=sym,
                bid_price=float(it["b"]),
                bid_qty=float(it["B"]),
                ask_price=float(it["a"]),
                ask_qty=float(it["A"]),
            )
        except (KeyError, ValueError, TypeError):
            return
        with self._lock:
            self._books[sym] = book
