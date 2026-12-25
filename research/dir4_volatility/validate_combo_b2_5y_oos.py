"""5-Year (2022-01 ~ 2026-12) Pure Out-of-Sample & Falsification Audit for ETH Pulse Mainline (COMBO_B2 + F2 + DVOL).

Strictly zero-lookahead, true next-bar-open fills, true hourly Mark-to-Market (MTM) drawdown,
and full falsification checks:
  1. Pure Historical OOS (2022-01-01 ~ 2024-11-30) vs Original 2Y IS (2024-12-01 ~ 2026-12-25) vs Full 5Y
  2. Year-by-year breakdown (2022 / 2023 / 2024 / 2025 / 2026)
  3. Hard Gate vs Single Gate vs Double-Red-Only vs Soft Sizing vs Pure Local RV7
  4. Top-5% Winning Trade Removal (Ex-Top5% residual expectancy & PF)
  5. 1x / 2x / 3x Fee + Stop-Slippage Stress Test
  6. Per-Leg Breakdown (OOS vs IS)
  7. 5x3 DVOL Parameter Plateau tested specifically on Pure Historical OOS (2022-2024)
"""

from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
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
from eth_pulse_live.strategy import ActivePosition, evaluate_hour
from zec_replay.backtest import exit_reason
from zec_replay.data import Candle, replay_window
from zec_replay.deepseek import Position

DB_PATH = PROJECT_ROOT / "data" / "ETHUSDT_5y_dvol_audit.sqlite3"

OOS_START_MS = int(datetime(2022, 1, 1, 0, 0, tzinfo=UTC).timestamp() * 1000)
IS_START_MS = int(datetime(2024, 12, 1, 0, 0, tzinfo=UTC).timestamp() * 1000)
DISASTER_STOP_PCT = 0.03
RV7_HOURS = 168
LOOKBACK_DAYS = 60
ANN_FACTOR = math.sqrt(8760.0) * 100.0


@dataclass(frozen=True)
class TradeRecord:
    open_ms: int
    close_ms: int
    side: str
    reason: str
    entry_price: float
    exit_price: float
    qty_eth: float
    notional_u: float
    mult: float
    gross_u: float
    fee_u: float
    net_u: float
    exit_type: str


def load_5y_data():
    if not DB_PATH.is_file():
        raise FileNotFoundError(f"Missing {DB_PATH}; run fetch_5y_eth_data.py first.")
    with closing(sqlite3.connect(DB_PATH, timeout=30)) as db:
        h1_rows = db.execute(
            "SELECT open_time_ms, close_time_ms, open, high, low, close, volume_eth "
            "FROM klines_1h ORDER BY open_time_ms"
        ).fetchall()
        pulse_rows = db.execute(
            "SELECT open_time_ms, bar_count, max_up_body, max_down_body, max_range, pulse_count "
            "FROM pulse_1h"
        ).fetchall()
        dvol_rows = db.execute(
            "SELECT open_time_ms, close FROM dvol_1h ORDER BY open_time_ms"
        ).fetchall()

    pulse_synth: dict[int, list[dict]] = {}
    for open_ms, bar_count, max_up, max_down, max_rng, _ in pulse_rows:
        if bar_count <= 0:
            pulse_synth[open_ms] = []
        else:
            pulse_synth[open_ms] = [
                {"open": 1.0, "close": 1.0 + max_up, "high": 1.0 + max_rng, "low": 1.0},
                {"open": 1.0, "close": 1.0 - max_down, "high": 1.0, "low": 1.0},
            ]

    dvol_map = {ts: val for ts, val in dvol_rows}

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

    # Prefix sums for O(1) rolling RV7 (strictly causal: uses closes up to i)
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

    # Forward-fill DVOL strictly causally from past hours if occasional missing hour exists
    dvol_arr: list[float | None] = [None] * n
    last_dvol: float | None = None
    missing_dvol = 0
    for i, r in enumerate(h1_rows):
        v = dvol_map.get(r[0])
        if v is not None:
            last_dvol = v
            dvol_arr[i] = v
        else:
            dvol_arr[i] = last_dvol
            if r[0] >= OOS_START_MS:
                missing_dvol += 1

    # Causal 60d percentiles (sampled every 6 hours, matching live dvol_gate.py)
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

    # Precompute market-only base_decisions (raw_signal, filtered_signal, open_quantity) ONCE
    # since evaluate_hour's signal detection has zero dependence on active_position.
    base_decisions = [None] * n
    for i in range(60, n):
        open_ms = h1_rows[i][0]
        if open_ms < OOS_START_MS:
            continue
        cur_m1 = pulse_synth.get(open_ms, [])
        prev_m1 = pulse_synth.get(h1_rows[i - 1][0], [])
        win_start = max(0, i - 350)
        base_decisions[i] = evaluate_hour(candles[win_start : i + 1], cur_m1, None, prev_m1)

    print(
        f"Loaded {n:,} 1h bars & precomputed signals | OOS>=2022 missing DVOL hrs (ffilled): {missing_dvol} | "
        f"range {candles[0].open_time:%Y-%m-%d} ~ {candles[-1].open_time:%Y-%m-%d}",
        flush=True,
    )
    return h1_rows, base_decisions, candles, feat_arr


