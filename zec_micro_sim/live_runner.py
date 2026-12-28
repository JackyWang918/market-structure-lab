"""play1_cvd_mm 实盘异步运行器（公开双通道行情 WS + User Data Stream 私有 WS + 定时对账）。"""

from __future__ import annotations

import asyncio
import json
import logging
import signal
import time
from typing import Any

import websockets

from .config import (
    LivePlay1Config,
    WS_MARKET_URL,
    WS_PUBLIC_URL,
    WS_USER_STREAM_BASE,
    load_live_config,
)
from .exchange import BinanceFuturesLiveClient
from .live_engine import Play1LiveEngine
from .microstructure import MicrostructureTracker
from .runner import fetch_seed_klines, resolve_proxy

LOGGER = logging.getLogger("zec_micro_live")


async def run_play1_live(
    *,
    cfg: LivePlay1Config | None = None,
    duration_sec: float | None = None,
    log_interval_sec: float = 60.0,
    snapshot_interval_sec: float = 60.0,
) -> dict[str, Any]:
    """启动 play1_cvd_mm 实盘（或 DRY_RUN 演练）。"""
    cfg = cfg or load_live_config()
    proxy = cfg.proxy or resolve_proxy() or ""
    exchange = BinanceFuturesLiveClient(
        api_key=cfg.binance_api_key,
        api_secret=cfg.binance_api_secret,
        proxy=proxy,
    )
    engine = Play1LiveEngine(cfg, exchange)
    tracker = MicrostructureTracker(max_trade_window_sec=120.0, bar_history=60)
    engine_lock = asyncio.Lock()

    try:
        klines = await asyncio.to_thread(fetch_seed_klines, cfg.symbol, 60)
        seeded = tracker.seed_from_rest_klines(klines[:-1])
        LOGGER.info(
            "预热完成: %s 已加载 %d 根 1m K 线 | ATR=%.3f%%",
            cfg.symbol,
            seeded,
            tracker.atr_pct(60) * 100.0,
        )
    except Exception as exc:
        LOGGER.warning("预热 REST K 线失败（继续实时启动）: %s", exc)

    now_ms = int(time.time() * 1000)
    await asyncio.to_thread(engine.startup, now_ms)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except NotImplementedError:
                pass

    stats = {"book_msgs": 0, "trade_msgs": 0, "user_msgs": 0}
    last_log_mono = time.monotonic()
    last_snap_mono = 0.0

    def log_heartbeat(ts_ms: int) -> None:
        s = engine.status_dict(ts_ms, tracker)
        d = s["diagnostics"]
        guard = (
            f"HALT({s['daily_halt_reason']})"
            if s["daily_halted"]
            else (f"CD({s['cooldown_remaining_sec']}s)" if s["cooldown_remaining_sec"] > 0 else "OK")
        )
        LOGGER.info(
            "[%s %s] mid=%.2f | f60=%+.2f atr=%.3f%% | pos=%+.4f (inv=%+d avg=%.2f sl=%s) | "
            "bid=%s ask=%s blk=%d guard=%s | netPnL=%+.2fU (day=%+.2fU fee=%.2fU) | "
            "diag(plc=%d keep=%d cxl=%d gtxRej=%d fill=%d M/T=%d/%d)",
            cfg.symbol,
            cfg.mode,
            tracker.mid,
            s["flow_ratio_60s"],
            s["atr_pct"] * 100.0,
            s["pos_qty"],
            s["inv_units"],
            s["avg_entry"],
            s["stop_trigger"],
            s["bid_quote"],
            s["ask_quote"],
            s["cvd_block"],
            guard,
            s["equity"],
            s["day_pnl"],
            s["total_fees"],
            d["orders_placed"],
            d["orders_kept"],
            d["orders_canceled"],
            d["gtx_rejects"],
            d["total_fills"],
            d["maker_fills"],
            d["taker_fills"],
        )

    async def process_tick(ts_ms: int) -> None:
        nonlocal last_log_mono, last_snap_mono
        async with engine_lock:
            await asyncio.to_thread(engine.on_tick, ts_ms, tracker)
            now_mono = time.monotonic()
            if tracker.mid > 0 and (last_snap_mono == 0.0 or (now_mono - last_snap_mono) >= snapshot_interval_sec):
                await asyncio.to_thread(engine.persist_snapshot, ts_ms, tracker)
                last_snap_mono = now_mono
            if tracker.mid > 0 and (now_mono - last_log_mono) >= log_interval_sec:
                log_heartbeat(ts_ms)
                last_log_mono = now_mono

    async def market_ws_consumer(url: str, label: str) -> None:
        backoff = 1.0
        while not stop_event.is_set():
            try:
                LOGGER.info("连接 [%s]: %s", label, url)
                async with websockets.connect(
                    url,
                    proxy=proxy or None,
                    ping_interval=20,
                    ping_timeout=20,
                    open_timeout=15,
                ) as ws:
                    backoff = 1.0
                    LOGGER.info("[%s] 已连接", label)
                    while not stop_event.is_set():
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
                        except asyncio.TimeoutError:
                            continue
                        msg = json.loads(raw)
                        stream = msg.get("stream", "")
                        data = msg.get("data", {})
                        ts_ms = int(data.get("T") or data.get("E") or time.time() * 1000)

                        if stream.endswith("@bookTicker"):
                            stats["book_msgs"] += 1
                            tracker.on_book_ticker(ts_ms, float(data["b"]), float(data["a"]))
                            await process_tick(ts_ms)
                        elif stream.endswith("@aggTrade"):
                            stats["trade_msgs"] += 1
                            tracker.on_agg_trade(ts_ms, float(data["p"]), float(data["q"]), bool(data["m"]))
                            await process_tick(ts_ms)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if stop_event.is_set():
                    break
                LOGGER.warning("[%s] 断开，%.1fs 后重连: %s", label, backoff, exc)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 30.0)

    async def user_stream_consumer() -> None:
        if not cfg.is_live:
            return
        backoff = 1.0
        while not stop_event.is_set():
            try:
                listen_key = await asyncio.to_thread(exchange.create_listen_key)
                url = f"{WS_USER_STREAM_BASE}/{listen_key}"
                LOGGER.info("连接 [userDataStream]")
                last_keepalive = time.monotonic()
                async with websockets.connect(
                    url,
                    proxy=proxy or None,
                    ping_interval=20,
                    ping_timeout=20,
                    open_timeout=15,
                ) as ws:
                    backoff = 1.0
                    LOGGER.info("[userDataStream] 已连接")
                    # 重连成功后立即做一次全量对账
                    async with engine_lock:
                        await asyncio.to_thread(engine.reconcile, int(time.time() * 1000), tracker)
                    while not stop_event.is_set():
                        if time.monotonic() - last_keepalive >= 1800.0:
                            await asyncio.to_thread(exchange.keepalive_listen_key)
                            last_keepalive = time.monotonic()
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
                        except asyncio.TimeoutError:
                            continue
                        msg = json.loads(raw)
                        stats["user_msgs"] += 1
                        ts_ms = int(msg.get("E") or time.time() * 1000)
                        async with engine_lock:
                            ev = await asyncio.to_thread(engine.on_user_event, msg, ts_ms, tracker)
                            if ev is not None:
                                LOGGER.info(
                                    "[LIVE FILL] %s %s @ %.2f | qty=%.4f (%.1fU) | fee=%.4f | rpnl=%+.4f | inv=%+d | %s",
                                    ev["side"],
                                    ev["action"],
                                    ev["price"],
                                    ev["qty"],
                                    ev["notional"],
                                    ev["fee"],
                                    ev["realized_pnl"],
                                    ev["inv_units"],
                                    ev["reason"],
                                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if stop_event.is_set():
                    break
                LOGGER.warning("[userDataStream] 断开，%.1fs 后重连: %s", backoff, exc)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 30.0)

    async def reconcile_loop() -> None:
        while not stop_event.is_set():
            await asyncio.sleep(cfg.reconcile_interval_sec)
            if stop_event.is_set():
                break
            async with engine_lock:
                await asyncio.to_thread(engine.reconcile, int(time.time() * 1000), tracker)

    async def timer_guard() -> None:
        if duration_sec is not None:
            await asyncio.sleep(duration_sec)
            stop_event.set()

    sym_lower = cfg.symbol.lower()
    book_url = WS_PUBLIC_URL.replace("zecusdt", sym_lower)
    trade_url = WS_MARKET_URL.replace("zecusdt", sym_lower)

    tasks = [
        asyncio.create_task(market_ws_consumer(book_url, "bookTicker")),
        asyncio.create_task(market_ws_consumer(trade_url, "aggTrade")),
        asyncio.create_task(reconcile_loop()),
    ]
    if cfg.is_live:
        tasks.append(asyncio.create_task(user_stream_consumer()))
    if duration_sec is not None:
        tasks.append(asyncio.create_task(timer_guard()))

    try:
        await asyncio.gather(*tasks)
    finally:
        stop_event.set()
        for t in tasks:
            if not t.done():
                t.cancel()
        async with engine_lock:
            await asyncio.to_thread(engine.shutdown)
            if cfg.is_live:
                await asyncio.to_thread(exchange.close_listen_key)
            if tracker.mid > 0:
                final_ts = int(time.time() * 1000)
                await asyncio.to_thread(engine.persist_snapshot, final_ts, tracker)
                log_heartbeat(final_ts)

    return {
        "mode": cfg.mode,
        "book_msgs": stats["book_msgs"],
        "trade_msgs": stats["trade_msgs"],
        "user_msgs": stats["user_msgs"],
        "fills": engine.diag["total_fills"],
    }
