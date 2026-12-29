"""币安 ZECUSDT 公开 WebSocket 实时双策略模拟运行器（双通道：public bookTicker + market aggTrade）。"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from urllib.request import getproxies

import requests
import websockets

from .config import (
    CvdMakerConfig,
    DB_PATH,
    FAPI_BASE,
    SYMBOL,
    SpikeSniperConfig,
    WS_MARKET_URL,
    WS_PUBLIC_URL,
)
from .microstructure import MicrostructureTracker
from .storage import (
    get_state,
    init_db,
    load_latest_snapshot,
    record_equity_snapshot,
    record_trade,
    set_state,
)
from .strategies import CvdMakerSim, SpikeSniperSim

LOGGER = logging.getLogger("zec_micro_sim")


def resolve_proxy() -> str | None:
    proxies = getproxies()
    return proxies.get("https") or proxies.get("http") or None


def fetch_seed_klines(symbol: str = SYMBOL, limit: int = 60) -> list:
    proxy = resolve_proxy()
    session = requests.Session()
    if proxy:
        session.proxies = {"http": proxy, "https": proxy}
    r = session.get(
        f"{FAPI_BASE}/fapi/v1/klines",
        params={"symbol": symbol, "interval": "1m", "limit": limit},
        timeout=15,
    )
    r.raise_for_status()
    return r.json()


def _restore_account_from_snapshot(strat: CvdMakerSim | SpikeSniperSim, snap: dict) -> None:
    """兼容旧库无 sim_checkpoint 时，从最新一条 equity_snapshot 兜底恢复账户状态。"""
    acc = strat.account
    acc.cash = float(snap.get("cash_balance", acc.cash))
    acc.inv_units = int(snap.get("inv_units", 0))
    acc.total_fees = float(snap.get("total_fees", 0.0))
    acc.trades_count = int(snap.get("trades_count", 0))
    acc.max_dd_pct = float(snap.get("max_dd_pct", 0.0))
    eq = float(snap.get("equity", acc.initial_capital))
    if acc.max_dd_pct > 0 and acc.max_dd_pct < 100.0:
        acc.peak_equity = max(acc.initial_capital, eq / (1.0 - acc.max_dd_pct / 100.0))
    else:
        acc.peak_equity = max(acc.initial_capital, eq)
    mark = float(snap.get("mark_price", 0.0))
    notional = float(snap.get("notional", 0.0))
    upnl = float(snap.get("unrealized_pnl", 0.0))
    if acc.inv_units != 0 and mark > 0 and notional > 0:
        abs_qty = notional / mark
        acc.qty = abs_qty if acc.inv_units > 0 else -abs_qty
        acc.avg_entry = (mark - upnl / abs_qty) if acc.inv_units > 0 else (mark + upnl / abs_qty)
    else:
        acc.qty = 0.0
        acc.avg_entry = 0.0


def restore_sim_state(play1: CvdMakerSim, play2: SpikeSniperSim, db_path: Path) -> bool:
    """启动时恢复模拟盘双账户历史净值、持仓与风控状态（避免重启重置回 1000U）。"""
    ckpt = get_state("sim_checkpoint", db_path)
    if isinstance(ckpt, dict):
        if isinstance(ckpt.get("play1"), dict):
            play1.restore_state(ckpt["play1"])
        if isinstance(ckpt.get("play2"), dict):
            play2.restore_state(ckpt["play2"])
        LOGGER.info(
            "已从 sim_checkpoint 恢复历史状态 | P1: cash=%.2f inv=%+d trd=%d | P2: cash=%.2f inv=%+d trd=%d",
            play1.account.cash,
            play1.account.inv_units,
            play1.account.trades_count,
            play2.account.cash,
            play2.account.inv_units,
            play2.account.trades_count,
        )
        return True

    restored_any = False
    for strat in (play1, play2):
        snap = load_latest_snapshot(strat.NAME, db_path)
        if snap is not None:
            _restore_account_from_snapshot(strat, snap)
            restored_any = True
    if restored_any:
        LOGGER.info(
            "已从历史快照兜底恢复状态 | P1: cash=%.2f inv=%+d trd=%d | P2: cash=%.2f inv=%+d trd=%d",
            play1.account.cash,
            play1.account.inv_units,
            play1.account.trades_count,
            play2.account.cash,
            play2.account.inv_units,
            play2.account.trades_count,
        )
    return restored_any


def save_sim_state(play1: CvdMakerSim, play2: SpikeSniperSim, db_path: Path) -> None:
    set_state(
        "sim_checkpoint",
        {
            "play1": play1.to_state_dict(),
            "play2": play2.to_state_dict(),
        },
        db_path,
    )


async def run_live_simulation(
    *,
    db_path: Path = DB_PATH,
    duration_sec: float | None = None,
    log_interval_sec: float = 30.0,
    snapshot_interval_sec: float = 60.0,
    play1_cfg: CvdMakerConfig | None = None,
    play2_cfg: SpikeSniperConfig | None = None,
) -> dict:
    """运行玩法 1 与玩法 2 的实时双账户模拟盘。"""
    init_db(db_path)
    tracker = MicrostructureTracker(max_trade_window_sec=120.0, bar_history=60)
    play1 = CvdMakerSim(play1_cfg)
    play2 = SpikeSniperSim(play2_cfg)
    restore_sim_state(play1, play2, db_path)

    try:
        klines = await asyncio.to_thread(fetch_seed_klines, SYMBOL, 60)
        seeded = tracker.seed_from_rest_klines(klines[:-1])
        LOGGER.info(
            "预热完成: %s 已加载 %d 根 1m K 线 | ATR=%.3f%% | 30m 均成交额=%.0f USDT",
            SYMBOL,
            seeded,
            tracker.atr_pct(60) * 100.0,
            tracker.baseline_minute_volume(30),
        )
    except Exception as exc:
        LOGGER.warning("预热 REST K 线失败（将继续纯实时启动）: %s", exc)

    stop_event = asyncio.Event()
    stats = {"book_msgs": 0, "trade_msgs": 0}
    last_log_mono = time.monotonic()
    last_snap_mono = 0.0

    def persist_snapshots(ts_ms: int) -> None:
        s1 = play1.status_dict(ts_ms, tracker)
        s2 = play2.status_dict(ts_ms, tracker)
        record_equity_snapshot(s1, db_path)
        record_equity_snapshot(s2, db_path)
        set_state(
            "live_status",
            {
                "symbol": SYMBOL,
                "mark_price": round(tracker.mid, 4),
                "best_bid": round(tracker.best_bid, 4),
                "best_ask": round(tracker.best_ask, 4),
                "flow_ratio_60s": round(tracker.flow_ratio(60.0, ts_ms), 4),
                "flow_ratio_20s": round(tracker.flow_ratio(20.0, ts_ms), 4),
                "atr_pct": round(tracker.atr_pct(60) * 100.0, 4),
                "vol_ratio_30m": round(tracker.current_volume_ratio(30), 2),
                "book_msgs": stats["book_msgs"],
                "trade_msgs": stats["trade_msgs"],
                "play1": s1,
                "play2": s2,
            },
            db_path,
        )
        save_sim_state(play1, play2, db_path)

    def log_heartbeat(ts_ms: int) -> None:
        s1 = play1.status_dict(ts_ms, tracker)
        s2 = play2.status_dict(ts_ms, tracker)
        p1_guard = (
            f"HALT({s1['daily_halt_reason']})"
            if s1.get("daily_halted")
            else (f"CD({s1['cooldown_remaining_sec']}s)" if s1.get("cooldown_remaining_sec", 0) > 0 else "OK")
        )
        LOGGER.info(
            "[%s] mid=%.2f (%.2f/%.2f) | f60=%+.2f f20=%+.2f | atr=%.3f%% vol=%.2fx | "
            "msgs(b=%d,t=%d) | P1(CVD_MM): eq=%.2f inv=%+d trd=%d bid=%s ask=%s blk=%d guard=%s | "
            "P2(SNIPER): eq=%.2f st=%s inv=%+d trd=%d",
            SYMBOL,
            tracker.mid,
            tracker.best_bid,
            tracker.best_ask,
            tracker.flow_ratio(60.0, ts_ms),
            tracker.flow_ratio(20.0, ts_ms),
            tracker.atr_pct(60) * 100.0,
            tracker.current_volume_ratio(30),
            stats["book_msgs"],
            stats["trade_msgs"],
            s1["equity"],
            s1["inv_units"],
            s1["trades_count"],
            s1["bid_quote"],
            s1["ask_quote"],
            s1["cvd_block"],
            p1_guard,
            s2["equity"],
            s2["sniper_state"],
            s2["inv_units"],
            s2["trades_count"],
        )

    def handle_event(ts_ms: int) -> None:
        nonlocal last_log_mono, last_snap_mono
        had_fills = False
        for strat in (play1, play2):
            fills = strat.on_tick(ts_ms, tracker)
            for ev in fills:
                had_fills = True
                record_trade(ev, db_path)
                LOGGER.info(
                    "[FILL] %s | %s %s @ %.4f | qty=%.4f (%.1fU) | fee=%.4f | rpnl=%+.4f | inv=%+d | flow=%+.2f | %s",
                    ev["strategy"],
                    ev["side"],
                    ev["action"],
                    ev["price"],
                    ev["qty"],
                    ev["notional"],
                    ev["fee"],
                    ev["realized_pnl"],
                    ev["inv_units"],
                    ev["flow_ratio"],
                    ev["reason"],
                )
        if had_fills:
            save_sim_state(play1, play2, db_path)

        now_mono = time.monotonic()
        if tracker.mid > 0 and (last_snap_mono == 0.0 or (now_mono - last_snap_mono) >= snapshot_interval_sec):
            persist_snapshots(ts_ms)
            last_snap_mono = now_mono

        if tracker.mid > 0 and (now_mono - last_log_mono) >= log_interval_sec:
            log_heartbeat(ts_ms)
            last_log_mono = now_mono

    async def ws_consumer(url: str, label: str) -> None:
        backoff = 1.0
        while not stop_event.is_set():
            proxy = resolve_proxy()
            try:
                LOGGER.info("连接 [%s]: %s (proxy=%s)", label, url, proxy or "direct")
                async with websockets.connect(
                    url,
                    proxy=proxy,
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
                            handle_event(ts_ms)
                        elif stream.endswith("@aggTrade"):
                            stats["trade_msgs"] += 1
                            tracker.on_agg_trade(ts_ms, float(data["p"]), float(data["q"]), bool(data["m"]))
                            handle_event(ts_ms)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if stop_event.is_set():
                    break
                LOGGER.warning("[%s] 断开，%.1fs 后重连: %s", label, backoff, exc)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 30.0)

    async def timer_guard() -> None:
        if duration_sec is not None:
            await asyncio.sleep(duration_sec)
            stop_event.set()

    tasks = [
        asyncio.create_task(ws_consumer(WS_PUBLIC_URL, "bookTicker")),
        asyncio.create_task(ws_consumer(WS_MARKET_URL, "aggTrade")),
    ]
    if duration_sec is not None:
        tasks.append(asyncio.create_task(timer_guard()))

    try:
        await asyncio.gather(*tasks)
    finally:
        stop_event.set()
        for t in tasks:
            if not t.done():
                t.cancel()
        if tracker.mid > 0:
            final_ts = max(tracker.last_book_ts_ms, tracker.last_trade_ts_ms, int(time.time() * 1000))
            persist_snapshots(final_ts)
            log_heartbeat(final_ts)

    return {
        "book_msgs": stats["book_msgs"],
        "trade_msgs": stats["trade_msgs"],
        "play1": play1.account.trades_count,
        "play2": play2.account.trades_count,
    }
