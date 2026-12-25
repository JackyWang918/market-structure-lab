"""Cross-Asset 5-Year (2022-01 ~ 2026-12) Blind Audit: TREND_2 (Drop Rebound) vs COMBO_B2 across ETH / BTC / SOL.

Strictly zero-lookahead, true next-bar-open fills, true hourly Mark-to-Market (MTM) drawdown,
using the production eth_pulse_live.strategy logic (with clean leg-whitelist switch).

Tests:
  1. ETHUSDT / BTCUSDT / SOLUSDT: COMBO_B2 (3-leg) vs TREND_2 (2-leg: Breakdown Short + Pulse Pullback Long)
     vs Single Legs, under Baseline / DVOL Double Gate / Local RV7<P70 Gate
  2. Pure OOS (2022-01 ~ 2024-11) vs IS (2024-12 ~ 2026-12) vs Full 5Y (2022-01 ~ 2026-12)
  3. Year-by-year (2022 / 2023 / 2024 / 2025 / 2026) per coin
  4. Top-5% Winning Trade Removal + 1x / 2x / 3x Fee & Stop-Slippage Stress Test
  5. Pulse-threshold plateau check (0.35% / 0.50% / 0.65%) across all 3 coins
  6. Equal-weight Multi-Coin Portfolio synergy (ETH + BTC + SOL) & pairwise daily return correlations
"""

from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
import math
from pathlib import Path
import sqlite3
import statistics
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from eth_pulse_live.config import LIGHT_QUANTITY, NORMAL_QUANTITY
from eth_pulse_live.strategy import (
    BREAKDOWN_SHORT_REASON,
    PULSE_PULLBACK_CLOSE_TOLERANCE,
    PULSE_PULLBACK_REASON,
    REBOUND_LONG_REASON,
    ActivePosition,
    resolve_entry_quantity,
)
from zec_replay.backtest import Setup, exit_reason, find_entry
from zec_replay.data import Candle, completed_daily_window, replay_window
from zec_replay.deepseek import Position
from zec_replay.price_action import Direction, describe_price_action

ETH_DB = PROJECT_ROOT / "data" / "ETHUSDT_5y_dvol_audit.sqlite3"
MULTI_DB = PROJECT_ROOT / "data" / "BTC_SOL_5y_dvol_audit.sqlite3"

OOS_START_MS = int(datetime(2022, 1, 1, 0, 0, tzinfo=UTC).timestamp() * 1000)
IS_START_MS = int(datetime(2024, 12, 1, 0, 0, tzinfo=UTC).timestamp() * 1000)
DISASTER_STOP_PCT = 0.03
RV7_HOURS = 168
LOOKBACK_DAYS = 60
ANN_FACTOR = math.sqrt(8760.0) * 100.0


@dataclass(frozen=True)
class HourPrecomp:
    raw_signal: Setup | None
    daily_dir: Direction | None
    max_body: float
    prev_up_body: float
    pb_geom_ok: bool


@dataclass(frozen=True)
class TradeRecord:
    open_ms: int
    close_ms: int
    side: str
    reason: str
    net_u: float


