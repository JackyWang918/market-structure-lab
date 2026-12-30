"""单进程 6 币种轻量级实时做市模拟运行器（Combined Stream: bookTicker + kline_1m）。"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from urllib.request import getproxies

import requests
import websockets

from zec_micro_sim.config import CvdMakerConfig
from zec_micro_sim.strategies import CvdMakerSim

from .config import (
    DB_PATH,
    DEFAULT_SYMBOLS,
    FAPI_BASE,
    build_book_ws_url,
    build_default_maker_config,
    build_kline_ws_url,
)
from .storage import (
    get_state,
    init_db,
    record_equity_snapshots_batch,
    record_trade,
    set_state,
)
from .tracker import LightweightKlineTracker

LOGGER = logging.getLogger("multi_mm_sim")


def resolve_proxy() -> str | None:
    proxies = getproxies()
    return proxies.get("https") or proxies.get("http") or None


def fetch_seed_klines(symbol: str, limit: int = 60) -> list:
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


def _needs_immediate_tick(sim: CvdMakerSim, best_bid: float, best_ask: float) -> bool:
    """O(1) 快速检查是否触及挂单或硬止损，避免每秒数百次无效 on_tick 消耗 CPU。"""
    acc = sim.account
    if acc.inv_units > 0 and sim.cfg.stop_loss_pct > 0:
        if best_bid <= acc.avg_entry * (1.0 - sim.cfg.stop_loss_pct):
            return True
    elif acc.inv_units < 0 and sim.cfg.stop_loss_pct > 0:
        if best_ask >= acc.avg_entry * (1.0 + sim.cfg.stop_loss_pct):
            return True

    if sim.bid_quote is not None and best_ask <= sim.bid_quote.price:
        return True
    if sim.ask_quote is not None and best_bid >= sim.ask_quote.price:
        return True
    return False


def restore_sim_states(sims: dict[str, CvdMakerSim], db_path: Path) -> int:
    ckpt = get_state("sim_checkpoint", db_path)
    if not isinstance(ckpt, dict):
        return 0
    restored = 0
    for sym, sim in sims.items():
        st = ckpt.get(sym)
        if isinstance(st, dict):
            sim.restore_state(st)
            restored += 1
    if restored:
        total_eq = sum(s.account.cash for s in sims.values())
        total_trd = sum(s.account.trades_count for s in sims.values())
        LOGGER.info(
            "已从 sim_checkpoint 恢复 %d/%d 币种状态 | 现金合计=%.2fU | 累计成交=%d",
            restored,
            len(sims),
            total_eq,
            total_trd,
        )
    return restored


def save_sim_states(sims: dict[str, CvdMakerSim], db_path: Path) -> None:
    set_state(
        "sim_checkpoint",
        {sym: sim.to_state_dict() for sym, sim in sims.items()},
        db_path,
    )


async def run_multi_simulation(
    *,
    symbols: tuple[str, ...] = DEFAULT_SYMBOLS,
    db_path: Path = DB_PATH,
    duration_sec: float | None = None,
    log_interval_sec: float = 60.0,
    snapshot_interval_sec: float = 300.0,
    tick_throttle_sec: float = 1.0,
    maker_cfg: CvdMakerConfig | None = None,
) -> dict:
    """运行单进程多币种轻量级 CVD 做市模拟盘。"""
    init_db(db_path)
    cfg = maker_cfg or build_default_maker_config()

    trackers: dict[str, LightweightKlineTracker] = {
        sym: LightweightKlineTracker(sym, bar_history=60) for sym in symbols
    }
    sims: dict[str, CvdMakerSim] = {sym: CvdMakerSim(cfg) for sym in symbols}
    last_eval_mono: dict[str, float] = {sym: 0.0 for sym in symbols}
    restore_sim_states(sims, db_path)

    # 顺序预热 60 根 1m K 线，避免触发 Binance 瞬时限流
    for sym in symbols:
        try:
            klines = await asyncio.to_thread(fetch_seed_klines, sym, 60)
            seeded = trackers[sym].seed_from_rest_klines(klines[:-1])
            LOGGER.info(
                "预热完成: %-10s | %d bars | ATR=%.3f%%",
                sym,
                seeded,
                trackers[sym].atr_pct(60) * 100.0,
            )
            await asyncio.sleep(0.15)
        except Exception as exc:
            LOGGER.warning("预热 %s 失败（将继续纯实时启动）: %s", sym, exc)

    stop_event = asyncio.Event()
    stats = {"book_msgs": 0, "kline_msgs": 0, "eval_ticks": 0}
    last_log_mono = time.monotonic()
    last_snap_mono = 0.0

    def persist_snapshots(ts_ms: int) -> None:
        batch = []
        live_map = {}
        total_equity = 0.0
        total_init = cfg.initial_capital * len(symbols)
        for sym in symbols:
            tr = trackers[sym]
            if tr.mid <= 0:
                continue
            st = sims[sym].status_dict(ts_ms, tr)
            batch.append((sym, st))
            live_map[sym] = st
            total_equity += st["equity"]

        if not batch:
            return
        record_equity_snapshots_batch(batch, db_path)
        set_state(
            "live_status",
            {
                "symbols": list(symbols),
                "total_initial_capital": total_init,
                "total_equity": round(total_equity, 4),
                "total_pnl": round(total_equity - total_init, 4),
                "book_msgs": stats["book_msgs"],
                "kline_msgs": stats["kline_msgs"],
                "eval_ticks": stats["eval_ticks"],
                "per_symbol": live_map,
            },
            db_path,
        )
        save_sim_states(sims, db_path)

    def log_heartbeat(ts_ms: int) -> None:
        parts = []
        total_eq = 0.0
        total_trd = 0
        for sym in symbols:
            tr = trackers[sym]
            sim = sims[sym]
            if tr.mid <= 0:
                continue
            st = sim.status_dict(ts_ms, tr)
            total_eq += st["equity"]
            total_trd += st["trades_count"]
            short_sym = sym.replace("USDT", "")
            guard = "H" if st["daily_halted"] else ("C" if st["cooldown_remaining_sec"] > 0 else "")
            parts.append(
                f"{short_sym}:{st['equity']:.1f}({st['inv_units']:+d}{guard})"
            )
        total_init = cfg.initial_capital * len(symbols)
        LOGGER.info(
            "[BASKET %d] eq=%.2f (%+.2fU / %+.2f%%) trd=%d | msgs(b=%d,k=%d,ev=%d) | %s",
            len(symbols),
            total_eq,
            total_eq - total_init,
            (total_eq - total_init) / total_init * 100.0 if total_init > 0 else 0.0,
            total_trd,
            stats["book_msgs"],
            stats["kline_msgs"],
            stats["eval_ticks"],
            " ".join(parts),
        )

    def evaluate_symbol(sym: str, ts_ms: int, force: bool = False) -> None:
        nonlocal last_log_mono, last_snap_mono
        tr = trackers[sym]
        sim = sims[sym]
        if tr.best_bid <= 0 or tr.best_ask <= 0:
            return

        now_mono = time.monotonic()
        if not force:
            if (now_mono - last_eval_mono[sym]) < tick_throttle_sec and not _needs_immediate_tick(
                sim, tr.best_bid, tr.best_ask
            ):
                return

        last_eval_mono[sym] = now_mono
        stats["eval_ticks"] += 1
        fills = sim.on_tick(ts_ms, tr)
        if fills:
            for ev in fills:
                record_trade(sym, ev, db_path)
                LOGGER.info(
                    "[FILL] %-9s | %s %-12s @ %.4f | %.1fU | fee=%.4f | rpnl=%+.4f | inv=%+d | flow=%+.2f | %s",
                    sym,
                    ev["side"],
                    ev["action"],
                    ev["price"],
                    ev["notional"],
                    ev["fee"],
                    ev["realized_pnl"],
                    ev["inv_units"],
                    ev["flow_ratio"],
                    ev["reason"],
                )
            save_sim_states(sims, db_path)

        if last_snap_mono == 0.0 or (now_mono - last_snap_mono) >= snapshot_interval_sec:
            persist_snapshots(ts_ms)
            last_snap_mono = now_mono

        if (now_mono - last_log_mono) >= log_interval_sec:
            log_heartbeat(ts_ms)
            last_log_mono = now_mono

    book_ws_url = build_book_ws_url(symbols)
    kline_ws_url = build_kline_ws_url(symbols)

    async def ws_consumer(url: str, label: str) -> None:
        backoff = 1.0
        while not stop_event.is_set():
            proxy = resolve_proxy()
            try:
                LOGGER.info("连接 [%s] (%d 币): proxy=%s", label, len(symbols), proxy or "direct")
                async with websockets.connect(
                    url,
                    proxy=proxy,
                    ping_interval=20,
                    ping_timeout=20,
                    open_timeout=15,
                ) as ws:
                    backoff = 1.0
                    LOGGER.info("[%s] 已连接 (%s)", label, ",".join(symbols))
                    while not stop_event.is_set():
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
                        except asyncio.TimeoutError:
                            continue

                        msg = json.loads(raw)
                        stream = msg.get("stream", "")
                        data = msg.get("data", {})
                        sym = str(data.get("s", "")).upper()
                        if sym not in trackers:
                            continue

                        ts_ms = int(data.get("T") or data.get("E") or time.time() * 1000)
                        if stream.endswith("@bookTicker"):
                            stats["book_msgs"] += 1
                            trackers[sym].on_book_ticker(ts_ms, float(data["b"]), float(data["a"]))
                            evaluate_symbol(sym, ts_ms, force=False)
                        elif stream.endswith("@kline_1m"):
                            stats["kline_msgs"] += 1
                            k = data.get("k")
                            if isinstance(k, dict):
                                closed = trackers[sym].on_kline_1m(ts_ms, k)
                                evaluate_symbol(sym, ts_ms, force=closed)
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
        asyncio.create_task(ws_consumer(book_ws_url, "bookTicker")),
        asyncio.create_task(ws_consumer(kline_ws_url, "kline_1m")),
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
        final_ts = int(time.time() * 1000)
        persist_snapshots(final_ts)
        log_heartbeat(final_ts)

    return {
        "book_msgs": stats["book_msgs"],
        "kline_msgs": stats["kline_msgs"],
        "eval_ticks": stats["eval_ticks"],
        "trades_by_symbol": {sym: sim.account.trades_count for sym, sim in sims.items()},
    }
