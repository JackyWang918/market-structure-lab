"""Real-time Binance public WebSocket runner for 12-pair A/B paper simulator (zero API keys)."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import logging
from pathlib import Path
import time
from typing import Any
from urllib.request import getproxies

import requests
import websockets

from .config import (
    DB_PATH,
    FAPI_BASE,
    PAIRS,
    SYMBOLS,
    PairsSimConfig,
    build_market_ws_url,
    build_public_ws_url,
)
from .ledgers import KlineTakerLedger, MakerHedgeLedger
from .storage import init_db, record_equity_snapshot, record_maker_attempt, record_trade, set_state
from .tracker import MultiSymbolTracker

LOGGER = logging.getLogger("pairs_micro_sim")


def resolve_proxy() -> str | None:
    proxies = getproxies()
    return proxies.get("https") or proxies.get("http") or None


def _build_session() -> requests.Session:
    session = requests.Session()
    proxy = resolve_proxy()
    if proxy:
        session.proxies = {"http": proxy, "https": proxy}
    return session


def fetch_seed_klines_all(symbols: tuple[str, ...] = SYMBOLS, limit: int = 180) -> dict[str, list]:
    """Fetch last `limit` 5m klines for all 19 symbols in parallel (excludes currently open bar)."""
    def _one(sym: str) -> tuple[str, list]:
        session = _build_session()
        r = session.get(
            f"{FAPI_BASE}/fapi/v1/klines",
            params={"symbol": sym, "interval": "5m", "limit": limit},
            timeout=15,
        )
        r.raise_for_status()
        rows = r.json()
        return sym, rows[:-1] if len(rows) > 1 else []

    out: dict[str, list] = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        for sym, rows in pool.map(_one, symbols):
            out[sym] = rows
    return out


def fetch_premium_index_all(symbols: tuple[str, ...] = SYMBOLS) -> dict[str, tuple[float, int]]:
    """Fetch latest funding rate and nextFundingTime for tracked symbols."""
    sym_set = set(symbols)
    session = _build_session()
    r = session.get(f"{FAPI_BASE}/fapi/v1/premiumIndex", timeout=15)
    r.raise_for_status()
    out: dict[str, tuple[float, int]] = {}
    for item in r.json():
        sym = item.get("symbol")
        if sym in sym_set:
            out[sym] = (float(item.get("lastFundingRate", 0.0)), int(item.get("nextFundingTime", 0)))
    return out


async def run_live_simulation(
    *,
    db_path: Path = DB_PATH,
    duration_sec: float | None = None,
    log_interval_sec: float = 30.0,
    snapshot_interval_sec: float = 60.0,
    cfg: PairsSimConfig | None = None,
) -> dict[str, Any]:
    """Run Ledger A (Maker+Hedge) and Ledger B (5m-close Taker) across all 12 pairs."""
    sim_cfg = cfg or PairsSimConfig()
    init_db(db_path)

    tracker = MultiSymbolTracker(symbols=SYMBOLS, pairs=PAIRS)
    ledger_a = MakerHedgeLedger(sim_cfg)
    ledger_b = KlineTakerLedger(sim_cfg)

    # 1. Warm-start 12h+ 5m klines & funding rates from public REST
    try:
        seeded_map = await asyncio.to_thread(fetch_seed_klines_all, SYMBOLS, max(180, sim_cfg.window_bars + 20))
        total_bars = sum(tracker.seed_from_rest_klines(sym, rows) for sym, rows in seeded_map.items())
        LOGGER.info("5m 历史预热完成: %d 个标的共加载 %d 根已收盘 K 线", len(seeded_map), total_bars)
    except Exception as exc:
        LOGGER.warning("5m 历史预热失败（将继续等待实时 K 线积累）: %s", exc)

    try:
        fr_map = await asyncio.to_thread(fetch_premium_index_all, SYMBOLS)
        for sym, (fr, nxt) in fr_map.items():
            tracker.update_funding(sym, fr, nxt)
        LOGGER.info("资金费率初始化完成: %d 个标的", len(fr_map))
    except Exception as exc:
        LOGGER.warning("资金费率初始化失败: %s", exc)

    stop_event = asyncio.Event()
    stats = {"book_msgs": 0, "kline_closes": 0}
    last_log_mono = time.monotonic()
    last_snap_mono = 0.0
    # Track pairs that already got both symbols' close for a given 5m bar open_time_ms
    closed_bar_seen: dict[str, int] = {}
    pair_bar_processed: dict[str, int] = {}
    last_flat_eval_ms: dict[str, int] = {}

    def persist_snapshots(ts_ms: int) -> None:
        sa_snap = ledger_a.status_dict(ts_ms, tracker)
        sb_snap = ledger_b.status_dict(ts_ms, tracker)
        record_equity_snapshot(sa_snap, db_path)
        record_equity_snapshot(sb_snap, db_path)

        sigs = sorted(
            tracker.latest_signals().values(),
            key=lambda x: abs(x.z_live),
            reverse=True,
        )
        top_z = [
            {
                "pair": s.pair_key,
                "sector": s.sector,
                "z_live": round(s.z_live, 3),
                "z_close": round(s.z_close, 3),
                "beta": round(s.beta, 3),
                "exp_move_pct": round(s.expected_move_live * 100.0, 3),
                "maker_leg": s.sym_a if s.higher_vol_leg == "A" else s.sym_b,
            }
            for s in sigs[:6]
        ]
        set_state(
            "live_status",
            {
                "ready_symbols": tracker.ready_symbols_count(sim_cfg.window_bars),
                "total_symbols": len(SYMBOLS),
                "total_pairs": len(PAIRS),
                "book_msgs": stats["book_msgs"],
                "kline_closes": stats["kline_closes"],
                "entry_z": sim_cfg.entry_z,
                "min_expected_move_pct": round(sim_cfg.min_expected_move * 100.0, 2),
                "ledger_a": sa_snap,
                "ledger_b": sb_snap,
                "top_z_pairs": top_z,
            },
            db_path,
        )

    def log_heartbeat(ts_ms: int) -> None:
        sa_snap = ledger_a.status_dict(ts_ms, tracker)
        sb_snap = ledger_b.status_dict(ts_ms, tracker)
        sigs = sorted(tracker.latest_signals().values(), key=lambda x: abs(x.z_live), reverse=True)
        top_txt = (
            ", ".join(f"{s.pair_key.replace('USDT','')}:{s.z_live:+.2f}" for s in sigs[:3])
            if sigs
            else "warming"
        )
        fr_rate = (
            f"{sa_snap['maker_fills']}/{sa_snap['maker_attempts']}"
            if sa_snap["maker_attempts"]
            else "0/0"
        )
        LOGGER.info(
            "[12-PAIRS] ready=%d/%d msgs(b=%d,k5m=%d) topZ=[%s] | "
            "A(Maker+Hedge): eq=%.2f uPnL=%+.2f open=%d pend=%d trd=%d mkr=%s lr=%+.1fbp | "
            "B(5mTaker): eq=%.2f uPnL=%+.2f open=%d trd=%d",
            tracker.ready_symbols_count(sim_cfg.window_bars),
            len(SYMBOLS),
            stats["book_msgs"],
            stats["kline_closes"],
            top_txt,
            sa_snap["equity"],
            sa_snap["unrealized_pnl"],
            sa_snap["open_pairs"],
            sa_snap["pending_makers"],
            sa_snap["trades_count"],
            fr_rate,
            sa_snap["avg_leg_risk_bps"],
            sb_snap["equity"],
            sb_snap["unrealized_pnl"],
            sb_snap["open_pairs"],
            sb_snap["trades_count"],
        )

    def _is_pair_active(pair_key: str) -> bool:
        return (
            pair_key in ledger_a.positions
            or pair_key in ledger_a.pending_makers
            or pair_key in ledger_a.pending_hedges
            or pair_key in ledger_b.positions
        )

    def evaluate_pairs(pairs_subset: list[tuple[str, str, str]], ts_ms: int, is_bar_close: bool) -> None:
        nonlocal last_log_mono, last_snap_mono
        throttle_ms = sim_cfg.flat_eval_throttle_ms
        evaluated_any = False
        for sym_a, sym_b, sec in pairs_subset:
            pk = f"{sym_a}/{sym_b}"
            if not is_bar_close and throttle_ms > 0 and not _is_pair_active(pk):
                prev_ms = last_flat_eval_ms.get(pk, 0)
                if (ts_ms - prev_ms) < throttle_ms:
                    continue
                last_flat_eval_ms[pk] = ts_ms

            evaluated_any = True
            sig = tracker.compute_pair_signal(
                sym_a, sym_b, sec, ts_ms,
                window_bars=sim_cfg.window_bars,
                beta_min=sim_cfg.beta_min,
                beta_max=sim_cfg.beta_max,
            )
            if sig is None:
                continue

            trades_a, attempts_a = ledger_a.on_tick(ts_ms, sig, tracker, is_bar_close=is_bar_close)
            for att in attempts_a:
                record_maker_attempt(att, db_path)
                LOGGER.info(
                    "[MAKER] %s %s | %s %s @ %.6f -> %s (%.1fs | z=%.2f->%.2f)",
                    att["pair"], att["phase"], att["maker_symbol"], att["side"],
                    att["quote_price"], att["outcome"], att["wait_sec"],
                    att["z_at_place"], att["z_at_end"],
                )
            for tr in trades_a:
                record_trade(tr, db_path)
                LOGGER.info(
                    "[CLOSE-A] %s dir=%+d | net=%+.3fU (px=%+.3f fund=%+.3f fee=%.3f lr=%+.1fbp) | %s -> %s (%s)",
                    tr["pair"], tr["direction"], tr["net_pnl"], tr["price_pnl"],
                    tr["funding_pnl"], tr["fees"], tr["leg_risk_bps"],
                    tr["entry_mode"], tr["exit_mode"], tr["reason"],
                )

            trades_b = ledger_b.on_tick(ts_ms, sig, tracker, is_bar_close=is_bar_close)
            for tr in trades_b:
                record_trade(tr, db_path)
                LOGGER.info(
                    "[CLOSE-B] %s dir=%+d | net=%+.3fU (px=%+.3f fund=%+.3f fee=%.3f) | %s",
                    tr["pair"], tr["direction"], tr["net_pnl"], tr["price_pnl"],
                    tr["funding_pnl"], tr["fees"], tr["reason"],
                )

        if not evaluated_any:
            return
        now_mono = time.monotonic()
        if last_snap_mono == 0.0 or (now_mono - last_snap_mono) >= snapshot_interval_sec:
            persist_snapshots(ts_ms)
            last_snap_mono = now_mono
        if (now_mono - last_log_mono) >= log_interval_sec:
            log_heartbeat(ts_ms)
            last_log_mono = now_mono

    async def ws_consumer(url: str, label: str) -> None:
        backoff = 1.0
        while not stop_event.is_set():
            proxy = resolve_proxy()
            try:
                LOGGER.info("连接 [%s] (19 symbols, proxy=%s)", label, proxy or "direct")
                async with websockets.connect(
                    url,
                    proxy=proxy,
                    ping_interval=20,
                    ping_timeout=20,
                    open_timeout=15,
                    max_size=2**22,
                ) as ws:
                    backoff = 1.0
                    LOGGER.info("[%s] 已连接", label)
                    while not stop_event.is_set():
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
                        except asyncio.TimeoutError:
                            # Still check pending hedge timers during quiet ticks
                            now_ms = int(time.time() * 1000)
                            if ledger_a.pending_hedges or ledger_a.pending_makers:
                                evaluate_pairs(list(PAIRS), now_ms, is_bar_close=False)
                            continue

                        msg = json.loads(raw)
                        stream = msg.get("stream", "")
                        data = msg.get("data", {})
                        ts_ms = int(data.get("T") or data.get("E") or time.time() * 1000)

                        if stream.endswith("@bookTicker"):
                            sym = str(data.get("s", "")).upper()
                            if sym in tracker.states:
                                stats["book_msgs"] += 1
                                tracker.on_book_ticker(sym, ts_ms, float(data["b"]), float(data["a"]))
                                evaluate_pairs(tracker.symbol_to_pairs[sym], ts_ms, is_bar_close=False)
                        elif stream.endswith("@kline_5m"):
                            k = data.get("k", {})
                            if k.get("x"):  # closed 5m candle
                                sym = str(k.get("s", "")).upper()
                                open_ms = int(k["t"])
                                close_px = float(k["c"])
                                if sym in tracker.states:
                                    stats["kline_closes"] += 1
                                    tracker.on_closed_5m_bar(sym, open_ms, close_px)
                                    closed_bar_seen[sym] = open_ms
                                    # Trigger bar-close evaluation for any pair where BOTH legs closed open_ms
                                    ready_pairs = []
                                    for a, b, sec in tracker.symbol_to_pairs[sym]:
                                        pk = f"{a}/{b}"
                                        if (
                                            closed_bar_seen.get(a) == open_ms
                                            and closed_bar_seen.get(b) == open_ms
                                            and pair_bar_processed.get(pk, 0) < open_ms
                                        ):
                                            pair_bar_processed[pk] = open_ms
                                            ready_pairs.append((a, b, sec))
                                    if ready_pairs:
                                        evaluate_pairs(ready_pairs, ts_ms, is_bar_close=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if stop_event.is_set():
                    break
                LOGGER.warning("[%s] 断开，%.1fs 后重连: %s", label, backoff, exc)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 30.0)

    async def funding_poller() -> None:
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=sim_cfg.funding_poll_sec)
                break
            except asyncio.TimeoutError:
                pass
            try:
                fr_map = await asyncio.to_thread(fetch_premium_index_all, SYMBOLS)
                for sym, (fr, nxt) in fr_map.items():
                    tracker.update_funding(sym, fr, nxt)
            except Exception as exc:
                LOGGER.warning("刷新资金费率失败: %s", exc)

    async def timer_guard() -> None:
        if duration_sec is not None:
            await asyncio.sleep(duration_sec)
            stop_event.set()

    tasks = [
        asyncio.create_task(ws_consumer(build_public_ws_url(), "bookTicker")),
        asyncio.create_task(ws_consumer(build_market_ws_url(), "kline_5m")),
        asyncio.create_task(funding_poller()),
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
        "kline_closes": stats["kline_closes"],
        "ready_symbols": tracker.ready_symbols_count(sim_cfg.window_bars),
        "ledger_a_trades": ledger_a.trades_count,
        "ledger_b_trades": ledger_b.trades_count,
    }