def load_symbol_dataset(symbol: str, eth_dvol_ref: dict[int, float] | None = None):
    if symbol == "ETHUSDT":
        with closing(sqlite3.connect(ETH_DB, timeout=30)) as db:
            h1_rows = db.execute(
                "SELECT open_time_ms, close_time_ms, open, high, low, close, volume_eth "
                "FROM klines_1h ORDER BY open_time_ms"
            ).fetchall()
            pulse_rows = db.execute(
                "SELECT open_time_ms, bar_count, max_up_body, max_down_body FROM pulse_1h"
            ).fetchall()
            dvol_rows = db.execute("SELECT open_time_ms, close FROM dvol_1h ORDER BY open_time_ms").fetchall()
        dvol_map = {ts: val for ts, val in dvol_rows}
    else:
        with closing(sqlite3.connect(MULTI_DB, timeout=30)) as db:
            h1_rows = db.execute(
                "SELECT open_time_ms, close_time_ms, open, high, low, close, volume "
                "FROM klines_1h WHERE symbol=? ORDER BY open_time_ms",
                (symbol,),
            ).fetchall()
            pulse_rows = db.execute(
                "SELECT open_time_ms, bar_count, max_up_body, max_down_body "
                "FROM pulse_1h WHERE symbol=?",
                (symbol,),
            ).fetchall()
            if symbol == "BTCUSDT":
                dvol_rows = db.execute(
                    "SELECT open_time_ms, close FROM dvol_1h WHERE currency='BTC' ORDER BY open_time_ms"
                ).fetchall()
                dvol_map = {ts: val for ts, val in dvol_rows}
            else:
                dvol_map = eth_dvol_ref or {}

    pulse_map = {ts: (cnt, up, dn) for ts, cnt, up, dn in pulse_rows}
    candles = tuple(
        Candle(
            open_time=datetime.fromtimestamp(r[0] / 1000, tz=UTC),
            close_time=datetime.fromtimestamp(r[1] / 1000, tz=UTC),
            open=r[2],
            high=r[3],
            low=r[4],
            close=r[5],
            volume=r[6],
        )
        for r in h1_rows
    )

    n = len(h1_rows)
    closes = [r[5] for r in h1_rows]

    # Causal rolling RV7
    ps1 = [0.0] * n
    ps2 = [0.0] * n
    for i in range(1, n):
        a, b = closes[i - 1], closes[i]
        lr = math.log(b / a) if (a > 0 and b > 0) else 0.0
        ps1[i] = ps1[i - 1] + lr
        ps2[i] = ps2[i - 1] + lr * lr

    rv7_arr: list[float | None] = [None] * n
    for i in range(RV7_HOURS, n):
        s1 = ps1[i] - ps1[i - RV7_HOURS]
        s2 = ps2[i] - ps2[i - RV7_HOURS]
        var = max(0.0, (s2 - (s1 * s1) / RV7_HOURS) / (RV7_HOURS - 1))
        rv7_arr[i] = math.sqrt(var) * ANN_FACTOR

    # Causal forward-filled DVOL
    dvol_arr: list[float | None] = [None] * n
    last_d: float | None = None
    for i, r in enumerate(h1_rows):
        v = dvol_map.get(r[0])
        if v is not None:
            last_d = v
            dvol_arr[i] = v
        else:
            dvol_arr[i] = last_d

    lookback_h = LOOKBACK_DAYS * 24
    feat_arr: list[dict[str, float | None]] = [{} for _ in range(n)]
    for i in range(n):
        d = dvol_arr[i]
        rv = rv7_arr[i]
        d_p60 = None
        rv_p60 = None
        if i >= lookback_h and d is not None:
            w = [dvol_arr[j] for j in range(i - lookback_h, i + 1, 6) if dvol_arr[j] is not None]
            if len(w) >= 100:
                if w[-1] != d:
                    w.append(d)
                d_p60 = sum(1 for x in w if x <= d) / len(w)
        if i >= lookback_h + RV7_HOURS and rv is not None:
            w = [rv7_arr[j] for j in range(i - lookback_h, i + 1, 6) if rv7_arr[j] is not None]
            if len(w) >= 100:
                if w[-1] != rv:
                    w.append(rv)
                rv_p60 = sum(1 for x in w if x <= rv) / len(w)
        feat_arr[i] = {"dvol": d, "rv7": rv, "p60": d_p60, "rv7_p60": rv_p60}

    # Precompute 1h structure + pulse features once (threshold-agnostic so we can test 0.35/0.50/0.65% instantly)
    precomp: list[HourPrecomp | None] = [None] * n
    for i in range(60, n):
        open_ms = h1_rows[i][0]
        if open_ms < OOS_START_MS:
            continue
        win_start = max(0, i - 350)
        sub = candles[win_start : i + 1]
        idx = len(sub) - 1
        window = replay_window(sub, idx)
        daily = completed_daily_window(sub, idx)
        daily_dir = describe_price_action(daily).direction if daily else None
        raw_sig = find_entry(window, daily_dir)

        cnt, up, dn = pulse_map.get(open_ms, (0, 0.0, 0.0))
        max_body = max(up, dn) if cnt > 0 else 0.0
        p_cnt, p_up, _ = pulse_map.get(h1_rows[i - 1][0], (0, 0.0, 0.0))
        prev_up = p_up if p_cnt > 0 else 0.0

        sig_bar, conf_bar = candles[i - 1], candles[i]
        pb_geom_ok = (
            sig_bar.close > sig_bar.open
            and conf_bar.low >= (sig_bar.open + sig_bar.close) / 2.0
            and conf_bar.close >= sig_bar.close * PULSE_PULLBACK_CLOSE_TOLERANCE
        )
        precomp[i] = HourPrecomp(raw_sig, daily_dir, max_body, prev_up, pb_geom_ok)

    print(f"[{symbol}] Loaded {n:,} 1h bars | precomputed signals", flush=True)
    return h1_rows, candles, feat_arr, precomp, dvol_map