def simulate(
    h1_rows,
    base_decisions,
    candles,
    feat_arr,
    *,
    start_ms: int,
    end_ms: int,
    size_mult_fn,
    sizing_mode: str = "notional",  # "notional" (1000U / 500U) | "fixed_eth" (0.3 / 0.1 ETH)
    fee_rate: float = 0.0005,
    stop_slip: float = 0.0,
    init_cap: float = 1000.0,
    use_next_open: bool = True,
):
    """Path-dependent simulation with true hourly MTM drawdown and optional next-open fills."""
    active: ActivePosition | None = None
    active_qty_eth = 0.0
    active_notional = 0.0
    active_mult = 1.0
    active_open_ms = 0

    trades: list[TradeRecord] = []
    cash = init_cap
    peak_mtm = init_cap
    mdd_mtm_u = 0.0
    mdd_mtm_pct = 0.0
    peak_day_idx = 0
    max_underwater_hours = 0
    cur_underwater_hours = 0

    daily_mtm_eq: dict[int, float] = {}
    first_eval_i: int | None = None
    last_eval_i: int | None = None

    n = len(h1_rows)
    for i in range(60, n):
        open_ms = h1_rows[i][0]
        if open_ms < start_ms:
            continue
        if open_ms >= end_ms:
            break
        if first_eval_i is None:
            first_eval_i = i
        last_eval_i = i

        hi = h1_rows[i][3]
        lo = h1_rows[i][4]
        close_px = h1_rows[i][5]
        fill_px = h1_rows[i + 1][2] if (use_next_open and i + 1 < n) else close_px

        # 1. Intra-hour worst MTM & -3% disaster hard stop check
        if active is not None:
            ep = active.entry_price
            stop_px = active.disaster_stop_price
            hit_stop = False
            if stop_px is not None:
                if active.side == "LONG" and lo <= stop_px:
                    hit_stop = True
                elif active.side == "SHORT" and hi >= stop_px:
                    hit_stop = True

            # Intra-hour worst MTM mark (capped at stop_px if stop active)
            if active.side == "LONG":
                worst_mark = max(lo, stop_px * (1.0 - stop_slip)) if stop_px is not None else lo
                worst_unreal = (worst_mark - ep) * active_qty_eth - ep * active_qty_eth * fee_rate
            else:
                worst_mark = min(hi, stop_px * (1.0 + stop_slip)) if stop_px is not None else hi
                worst_unreal = (ep - worst_mark) * active_qty_eth - ep * active_qty_eth * fee_rate

            eq_worst = cash + worst_unreal
            if eq_worst > peak_mtm:
                peak_mtm = eq_worst
            dd_u = eq_worst - peak_mtm
            dd_pct = dd_u / peak_mtm if peak_mtm > 0 else 0.0
            if dd_u < mdd_mtm_u:
                mdd_mtm_u = dd_u
            if dd_pct < mdd_mtm_pct:
                mdd_mtm_pct = dd_pct

            if hit_stop and stop_px is not None:
                xp = stop_px * (1.0 - stop_slip) if active.side == "LONG" else stop_px * (1.0 + stop_slip)
                gross = (xp - ep) * active_qty_eth if active.side == "LONG" else (ep - xp) * active_qty_eth
                fee = (ep + xp) * active_qty_eth * fee_rate
                net = gross - fee
                cash += net
                trades.append(
                    TradeRecord(
                        open_ms=active_open_ms,
                        close_ms=open_ms,
                        side=active.side,
                        reason=active.reason,
                        entry_price=ep,
                        exit_price=xp,
                        qty_eth=active_qty_eth,
                        notional_u=active_notional,
                        mult=active_mult,
                        gross_u=gross,
                        fee_u=fee,
                        net_u=net,
                        exit_type="DISASTER_STOP",
                    )
                )
                active = None
                active_qty_eth = 0.0
                active_notional = 0.0
                active_mult = 1.0

        # 2. Hour-close signal evaluation (exact production strategy.evaluate_hour using precomputed signals)
        base_dec = base_decisions[i]
        raw_sig = base_dec.raw_signal
        filt_sig = base_dec.filtered_signal

        action = "HOLD_FLAT"
        exit_note = None
        open_qty_dec = base_dec.open_quantity

        if active is not None:
            window = replay_window(candles, i)
            exit_note = exit_reason(active.to_holding(), window, raw_sig)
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

        # 3. Hour-close Exit / Reverse
        if action in ("CLOSE", "REVERSE_LONG", "REVERSE_SHORT") and active is not None:
            ep = active.entry_price
            xp = fill_px
            gross = (xp - ep) * active_qty_eth if active.side == "LONG" else (ep - xp) * active_qty_eth
            fee = (ep + xp) * active_qty_eth * fee_rate
            net = gross - fee
            cash += net
            trades.append(
                TradeRecord(
                    open_ms=active_open_ms,
                    close_ms=open_ms,
                    side=active.side,
                    reason=active.reason,
                    entry_price=ep,
                    exit_price=xp,
                    qty_eth=active_qty_eth,
                    notional_u=active_notional,
                    mult=active_mult,
                    gross_u=gross,
                    fee_u=fee,
                    net_u=net,
                    exit_type=exit_note or "CLOSE",
                )
            )
            active = None
            active_qty_eth = 0.0
            active_notional = 0.0
            active_mult = 1.0

        # 4. Hour-close Entry / Reverse Entry (apply volatility gate / soft sizing)
        if action in ("OPEN_LONG", "OPEN_SHORT", "REVERSE_LONG", "REVERSE_SHORT") and filt_sig is not None:
            feat = feat_arr[i]
            mult = float(size_mult_fn(feat))
            if mult > 0.0:
                side = "LONG" if action.endswith("LONG") else "SHORT"
                raw_qty = open_qty_dec if open_qty_dec is not None else Decimal(str(filt_sig.quantity))
                is_normal = float(raw_qty) >= float(NORMAL_QUANTITY) - 1e-9
                if sizing_mode == "notional":
                    base_notional = init_cap if is_normal else init_cap * 0.5
                    notional_u = base_notional * mult
                    qty_eth = notional_u / fill_px
                else:
                    # Match prior repo 0.3 / 0.1 ETH baseline
                    base_eth = 0.3 if is_normal else 0.1
                    qty_eth = base_eth * mult
                    notional_u = qty_eth * fill_px

                stop_px = fill_px * (1.0 - DISASTER_STOP_PCT) if side == "LONG" else fill_px * (1.0 + DISASTER_STOP_PCT)
                active = ActivePosition(
                    side=side,
                    quantity=raw_qty,
                    entry_price=fill_px,
                    opened_at=candles[i + 1].open_time if (use_next_open and i + 1 < n) else candles[i].open_time,
                    reason=filt_sig.reason,
                    invalidation=filt_sig.invalidation,
                    disaster_stop_price=stop_px,
                )
                active_qty_eth = qty_eth
                active_notional = notional_u
                active_mult = mult
                active_open_ms = open_ms

        # 5. Hour-end MTM equity tracking
        if active is not None:
            ep = active.entry_price
            unreal = (close_px - ep) * active_qty_eth if active.side == "LONG" else (ep - close_px) * active_qty_eth
            unreal -= ep * active_qty_eth * fee_rate
        else:
            unreal = 0.0
        eq_end = cash + unreal
        if eq_end >= peak_mtm:
            peak_mtm = eq_end
            cur_underwater_hours = 0
        else:
            cur_underwater_hours += 1
            if cur_underwater_hours > max_underwater_hours:
                max_underwater_hours = cur_underwater_hours
            dd_u = eq_end - peak_mtm
            dd_pct = dd_u / peak_mtm if peak_mtm > 0 else 0.0
            if dd_u < mdd_mtm_u:
                mdd_mtm_u = dd_u
            if dd_pct < mdd_mtm_pct:
                mdd_mtm_pct = dd_pct
        daily_mtm_eq[open_ms // 86_400_000] = eq_end

    # Close any open position at end of period for fair window accounting
    if active is not None and last_eval_i is not None:
        ep = active.entry_price
        xp = h1_rows[last_eval_i][5]
        gross = (xp - ep) * active_qty_eth if active.side == "LONG" else (ep - xp) * active_qty_eth
        fee = (ep + xp) * active_qty_eth * fee_rate
        net = gross - fee
        cash += net
        trades.append(
            TradeRecord(
                open_ms=active_open_ms,
                close_ms=h1_rows[last_eval_i][0],
                side=active.side,
                reason=active.reason,
                entry_price=ep,
                exit_price=xp,
                qty_eth=active_qty_eth,
                notional_u=active_notional,
                mult=active_mult,
                gross_u=gross,
                fee_u=fee,
                net_u=net,
                exit_type="EOP_CLOSE",
            )
        )

    return summarize(trades, daily_mtm_eq, mdd_mtm_u, mdd_mtm_pct, max_underwater_hours, start_ms, end_ms, init_cap)


def summarize(
    trades: list[TradeRecord],
    daily_mtm_eq: dict[int, float],
    mdd_mtm_u: float,
    mdd_mtm_pct: float,
    max_underwater_hours: int,
    start_ms: int,
    end_ms: int,
    init_cap: float,
) -> dict:
    ps = [t.net_u for t in trades]
    n = len(ps)
    tot = sum(ps)
    wins = sum(1 for p in ps if p > 0)
    wr = wins / n * 100.0 if n else 0.0
    g = sum(p for p in ps if p > 0)
    l = -sum(p for p in ps if p < 0)
    pf = g / l if l > 0 else (99.9 if g > 0 else 0.0)
    avg_pnl = tot / n if n else 0.0

    # Ex-Top-5% winning trades residual metrics
    k_drop = max(1, math.ceil(n * 0.05)) if n >= 5 else 0
    sorted_desc = sorted(ps, reverse=True)
    rem = sorted_desc[k_drop:]
    rem_tot = sum(rem)
    rem_g = sum(p for p in rem if p > 0)
    rem_l = -sum(p for p in rem if p < 0)
    rem_pf = rem_g / rem_l if rem_l > 0 else (99.9 if rem_g > 0 else 0.0)
    rem_avg = rem_tot / len(rem) if rem else 0.0

    # Daily MTM Sharpe & Calmar
    days = sorted(daily_mtm_eq.keys())
    d_rets = []
    prev_eq = init_cap
    for d in days:
        cur_eq = daily_mtm_eq[d]
        d_rets.append((cur_eq - prev_eq) / init_cap)
        prev_eq = cur_eq
    years = max(len(days), 1) / 365.0
    ann_ret = (tot / init_cap) / years
    calmar = ann_ret / abs(mdd_mtm_pct) if mdd_mtm_pct < 0 else 99.9
    sd = statistics.stdev(d_rets) if len(d_rets) > 1 else 0.0
    sharpe = (statistics.mean(d_rets) / sd) * math.sqrt(365.0) if sd > 0 else 0.0

    # Max drought between trade opens (days)
    max_gap_days = 0.0
    if trades:
        pts = [start_ms] + [t.open_ms for t in trades] + [min(end_ms, days[-1] * 86_400_000 if days else end_ms)]
        max_gap_days = max((b - a) / 86_400_000 for a, b in zip(pts, pts[1:]))

    # Max consecutive losses
    max_consec_loss = 0
    cur_cl = 0
    for p in ps:
        if p <= 0:
            cur_cl += 1
            if cur_cl > max_consec_loss:
                max_consec_loss = cur_cl
        else:
            cur_cl = 0

    return {
        "n": n,
        "wr": wr,
        "tot": tot,
        "ret_pct": tot / init_cap * 100.0,
        "avg_u": avg_pnl,
        "pf": pf,
        "mdd_u": mdd_mtm_u,
        "mdd_pct": mdd_mtm_pct * 100.0,
        "sharpe": sharpe,
        "calmar": calmar,
        "uw_days": max_underwater_hours / 24.0,
        "max_gap_days": max_gap_days,
        "max_cl": max_consec_loss,
        "k_drop": k_drop,
        "ex5_tot": rem_tot,
        "ex5_pf": rem_pf,
        "ex5_avg": rem_avg,
        "trades": trades,
    }


def make_schemes():
    def is_hi(f, p=0.75):
        return f["p60"] is not None and f["p60"] >= p

    def is_inv(f, sp=0.0):
        return f["dvol"] is not None and f["rv7"] is not None and (f["dvol"] - f["rv7"]) < sp

    return [
        ("0. 无过滤基准 (COMBO_B2+F2)", lambda f: 1.0),
        ("1. 现行双排雷 (DVOL<P75 & >=RV7)", lambda f: 0.0 if (is_hi(f) or is_inv(f)) else 1.0),
        ("2. 仅避倒挂 (DVOL >= RV7)", lambda f: 0.0 if is_inv(f) else 1.0),
        ("3. 仅避高波 (DVOL < P75)", lambda f: 0.0 if is_hi(f) else 1.0),
        ("4. 仅拦双红灯 (高波且倒挂才拦)", lambda f: 0.0 if (is_hi(f) and is_inv(f)) else 1.0),
        ("5. 软降仓A (绿1x/单红0.5x/双红0x)", lambda f: 0.0 if (is_hi(f) and is_inv(f)) else (0.5 if (is_hi(f) or is_inv(f)) else 1.0)),
        ("6. 软降仓B (绿1x/红灯0.5x不硬拦)", lambda f: 0.5 if (is_hi(f) or is_inv(f)) else 1.0),
        ("7. 纯本地兜底 (RV7 < 60d P70)", lambda f: 0.0 if (f["rv7_p60"] is not None and f["rv7_p60"] >= 0.70) else 1.0),
        ("8. 纯本地软降仓 (RV7>=P70 0.5x)", lambda f: 0.5 if (f["rv7_p60"] is not None and f["rv7_p60"] >= 0.70) else 1.0),
    ]


def fmt_row(label: str, r: dict) -> str:
    return (
        f"{label:<34} | N={r['n']:3d} WR={r['wr']:4.1f}% Net={r['tot']:+7.1f}U ({r['ret_pct']:+6.1f}%) "
        f"PF={r['pf']:4.2f} MTM_MDD={r['mdd_pct']:+6.1f}% Sh={r['sharpe']:4.2f} Cal={r['calmar']:4.2f} "
        f"| ExTop5%({r['k_drop']:2d}): {r['ex5_tot']:+6.1f}U PF={r['ex5_pf']:4.2f} "
        f"| Gap={r['max_gap_days']:4.0f}d UW={r['uw_days']:4.0f}d CL={r['max_cl']:2d}"
    )


def main() -> None:
    h1_rows, pulse_synth, candles, feat_arr = load_5y_data()
    end_all_ms = h1_rows[-1][0] + 3_600_000
    schemes = make_schemes()

    # ------------------------------------------------------------------
    # PART 0: Cross-check against original 2Y Fixed-ETH (0.3/0.1 ETH) + True MTM MDD
    # ------------------------------------------------------------------
    print("\n" + "=" * 120)
    print("PART 0: 复核原 2 年区间 (2024-12-01 ~ 2026-12-15) 固定币数 0.3/0.1 ETH 口径 (展示真实盘中 MTM 回撤 vs Next-Open)")
    print("=" * 120)
    is_orig_end = int(datetime(2026, 12, 15, 0, 0, tzinfo=UTC).timestamp() * 1000)
    for name, fn in schemes[:2] + [schemes[4], schemes[5], schemes[7]]:
        r_close = simulate(h1_rows, pulse_synth, candles, feat_arr, start_ms=IS_START_MS, end_ms=is_orig_end, size_mult_fn=fn, sizing_mode="fixed_eth", use_next_open=False)
        r_open = simulate(h1_rows, pulse_synth, candles, feat_arr, start_ms=IS_START_MS, end_ms=is_orig_end, size_mult_fn=fn, sizing_mode="fixed_eth", use_next_open=True)
        print(f"[CloseFill] {fmt_row(name, r_close)}")
        print(f"[NextOpen ] {fmt_row(name, r_open)}")

    # ------------------------------------------------------------------
    # PART 1: Fair Equal-Notional (1000U / 500U = 1x/0.5x) across OOS / IS / Full 5Y
    # ------------------------------------------------------------------
    windows = [
        ("PURE OOS (2022-01 ~ 2024-11, 2.92y, 从未调参盲测)", OOS_START_MS, IS_START_MS),
        ("ORIGINAL IS (2024-12 ~ 2026-12, 2.06y, 原设计区间)", IS_START_MS, end_all_ms),
        ("FULL 5-YEAR (2022-01 ~ 2026-12, 4.98y)", OOS_START_MS, end_all_ms),
    ]
    results_by_win: dict[str, dict[str, dict]] = {}
    for title, t0, t1 in windows:
        print("\n" + "=" * 120)
        print(f"PART 1 | {title} | 等名义 1000U/500U, 0.05%/边, Next-Open, 真实 MTM 回撤")
        print("=" * 120)
        results_by_win[title] = {}
        for name, fn in schemes:
            res = simulate(h1_rows, pulse_synth, candles, feat_arr, start_ms=t0, end_ms=t1, size_mult_fn=fn, sizing_mode="notional", fee_rate=0.0005, stop_slip=0.0, use_next_open=True)
            results_by_win[title][name] = res
            print(fmt_row(name, res))

    # ------------------------------------------------------------------
    # PART 2: Year-by-Year Breakdown (2022, 2023, 2024, 2025, 2026)
    # ------------------------------------------------------------------
    print("\n" + "=" * 120)
    print("PART 2: 分年度拆解 (2022 ~ 2026) | 等名义 1000U/500U | 格式: 净收益%(笔数, PF, MTM回撤%)")
    print("=" * 120)
    year_bounds = [
        ("2022", int(datetime(2022, 1, 1, tzinfo=UTC).timestamp() * 1000), int(datetime(2023, 1, 1, tzinfo=UTC).timestamp() * 1000)),
        ("2023", int(datetime(2023, 1, 1, tzinfo=UTC).timestamp() * 1000), int(datetime(2024, 1, 1, tzinfo=UTC).timestamp() * 1000)),
        ("2024", int(datetime(2024, 1, 1, tzinfo=UTC).timestamp() * 1000), int(datetime(2025, 1, 1, tzinfo=UTC).timestamp() * 1000)),
        ("2025", int(datetime(2025, 1, 1, tzinfo=UTC).timestamp() * 1000), int(datetime(2026, 1, 1, tzinfo=UTC).timestamp() * 1000)),
        ("2026", int(datetime(2026, 1, 1, tzinfo=UTC).timestamp() * 1000), end_all_ms),
    ]
    for name, fn in schemes:
        parts = []
        for yr, y0, y1 in year_bounds:
            ry = simulate(h1_rows, pulse_synth, candles, feat_arr, start_ms=y0, end_ms=y1, size_mult_fn=fn, sizing_mode="notional", fee_rate=0.0005, use_next_open=True)
            parts.append(f"{yr}:{ry['ret_pct']:+5.1f}%({ry['n']:3d},PF{ry['pf']:4.2f},DD{ry['mdd_pct']:+5.1f}%)")
        print(f"{name:<34} | " + " | ".join(parts))

    # ------------------------------------------------------------------
    # PART 3: Fee & Slippage Stress Test (1x / 2x / 3x + Extra Stop Slip)
    # ------------------------------------------------------------------
    print("\n" + "=" * 120)
    print("PART 3: 手续费与滑点压力测试 (1x=0.05%/边 | 2x=0.10%+止损滑0.10% | 3x=0.15%+止损滑0.20%)")
    print("=" * 120)
    stress_levels = [
        ("1x(0.05%/边)", 0.0005, 0.0000),
        ("2x(0.10%+0.10%SL)", 0.0010, 0.0010),
        ("3x(0.15%+0.20%SL)", 0.0015, 0.0020),
    ]
    key_indices = [0, 1, 2, 4, 5, 6, 7]
    for idx in key_indices:
        name, fn = schemes[idx]
        line_oos = []
        line_5y = []
        for slabel, fr, ss in stress_levels:
            ro = simulate(h1_rows, pulse_synth, candles, feat_arr, start_ms=OOS_START_MS, end_ms=IS_START_MS, size_mult_fn=fn, sizing_mode="notional", fee_rate=fr, stop_slip=ss, use_next_open=True)
            r5 = simulate(h1_rows, pulse_synth, candles, feat_arr, start_ms=OOS_START_MS, end_ms=end_all_ms, size_mult_fn=fn, sizing_mode="notional", fee_rate=fr, stop_slip=ss, use_next_open=True)
            line_oos.append(f"{slabel}: {ro['ret_pct']:+5.1f}% PF={ro['pf']:4.2f}")
            line_5y.append(f"{slabel}: {r5['ret_pct']:+6.1f}% PF={r5['pf']:4.2f}")
        print(f"{name:<34} | OOS -> " + " | ".join(line_oos))
        print(f"{'':<34} | 5Y  -> " + " | ".join(line_5y))

    # ------------------------------------------------------------------
    # PART 4: Per-Leg Breakdown in Pure OOS vs Original IS
    # ------------------------------------------------------------------
    print("\n" + "=" * 120)
    print("PART 4: 三条入场腿拆解 (Pure OOS 2022-2024 vs Original IS 2024-2026) — 基准 vs 现行双排雷 vs 软降仓A")
    print("=" * 120)
    for idx in (0, 1, 5):
        name, fn = schemes[idx]
        print(f"\n--- {name} ---")
        for wlabel, t0, t1 in [("OOS 2022-2024", OOS_START_MS, IS_START_MS), ("IS  2024-2026", IS_START_MS, end_all_ms)]:
            res = simulate(h1_rows, pulse_synth, candles, feat_arr, start_ms=t0, end_ms=t1, size_mult_fn=fn, sizing_mode="notional", fee_rate=0.0005, use_next_open=True)
            by_leg: dict[str, list[TradeRecord]] = defaultdict(list)
            for t in res["trades"]:
                by_leg[t.reason].append(t)
            for leg in ("横盘收破下沿", "两根强反弹", "脉冲回踩确认"):
                ts = by_leg.get(leg, [])
                ps = [t.net_u for t in ts]
                g = sum(p for p in ps if p > 0)
                l = -sum(p for p in ps if p < 0)
                pf = g / l if l > 0 else (99.9 if g > 0 else 0.0)
                wr = sum(1 for p in ps if p > 0) / len(ps) * 100.0 if ps else 0.0
                print(f"  [{wlabel}] {leg:<10} | N={len(ps):3d} WR={wr:4.1f}% Net={sum(ps):+7.1f}U PF={pf:4.2f} Avg={sum(ps)/len(ps) if ps else 0:+6.2f}U")

    # ------------------------------------------------------------------
    # PART 5: 5x3 DVOL Parameter Plateau specifically in Pure Historical OOS (2022-2024)
    # ------------------------------------------------------------------
    print("\n" + "=" * 120)
    print("PART 5: 纯样本外 (2022-01 ~ 2024-11) DVOL 双排雷 5x3 参数高原检查 (vs 基准)")
    print("=" * 120)
    base_oos = simulate(h1_rows, pulse_synth, candles, feat_arr, start_ms=OOS_START_MS, end_ms=IS_START_MS, size_mult_fn=lambda f: 1.0, sizing_mode="notional", fee_rate=0.0005, use_next_open=True)
    print(f"OOS 基准: N={base_oos['n']} Net={base_oos['ret_pct']:+.1f}% PF={base_oos['pf']:.2f} MTM_MDD={base_oos['mdd_pct']:+.1f}% Cal={base_oos['calmar']:.2f}")
    p_grid = [0.65, 0.70, 0.75, 0.80, 0.85]
    sp_grid = [-5.0, 0.0, 3.0]
    for sp in sp_grid:
        row_cells = []
        for p in p_grid:
            fn = lambda f, p=p, sp=sp: 0.0 if ((f["p60"] is not None and f["p60"] >= p) or (f["dvol"] is not None and f["rv7"] is not None and f["dvol"] - f["rv7"] < sp)) else 1.0
            r = simulate(h1_rows, pulse_synth, candles, feat_arr, start_ms=OOS_START_MS, end_ms=IS_START_MS, size_mult_fn=fn, sizing_mode="notional", fee_rate=0.0005, use_next_open=True)
            row_cells.append(f"P<{int(p*100)}: N={r['n']:3d} {r['ret_pct']:+5.1f}% PF{r['pf']:4.2f} DD{r['mdd_pct']:+5.1f}%")
        print(f"sp>={sp:+4.0f} | " + " | ".join(row_cells))


if __name__ == "__main__":
    main()