def resolve_filtered_signal(
    i: int,
    candles: tuple[Candle, ...],
    pc: HourPrecomp,
    allowed_legs: frozenset[str],
    pulse_threshold: float,
) -> tuple[Setup | None, Decimal | None]:
    raw_sig = pc.raw_signal
    daily_dir = pc.daily_dir
    has_pulse = pc.max_body >= pulse_threshold
    filtered: Setup | None = None
    open_qty: Decimal | None = None

    if raw_sig is not None and raw_sig.reason in allowed_legs:
        if raw_sig.reason == BREAKDOWN_SHORT_REASON:
            if has_pulse and daily_dir != Direction.UP:
                qty, _ = resolve_entry_quantity(raw_sig, candles[i].close)
                filtered = replace(raw_sig, quantity=float(qty))
                open_qty = qty
        elif raw_sig.reason == REBOUND_LONG_REASON:
            if has_pulse:
                qty, _ = resolve_entry_quantity(raw_sig, candles[i].close)
                filtered = replace(raw_sig, quantity=float(qty))
                open_qty = qty

    if filtered is None and PULSE_PULLBACK_REASON in allowed_legs:
        if pc.pb_geom_ok and pc.prev_up_body >= pulse_threshold and daily_dir != Direction.DOWN:
            inv = min(candles[i - 1].low, candles[i].low)
            filtered = Setup(Position.LONG, float(NORMAL_QUANTITY), PULSE_PULLBACK_REASON, inv)
            open_qty = NORMAL_QUANTITY

    return filtered, open_qty


def simulate(
    h1_rows,
    candles,
    feat_arr,
    precomp,
    *,
    start_ms: int,
    end_ms: int,
    allowed_legs: frozenset[str],
    gate_fn,
    pulse_threshold: float = 0.005,
    fee_rate: float = 0.0005,
    stop_slip: float = 0.0,
    init_cap: float = 1000.0,
):
    active: ActivePosition | None = None
    active_qty = 0.0
    active_open_ms = 0
    trades: list[TradeRecord] = []

    cash = init_cap
    peak_mtm = init_cap
    mdd_mtm_u = 0.0
    mdd_mtm_pct = 0.0
    cur_uw = 0
    max_uw = 0
    daily_mtm_eq: dict[int, float] = {}
    last_eval_i: int | None = None
    n = len(h1_rows)

    for i in range(60, n):
        open_ms = h1_rows[i][0]
        if open_ms < start_ms:
            continue
        if open_ms >= end_ms:
            break
        last_eval_i = i

        hi, lo, close_px = h1_rows[i][3], h1_rows[i][4], h1_rows[i][5]
        fill_px = h1_rows[i + 1][2] if i + 1 < n else close_px

        # 1. Intra-hour worst MTM & -3% disaster stop
        if active is not None:
            ep = active.entry_price
            stop_px = active.disaster_stop_price
            hit_stop = False
            if stop_px is not None:
                if active.side == "LONG" and lo <= stop_px:
                    hit_stop = True
                elif active.side == "SHORT" and hi >= stop_px:
                    hit_stop = True

            if active.side == "LONG":
                worst_mark = max(lo, stop_px * (1.0 - stop_slip)) if stop_px is not None else lo
                worst_unreal = (worst_mark - ep) * active_qty - ep * active_qty * fee_rate
            else:
                worst_mark = min(hi, stop_px * (1.0 + stop_slip)) if stop_px is not None else hi
                worst_unreal = (ep - worst_mark) * active_qty - ep * active_qty * fee_rate
            eq_w = cash + worst_unreal
            if eq_w > peak_mtm:
                peak_mtm = eq_w
            dd_u = eq_w - peak_mtm
            dd_pct = dd_u / peak_mtm if peak_mtm > 0 else 0.0
            if dd_u < mdd_mtm_u:
                mdd_mtm_u = dd_u
            if dd_pct < mdd_mtm_pct:
                mdd_mtm_pct = dd_pct

            if hit_stop and stop_px is not None:
                xp = stop_px * (1.0 - stop_slip) if active.side == "LONG" else stop_px * (1.0 + stop_slip)
                gross = (xp - ep) * active_qty if active.side == "LONG" else (ep - xp) * active_qty
                fee = (ep + xp) * active_qty * fee_rate
                net = gross - fee
                cash += net
                trades.append(TradeRecord(active_open_ms, open_ms, active.side, active.reason, net))
                active = None
                active_qty = 0.0

        # 2. Hour-close signal & exit evaluation
        pc = precomp[i]
        filt_sig, open_qty_dec = resolve_filtered_signal(i, candles, pc, allowed_legs, pulse_threshold)

        action = "HOLD_FLAT"
        if active is not None:
            window = replay_window(candles, i)
            exit_note = exit_reason(active.to_holding(), window, pc.raw_signal)
            if exit_note is None:
                action = "HOLD_POSITION"
            elif filt_sig is not None:
                sig_side = "LONG" if filt_sig.position == Position.LONG else "SHORT"
                if sig_side != active.side:
                    action = "REVERSE_LONG" if sig_side == "LONG" else "REVERSE_SHORT"
                    open_qty_dec = LIGHT_QUANTITY
                else:
                    action = "CLOSE"
            else:
                action = "CLOSE"
        elif filt_sig is not None:
            sig_side = "LONG" if filt_sig.position == Position.LONG else "SHORT"
            action = "OPEN_LONG" if sig_side == "LONG" else "OPEN_SHORT"

        # 3. Exit / Reverse close
        if action in ("CLOSE", "REVERSE_LONG", "REVERSE_SHORT") and active is not None:
            ep = active.entry_price
            xp = fill_px
            gross = (xp - ep) * active_qty if active.side == "LONG" else (ep - xp) * active_qty
            fee = (ep + xp) * active_qty * fee_rate
            net = gross - fee
            cash += net
            trades.append(TradeRecord(active_open_ms, open_ms, active.side, active.reason, net))
            active = None
            active_qty = 0.0

        # 4. Entry / Reverse open (apply gate)
        if action in ("OPEN_LONG", "OPEN_SHORT", "REVERSE_LONG", "REVERSE_SHORT") and filt_sig is not None:
            if gate_fn(feat_arr[i]):
                side = "LONG" if action.endswith("LONG") else "SHORT"
                raw_qty = open_qty_dec if open_qty_dec is not None else Decimal(str(filt_sig.quantity))
                is_normal = float(raw_qty) >= float(NORMAL_QUANTITY) - 1e-9
                notional_u = init_cap if is_normal else init_cap * 0.5
                qty = notional_u / fill_px
                stop_px = fill_px * (1.0 - DISASTER_STOP_PCT) if side == "LONG" else fill_px * (1.0 + DISASTER_STOP_PCT)
                active = ActivePosition(
                    side=side,
                    quantity=raw_qty,
                    entry_price=fill_px,
                    opened_at=candles[i + 1].open_time if i + 1 < n else candles[i].open_time,
                    reason=filt_sig.reason,
                    invalidation=filt_sig.invalidation,
                    disaster_stop_price=stop_px,
                )
                active_qty = qty
                active_open_ms = open_ms

        # 5. Hour-end MTM tracking
        if active is not None:
            ep = active.entry_price
            unreal = (close_px - ep) * active_qty if active.side == "LONG" else (ep - close_px) * active_qty
            unreal -= ep * active_qty * fee_rate
        else:
            unreal = 0.0
        eq_end = cash + unreal
        if eq_end >= peak_mtm:
            peak_mtm = eq_end
            cur_uw = 0
        else:
            cur_uw += 1
            if cur_uw > max_uw:
                max_uw = cur_uw
            dd_u = eq_end - peak_mtm
            dd_pct = dd_u / peak_mtm if peak_mtm > 0 else 0.0
            if dd_u < mdd_mtm_u:
                mdd_mtm_u = dd_u
            if dd_pct < mdd_mtm_pct:
                mdd_mtm_pct = dd_pct
        daily_mtm_eq[open_ms // 86_400_000] = eq_end

    if active is not None and last_eval_i is not None:
        ep = active.entry_price
        xp = h1_rows[last_eval_i][5]
        gross = (xp - ep) * active_qty if active.side == "LONG" else (ep - xp) * active_qty
        fee = (ep + xp) * active_qty * fee_rate
        net = gross - fee
        cash += net
        trades.append(TradeRecord(active_open_ms, h1_rows[last_eval_i][0], active.side, active.reason, net))

    return summarize(trades, daily_mtm_eq, mdd_mtm_pct, max_uw, start_ms, end_ms, init_cap)


def summarize(trades, daily_mtm_eq, mdd_mtm_pct, max_uw_h, start_ms, end_ms, init_cap):
    ps = [t.net_u for t in trades]
    n = len(ps)
    tot = sum(ps)
    wr = sum(1 for p in ps if p > 0) / n * 100.0 if n else 0.0
    g = sum(p for p in ps if p > 0)
    l = -sum(p for p in ps if p < 0)
    pf = g / l if l > 0 else (99.9 if g > 0 else 0.0)

    k_drop = max(1, math.ceil(n * 0.05)) if n >= 5 else 0
    rem = sorted(ps, reverse=True)[k_drop:]
    rem_tot = sum(rem)
    rem_g = sum(p for p in rem if p > 0)
    rem_l = -sum(p for p in rem if p < 0)
    rem_pf = rem_g / rem_l if rem_l > 0 else (99.9 if rem_g > 0 else 0.0)

    days = sorted(daily_mtm_eq.keys())
    d_rets: dict[int, float] = {}
    prev_eq = init_cap
    for d in days:
        cur_eq = daily_mtm_eq[d]
        d_rets[d] = (cur_eq - prev_eq) / init_cap
        prev_eq = cur_eq
    vals = list(d_rets.values())
    years = max(len(days), 1) / 365.0
    ann_ret = (tot / init_cap) / years
    calmar = ann_ret / abs(mdd_mtm_pct) if mdd_mtm_pct < 0 else 99.9
    sd = statistics.stdev(vals) if len(vals) > 1 else 0.0
    sharpe = (statistics.mean(vals) / sd) * math.sqrt(365.0) if sd > 0 else 0.0

    max_gap = 0.0
    if trades:
        pts = [start_ms] + [t.open_ms for t in trades] + [min(end_ms, days[-1] * 86_400_000 if days else end_ms)]
        max_gap = max((b - a) / 86_400_000 for a, b in zip(pts, pts[1:]))
    max_cl = cur_cl = 0
    for p in ps:
        if p <= 0:
            cur_cl += 1
            max_cl = max(max_cl, cur_cl)
        else:
            cur_cl = 0

    return {
        "n": n,
        "wr": wr,
        "ret": tot / init_cap * 100.0,
        "pf": pf,
        "mdd": mdd_mtm_pct * 100.0,
        "sh": sharpe,
        "cal": calmar,
        "ex5_ret": rem_tot / init_cap * 100.0,
        "ex5_pf": rem_pf,
        "gap": max_gap,
        "uw": max_uw_h / 24.0,
        "cl": max_cl,
        "d_rets": d_rets,
        "trades": trades,
    }


def fmt(label: str, r: dict) -> str:
    return (
        f"{label:<36} | N={r['n']:3d} WR={r['wr']:4.1f}% Ret={r['ret']:+6.1f}% PF={r['pf']:4.2f} "
        f"MTM_DD={r['mdd']:+6.1f}% Sh={r['sh']:4.2f} Cal={r['cal']:4.2f} "
        f"| Ex5%:{r['ex5_ret']:+6.1f}%(PF{r['ex5_pf']:4.2f}) | Gap={r['gap']:3.0f}d UW={r['uw']:4.0f}d CL={r['cl']:2d}"
    )


def pearson(xs: list[float], ys: list[float]) -> float:
    mx, my = statistics.mean(xs), statistics.mean(ys)
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    return num / (dx * dy) if dx > 0 and dy > 0 else 0.0


def main() -> None:
    eth_h1, eth_c, eth_f, eth_pc, eth_dvol_map = load_symbol_dataset("ETHUSDT")
    btc_h1, btc_c, btc_f, btc_pc, _ = load_symbol_dataset("BTCUSDT")
    sol_h1, sol_c, sol_f, sol_pc, _ = load_symbol_dataset("SOLUSDT", eth_dvol_ref=eth_dvol_map)

    end_ms = min(eth_h1[-1][0], btc_h1[-1][0], sol_h1[-1][0]) + 3_600_000
    datasets = {
        "ETHUSDT": (eth_h1, eth_c, eth_f, eth_pc),
        "BTCUSDT": (btc_h1, btc_c, btc_f, btc_pc),
        "SOLUSDT": (sol_h1, sol_c, sol_f, sol_pc),
    }

    LEGS_3 = frozenset({BREAKDOWN_SHORT_REASON, REBOUND_LONG_REASON, PULSE_PULLBACK_REASON})
    LEGS_2 = frozenset({BREAKDOWN_SHORT_REASON, PULSE_PULLBACK_REASON})
    LEG_PB = frozenset({PULSE_PULLBACK_REASON})
    LEG_BD = frozenset({BREAKDOWN_SHORT_REASON})
    LEG_RB = frozenset({REBOUND_LONG_REASON})

    gate_none = lambda f: True
    gate_dvol = lambda f: not ((f["p60"] is not None and f["p60"] >= 0.75) or (f["dvol"] is not None and f["rv7"] is not None and f["dvol"] < f["rv7"]))
    gate_rv70 = lambda f: not (f["rv7_p60"] is not None and f["rv7_p60"] >= 0.70)

    # For SOL, we test local RV7<P70 and ETH-DVOL macro gate (ETH DVOL < P75 & ETH DVOL >= ETH RV7)
    eth_macro_gate_by_ts = {eth_h1[i][0]: gate_dvol(eth_f[i]) for i in range(len(eth_h1))}

    # -------------------------------------------------------------------------
    # PART 1: STRICT ZERO-RETUNING (0.50% pulse) — 3 Coins x (COMBO_B2 vs TREND_2)
    # -------------------------------------------------------------------------
    for sym in ("ETHUSDT", "BTCUSDT", "SOLUSDT"):
        h1, c, f, pc = datasets[sym]
        print("\n" + "=" * 126)
        print(f"PART 1 | [{sym}] 零调参盲测 (1m脉冲=0.50%, 硬损=-3%, 等名义 1000U/500U, Next-Open, 真实 MTM)")
        print("=" * 126)

        if sym in ("ETHUSDT", "BTCUSDT"):
            g_list = [("无过滤", gate_none), ("DVOL双排雷", gate_dvol), ("本地RV7<P70", gate_rv70)]
        else:
            # Build SOL macro ETH-DVOL gate via feat_arr wrapper
            for i in range(len(h1)):
                f[i]["eth_macro_ok"] = 1.0 if eth_macro_gate_by_ts.get(h1[i][0], True) else 0.0
            g_list = [
                ("无过滤", gate_none),
                ("本地RV7<P70", gate_rv70),
                ("ETH-DVOL宏观门", lambda x: x.get("eth_macro_ok", 1.0) > 0.5),
            ]

        for wname, t0, t1 in [
            ("OOS 22-24", OOS_START_MS, IS_START_MS),
            ("IS  24-26", IS_START_MS, end_ms),
            ("FULL 5Y  ", OOS_START_MS, end_ms),
        ]:
            print(f"\n  --- {wname} ---")
            for gname, gfn in g_list:
                r3 = simulate(h1, c, f, pc, start_ms=t0, end_ms=t1, allowed_legs=LEGS_3, gate_fn=gfn)
                r2 = simulate(h1, c, f, pc, start_ms=t0, end_ms=t1, allowed_legs=LEGS_2, gate_fn=gfn)
                print("  " + fmt(f"3腿 COMBO_B2 | {gname}", r3))
                print("  " + fmt(f"2腿 TREND_2  | {gname}", r2))

    # -------------------------------------------------------------------------
    # PART 2: Per-Leg Standalone 5Y Comparison on ETH / BTC / SOL (DVOL / RV70)
    # -------------------------------------------------------------------------
    print("\n" + "=" * 126)
    print("PART 2 | 三币种单腿独立回测 (全 5 年, 0.50% 脉冲, 展示每条腿在不同币种上到底赚不赚钱)")
    print("=" * 126)
    for sym in ("ETHUSDT", "BTCUSDT", "SOLUSDT"):
        h1, c, f, pc = datasets[sym]
        gname, gfn = ("DVOL双排雷", gate_dvol) if sym != "SOLUSDT" else ("本地RV7<P70", gate_rv70)
        print(f"\n  [{sym}] ({gname} vs 无过滤)")
        for lname, lset in [("横盘收破下沿(空)", LEG_BD), ("脉冲回踩确认(多)", LEG_PB), ("两根强反弹(多)  ", LEG_RB)]:
            r_raw = simulate(h1, c, f, pc, start_ms=OOS_START_MS, end_ms=end_ms, allowed_legs=lset, gate_fn=gate_none)
            r_g = simulate(h1, c, f, pc, start_ms=OOS_START_MS, end_ms=end_ms, allowed_legs=lset, gate_fn=gfn)
            print("  " + fmt(f"{lname} | 无过滤", r_raw))
            print("  " + fmt(f"{lname} | {gname}", r_g))

    # -------------------------------------------------------------------------
    # PART 3: Year-by-Year (2022-2026) TREND_2 vs COMBO_B2 across 3 Coins
    # -------------------------------------------------------------------------
    print("\n" + "=" * 126)
    print("PART 3 | 分年度拆解 (2022 ~ 2026): 3腿 COMBO_B2 vs 2腿 TREND_2")
    print("=" * 126)
    ybounds = [
        ("2022", int(datetime(2022, 1, 1, tzinfo=UTC).timestamp() * 1000), int(datetime(2023, 1, 1, tzinfo=UTC).timestamp() * 1000)),
        ("2023", int(datetime(2023, 1, 1, tzinfo=UTC).timestamp() * 1000), int(datetime(2024, 1, 1, tzinfo=UTC).timestamp() * 1000)),
        ("2024", int(datetime(2024, 1, 1, tzinfo=UTC).timestamp() * 1000), int(datetime(2025, 1, 1, tzinfo=UTC).timestamp() * 1000)),
        ("2025", int(datetime(2025, 1, 1, tzinfo=UTC).timestamp() * 1000), int(datetime(2026, 1, 1, tzinfo=UTC).timestamp() * 1000)),
        ("2026", int(datetime(2026, 1, 1, tzinfo=UTC).timestamp() * 1000), end_ms),
    ]
    for sym in ("ETHUSDT", "BTCUSDT", "SOLUSDT"):
        h1, c, f, pc = datasets[sym]
        gname, gfn = ("DVOL双排雷", gate_dvol) if sym != "SOLUSDT" else ("本地RV7<P70", gate_rv70)
        for mode_label, lset in [(f"{sym} 3腿|{gname}", LEGS_3), (f"{sym} 2腿|{gname}", LEGS_2)]:
            cells = []
            for yr, y0, y1 in ybounds:
                ry = simulate(h1, c, f, pc, start_ms=y0, end_ms=y1, allowed_legs=lset, gate_fn=gfn)
                cells.append(f"{yr}:{ry['ret']:+5.1f}%({ry['n']:2d},PF{ry['pf']:4.2f})")
            print(f"  {mode_label:<24} | " + " | ".join(cells))

    # -------------------------------------------------------------------------
    # PART 4: Fee & Slippage Stress Test (1x / 2x / 3x) on TREND_2 (5Y)
    # -------------------------------------------------------------------------
    print("\n" + "=" * 126)
    print("PART 4 | 2腿 TREND_2 手续费与滑点压测 (全 5 年: 1x / 2x / 3x)")
    print("=" * 126)
    stresses = [("1x(0.05%)", 0.0005, 0.0), ("2x(0.10%+0.10%SL)", 0.0010, 0.0010), ("3x(0.15%+0.20%SL)", 0.0015, 0.0020)]
    for sym in ("ETHUSDT", "BTCUSDT", "SOLUSDT"):
        h1, c, f, pc = datasets[sym]
        gname, gfn = ("DVOL双排雷", gate_dvol) if sym != "SOLUSDT" else ("本地RV7<P70", gate_rv70)
        parts = []
        for sl, fr, ss in stresses:
            r = simulate(h1, c, f, pc, start_ms=OOS_START_MS, end_ms=end_ms, allowed_legs=LEGS_2, gate_fn=gfn, fee_rate=fr, stop_slip=ss)
            parts.append(f"{sl}: {r['ret']:+6.1f}% PF={r['pf']:4.2f} DD={r['mdd']:+5.1f}%")
        print(f"  {sym} 2腿|{gname:<10} | " + " | ".join(parts))

    # -------------------------------------------------------------------------
    # PART 5: Pulse Threshold Sensitivity (0.35% / 0.50% / 0.65%) on TREND_2 (5Y)
    # -------------------------------------------------------------------------
    print("\n" + "=" * 126)
    print("PART 5 | 脉冲阈值宽高原检查 (0.35% / 0.50% / 0.65%) — 2腿 TREND_2 全 5 年")
    print("=" * 126)
    for sym in ("ETHUSDT", "BTCUSDT", "SOLUSDT"):
        h1, c, f, pc = datasets[sym]
        gname, gfn = ("DVOL双排雷", gate_dvol) if sym != "SOLUSDT" else ("本地RV7<P70", gate_rv70)
        parts = []
        for th in (0.0035, 0.0050, 0.0065):
            r = simulate(h1, c, f, pc, start_ms=OOS_START_MS, end_ms=end_ms, allowed_legs=LEGS_2, gate_fn=gfn, pulse_threshold=th)
            parts.append(f"th={th*100:.2f}%: N={r['n']:3d} {r['ret']:+6.1f}% PF={r['pf']:4.2f} DD={r['mdd']:+5.1f}%")
        print(f"  {sym} 2腿|{gname:<10} | " + " | ".join(parts))

    # -------------------------------------------------------------------------
    # PART 6: Multi-Coin Equal-Weight TREND_2 Portfolio Synergy (ETH+BTC / ETH+BTC+SOL)
    # -------------------------------------------------------------------------
    print("\n" + "=" * 126)
    print("PART 6 | 多币种等权组合效应 (TREND_2 全 5 年 & 相关性矩阵)")
    print("=" * 126)
    r_eth = simulate(*datasets["ETHUSDT"], start_ms=OOS_START_MS, end_ms=end_ms, allowed_legs=LEGS_2, gate_fn=gate_dvol)
    r_btc = simulate(*datasets["BTCUSDT"], start_ms=OOS_START_MS, end_ms=end_ms, allowed_legs=LEGS_2, gate_fn=gate_dvol)
    r_sol = simulate(*datasets["SOLUSDT"], start_ms=OOS_START_MS, end_ms=end_ms, allowed_legs=LEGS_2, gate_fn=gate_rv70)

    common_days = sorted(set(r_eth["d_rets"]) & set(r_btc["d_rets"]) & set(r_sol["d_rets"]))
    e_vec = [r_eth["d_rets"][d] for d in common_days]
    b_vec = [r_btc["d_rets"][d] for d in common_days]
    s_vec = [r_sol["d_rets"][d] for d in common_days]
    print(
        f"  日收益相关性 (5年 {len(common_days)}天): "
        f"ETH-BTC={pearson(e_vec, b_vec):+.3f} | ETH-SOL={pearson(e_vec, s_vec):+.3f} | BTC-SOL={pearson(b_vec, s_vec):+.3f}"
    )

    for pname, vecs, n_trades in [
        ("单币 ETH TREND_2 (DVOL)", [e_vec], r_eth["n"]),
        ("双币等权 ETH+BTC TREND_2", [e_vec, b_vec], r_eth["n"] + r_btc["n"]),
        ("三币等权 ETH+BTC+SOL TREND_2", [e_vec, b_vec, s_vec], r_eth["n"] + r_btc["n"] + r_sol["n"]),
    ]:
        k = len(vecs)
        p_rets = [sum(v[i] for v in vecs) / k for i in range(len(common_days))]
        eq = 1.0
        peak = 1.0
        mdd = 0.0
        for dr in p_rets:
            eq += dr
            peak = max(peak, eq)
            mdd = min(mdd, (eq - peak) / peak)
        tot_ret = (eq - 1.0) * 100.0
        years = len(common_days) / 365.0
        sh = (statistics.mean(p_rets) / statistics.stdev(p_rets)) * math.sqrt(365.0)
        cal = ((eq - 1.0) / years) / abs(mdd) if mdd < 0 else 99.9
        # Split OOS vs IS
        oos_cut = IS_START_MS // 86_400_000
        oos_ret = sum(p_rets[i] for i, d in enumerate(common_days) if d < oos_cut) * 100.0
        is_ret = sum(p_rets[i] for i, d in enumerate(common_days) if d >= oos_cut) * 100.0
        print(
            f"  {pname:<30} | N={n_trades:3d} (年均{n_trades/years:4.0f}笔) | 5Y={tot_ret:+6.1f}% "
            f"(OOS:{oos_ret:+5.1f}% / IS:{is_ret:+5.1f}%) | MDD={mdd*100:+6.1f}% | Sh={sh:4.2f} | Cal={cal:4.2f}"
        )


if __name__ == "__main__":
    main()
