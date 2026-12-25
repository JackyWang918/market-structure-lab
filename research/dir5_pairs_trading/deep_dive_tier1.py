"""Deep-dive autopsy and refined variants for Tier 1 Pairs Trading.

Tests:
  1. Exit-reason autopsy on 5m 24h baseline (TP vs PNL_STOP vs Z_STOP vs TIME_STOP).
  2. Ultra-short & high-Z shock reversion grid (2h / 4h / 6h / 12h / 24h x Z=2.5/3.0/3.5/4.0).
  3. Entry-anchored mean TP (eliminating rolling-mean drift) & symmetric Fixed-% TP/SL on shock divergence.
  4. Short-term return-gap shock fade (e.g. 15m/1h/4h return spread > 1.5%/2.0%/3.0%).
  5. Spread Momentum / Breakout test at 1h 5d/10d (testing the flip side of the -$1,180 MR loss).
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
import time
from typing import Any

import numpy as np
import pandas as pd

from backtest_tier1_pairs import (
    DB_PATH,
    EVAL_START_MS,
    GROSS_NOTIONAL,
    PAIRS,
    YEAR_2026_MS,
    BacktestConfig,
    compute_pair_signals,
    load_5m_and_funding,
    resample_ohlcv,
    run_pair_backtest,
    summarize_trades,
)


def run_anchored_or_shock_backtest(
    df_a: pd.DataFrame,
    df_b: pd.DataFrame,
    fr_a: pd.Series,
    fr_b: pd.Series,
    *,
    tf_min: int,
    window: int,
    entry_z: float,
    tp_pct: float,          # fixed gross PnL TP on 1000 U (e.g. 0.008 = +0.8% = +8U), 0 => use anchored mean
    sl_pct: float,          # fixed gross PnL SL on 1000 U (e.g. 0.012 = -1.2% = -12U)
    max_hold_bars: int,
    mode: str = "mr",       # "mr" = mean-reversion, "mom" = breakout momentum
    hedge_mode: str = "vol_parity",
    min_exp_move: float = 0.0,
) -> list[dict[str, Any]]:
    sig = compute_pair_signals(df_a, df_b, window=window, hedge_mode=hedge_mode)
    ts = sig.index.to_numpy(dtype=np.int64)
    open_a = sig["open_a"].to_numpy()
    close_a = sig["close_a"].to_numpy()
    open_b = sig["open_b"].to_numpy()
    close_b = sig["close_b"].to_numpy()
    beta_arr = sig["beta"].to_numpy()
    std_arr = sig["spread_std"].to_numpy()
    z_arr = sig["z"].to_numpy()

    fr_a_ts = fr_a.index.to_numpy(dtype=np.int64) if len(fr_a) else np.array([], dtype=np.int64)
    fr_a_val = fr_a.to_numpy(dtype=np.float64) if len(fr_a) else np.array([], dtype=np.float64)
    fr_b_ts = fr_b.index.to_numpy(dtype=np.int64) if len(fr_b) else np.array([], dtype=np.int64)
    fr_b_val = fr_b.to_numpy(dtype=np.float64) if len(fr_b) else np.array([], dtype=np.float64)

    def _fund(t0: int, t1: int, da: int, na: float, db: int, nb: float) -> float:
        p = 0.0
        if len(fr_a_ts):
            i0 = int(np.searchsorted(fr_a_ts, t0, side="right"))
            i1 = int(np.searchsorted(fr_a_ts, t1, side="right"))
            if i1 > i0:
                p += -da * na * float(fr_a_val[i0:i1].sum())
        if len(fr_b_ts):
            j0 = int(np.searchsorted(fr_b_ts, t0, side="right"))
            j1 = int(np.searchsorted(fr_b_ts, t1, side="right"))
            if j1 > j0:
                p += -db * nb * float(fr_b_val[j0:j1].sum())
        return p

    n = len(ts)
    pos = 0
    entry_idx = -1
    entry_ts = 0
    entry_pa = 0.0
    entry_pb = 0.0
    not_a = 0.0
    not_b = 0.0
    target_pct = 0.0
    cooldown_until = -1
    trades: list[dict[str, Any]] = []

    for t in range(n - 1):
        if ts[t + 1] < EVAL_START_MS:
            continue
        zt = z_arr[t]
        bt = beta_arr[t]
        st = std_arr[t]
        if not np.isfinite(zt) or not np.isfinite(bt) or not np.isfinite(st):
            continue

        if pos != 0:
            bars_held = (t + 1) - entry_idx
            da, db = pos, -pos
            mtm_pct = (
                da * not_a * (close_a[t] / entry_pa - 1.0)
                + db * not_b * (close_b[t] / entry_pb - 1.0)
            ) / GROSS_NOTIONAL
            reason = ""
            if target_pct > 0 and mtm_pct >= target_pct:
                reason = "TP"
            elif sl_pct > 0 and mtm_pct <= -sl_pct:
                reason = "SL"
            elif bars_held >= max_hold_bars:
                reason = "TIME"

            if reason:
                ex_ts = int(ts[t + 1])
                ex_pa = float(open_a[t + 1])
                ex_pb = float(open_b[t + 1])
                pp = da * not_a * (ex_pa / entry_pa - 1.0) + db * not_b * (ex_pb / entry_pb - 1.0)
                fp = _fund(entry_ts, ex_ts, da, not_a, db, not_b)
                trades.append(
                    {
                        "entry_ts": entry_ts,
                        "exit_ts": ex_ts,
                        "bars_held": bars_held,
                        "hold_h": bars_held * tf_min / 60.0,
                        "price_pnl": pp,
                        "fund_pnl": fp,
                        "gross_pnl": pp + fp,
                        "reason": reason,
                    }
                )
                pos = 0
                if reason == "SL":
                    cooldown_until = t + 1 + max(2, int(60 // tf_min))
            continue

        if t < cooldown_until:
            continue

        exp_move = abs(zt) * st / (1.0 + bt)
        if min_exp_move > 0 and exp_move < min_exp_move:
            continue

        if zt >= entry_z:
            pos = -1 if mode == "mr" else 1
        elif zt <= -entry_z:
            pos = 1 if mode == "mr" else -1

        if pos != 0:
            entry_idx = t + 1
            entry_ts = int(ts[t + 1])
            entry_pa = float(open_a[t + 1])
            entry_pb = float(open_b[t + 1])
            not_a = GROSS_NOTIONAL / (1.0 + float(bt))
            not_b = GROSS_NOTIONAL - not_a
            # If tp_pct == 0: anchor TP to full reversion of entry Z*std/(1+beta)
            target_pct = tp_pct if tp_pct > 0 else exp_move

    return trades


def run_return_shock_fade(
    df_a: pd.DataFrame,
    df_b: pd.DataFrame,
    fr_a: pd.Series,
    fr_b: pd.Series,
    *,
    tf_min: int,
    shock_bars: int,
    gap_thresh: float,
    tp_pct: float,
    sl_pct: float,
    max_hold_bars: int,
    mode: str = "mr",
) -> list[dict[str, Any]]:
    """Pure return-gap shock fade (zero rolling-mean drift): r_A(k) - r_B(k) >= gap_thresh."""
    common = df_a.index.intersection(df_b.index)
    a = df_a.loc[common]
    b = df_b.loc[common]
    ts = common.to_numpy(dtype=np.int64)
    open_a = a["open"].to_numpy(dtype=np.float64)
    close_a = a["close"].to_numpy(dtype=np.float64)
    open_b = b["open"].to_numpy(dtype=np.float64)
    close_b = b["close"].to_numpy(dtype=np.float64)

    ra = np.log(a["close"]).diff(shock_bars).to_numpy(dtype=np.float64)
    rb = np.log(b["close"]).diff(shock_bars).to_numpy(dtype=np.float64)
    gap = ra - rb

    # Vol-parity beta on 24h returns
    vb_win = max(24, int(24 * 60 // tf_min))
    vol_a = np.log(a["close"]).diff().rolling(vb_win).std().to_numpy(dtype=np.float64)
    vol_b = np.log(b["close"]).diff().rolling(vb_win).std().to_numpy(dtype=np.float64)
    beta_arr = np.clip(vol_a / np.where(vol_b > 1e-9, vol_b, np.nan), 0.4, 2.5)

    n = len(ts)
    pos = 0
    entry_idx = -1
    entry_ts = 0
    entry_pa = 0.0
    entry_pb = 0.0
    not_a = 0.0
    not_b = 0.0
    cooldown_until = -1
    trades: list[dict[str, Any]] = []

    for t in range(n - 1):
        if ts[t + 1] < EVAL_START_MS:
            continue
        g = gap[t]
        bt = beta_arr[t]
        if not np.isfinite(g) or not np.isfinite(bt):
            continue
        if pos != 0:
            bars_held = (t + 1) - entry_idx
            da, db = pos, -pos
            mtm_pct = (
                da * not_a * (close_a[t] / entry_pa - 1.0)
                + db * not_b * (close_b[t] / entry_pb - 1.0)
            ) / GROSS_NOTIONAL
            reason = ""
            if tp_pct > 0 and mtm_pct >= tp_pct:
                reason = "TP"
            elif sl_pct > 0 and mtm_pct <= -sl_pct:
                reason = "SL"
            elif bars_held >= max_hold_bars:
                reason = "TIME"
            if reason:
                ex_ts = int(ts[t + 1])
                ex_pa = float(open_a[t + 1])
                ex_pb = float(open_b[t + 1])
                pp = da * not_a * (ex_pa / entry_pa - 1.0) + db * not_b * (ex_pb / entry_pb - 1.0)
                trades.append(
                    {
                        "entry_ts": entry_ts,
                        "exit_ts": ex_ts,
                        "bars_held": bars_held,
                        "hold_h": bars_held * tf_min / 60.0,
                        "price_pnl": pp,
                        "fund_pnl": 0.0,
                        "gross_pnl": pp,
                        "reason": reason,
                    }
                )
                pos = 0
                if reason == "SL":
                    cooldown_until = t + 1 + max(2, shock_bars)
            continue

        if t < cooldown_until:
            continue
        if g >= gap_thresh:
            pos = -1 if mode == "mr" else 1
        elif g <= -gap_thresh:
            pos = 1 if mode == "mr" else -1
        if pos != 0:
            entry_idx = t + 1
            entry_ts = int(ts[t + 1])
            entry_pa = float(open_a[t + 1])
            entry_pb = float(open_b[t + 1])
            not_a = GROSS_NOTIONAL / (1.0 + float(bt))
            not_b = GROSS_NOTIONAL - not_a
    return trades


def main() -> None:
    t0 = time.time()
    klines_5m, fundings = load_5m_and_funding(DB_PATH)
    tf_data = {5: klines_5m, 15: {s: resample_ohlcv(d, 15) for s, d in klines_5m.items()},
               60: {s: resample_ohlcv(d, 60) for s, d in klines_5m.items()}}

    # 1. Exit-reason autopsy on 5m 24h baseline
    print("=" * 105)
    print("1. EXIT-REASON AUTOPSY: 5m 24h BASELINE (Rolling OLS, Z=2.0->0.0, ZStop=4.0, PnLStop=-2.5%)")
    print("=" * 105)
    base_trades: list[dict[str, Any]] = []
    for sym_a, sym_b, _ in PAIRS:
        sig = compute_pair_signals(tf_data[5][sym_a], tf_data[5][sym_b], window=288, hedge_mode="rolling_ols")
        cfg = BacktestConfig(tf_min=5, window=288, hedge_mode="rolling_ols",
                             entry_z=2.0, exit_z=0.0, stop_z=4.0, hard_stop_pct=0.025,
                             max_hold_bars=288, cooldown_bars=12)
        base_trades.extend(run_pair_backtest(sig, fundings[sym_a], fundings[sym_b], cfg))

    by_reason: dict[str, list[dict[str, Any]]] = {}
    for tr in base_trades:
        by_reason.setdefault(tr["reason"], []).append(tr)
    for r, grp in sorted(by_reason.items()):
        pnls = np.array([x["gross_pnl"] for x in grp])
        print(f"  {r:10s}: n={len(grp):5d} ({len(grp)/len(base_trades)*100:5.1f}%) | "
              f"sum={pnls.sum():+9.1f} U | avg={pnls.mean():+6.2f} U | "
              f"med={np.median(pnls):+6.2f} U | WR={(pnls>0).mean()*100:5.1f}% | "
              f"avgH={np.mean([x['hold_h'] for x in grp]):4.1f}h")

    # 2. Ultra-short & High-Z scan on 5m (testing where gross edge peaks)
    print("\n" + "=" * 120)
    print("2. ULTRA-SHORT & HIGH-Z SCAN ON 5m (5-PAIR SUM, Rolling OLS, Z->0, No ZStop vs ZStop)")
    print("=" * 120)
    print(f"{'Config':44s} {'N':>5s} {'AvgH':>5s} {'Gross$':>8s} {'AvgBps':>7s} | {'M+M(PF)':>14s} | {'M+T(PF)':>14s} | {'25/26 @M+M':>16s}")
    short_grid = [
        ("5m 2h  | Z=2.5->0 | PnL-1.5% | MH=6h",   24, 2.5, 0.0, 0.015, 72),
        ("5m 4h  | Z=2.5->0 | PnL-1.5% | MH=8h",   48, 2.5, 0.0, 0.015, 96),
        ("5m 4h  | Z=3.0->0 | PnL-1.5% | MH=8h",   48, 3.0, 0.0, 0.015, 96),
        ("5m 6h  | Z=2.5->0 | PnL-2.0% | MH=12h",  72, 2.5, 0.0, 0.020, 144),
        ("5m 6h  | Z=3.0->0 | PnL-2.0% | MH=12h",  72, 3.0, 0.0, 0.020, 144),
        ("5m 6h  | Z=3.5->0 | PnL-2.0% | MH=12h",  72, 3.5, 0.0, 0.020, 144),
        ("5m 12h | Z=2.5->0 | PnL-2.0% | MH=24h", 144, 2.5, 0.0, 0.020, 288),
        ("5m 12h | Z=3.0->0 | PnL-2.0% | MH=24h", 144, 3.0, 0.0, 0.020, 288),
        ("5m 12h | Z=3.5->0 | PnL-2.0% | MH=24h", 144, 3.5, 0.0, 0.020, 288),
        ("5m 24h | Z=2.5->0 | PnL-2.0% | MH=24h", 288, 2.5, 0.0, 0.020, 288),
        ("5m 24h | Z=3.0->0 | PnL-2.0% | MH=24h", 288, 3.0, 0.0, 0.020, 288),
        ("5m 24h | Z=3.5->0 | PnL-2.5% | MH=24h", 288, 3.5, 0.0, 0.025, 288),
    ]
    for label, win, ez, sz, hs, mh in short_grid:
        ts_all: list[dict[str, Any]] = []
        for sym_a, sym_b, _ in PAIRS:
            sig = compute_pair_signals(tf_data[5][sym_a], tf_data[5][sym_b], window=win, hedge_mode="rolling_ols")
            cfg = BacktestConfig(tf_min=5, window=win, hedge_mode="rolling_ols",
                                 entry_z=ez, exit_z=0.0, stop_z=sz, hard_stop_pct=hs,
                                 max_hold_bars=mh, cooldown_bars=6)
            ts_all.extend(run_pair_backtest(sig, fundings[sym_a], fundings[sym_b], cfg))
        ts_all.sort(key=lambda x: x["exit_ts"])
        s0 = summarize_trades(ts_all, 0.0)
        smm = summarize_trades(ts_all, 0.0004)
        smt = summarize_trades(ts_all, 0.0007)
        print(f"{label:44s} {s0['n']:5d} {s0['avg_h']:5.1f} {s0['gross']:+8.1f} {s0['avg_bps']:+7.2f} | "
              f"{smm['net']:+7.1f}({smm['pf']:4.2f}) | {smt['net']:+7.1f}({smt['pf']:4.2f}) | "
              f"{smm['y25']:+7.1f}/{smm['y26']:+7.1f}")

    # 3. Entry-anchored TP (zero rolling-mean drift) + Fixed-% TP/SL + Spread Momentum flip
    print("\n" + "=" * 120)
    print("3. ENTRY-ANCHORED TP (NO MEAN DRIFT) & SPREAD MOMENTUM FLIP TEST (5-PAIR SUM)")
    print("=" * 120)
    print(f"{'Variant':46s} {'N':>5s} {'WR%':>5s} {'Gross$':>8s} {'AvgBps':>7s} | {'M+M(PF)':>14s} | {'M+T(PF)':>14s} | {'25/26 @M+T':>16s}")
    anchored_grid = [
        ("MR | 5m 12h Z=3.0 | AnchorTP | SL=1.5% MH=12h",  5, 144, 3.0, 0.0,   0.015, 144, "mr",  "rolling_ols", 0.004),
        ("MR | 5m 24h Z=3.0 | AnchorTP | SL=2.0% MH=24h",  5, 288, 3.0, 0.0,   0.020, 288, "mr",  "rolling_ols", 0.005),
        ("MR | 5m 24h Z=3.0 | FixTP=0.6% SL=1.2% MH=12h",  5, 288, 3.0, 0.006, 0.012, 144, "mr",  "rolling_ols", 0.0),
        ("MR | 5m 24h Z=3.0 | FixTP=0.8% SL=1.6% MH=24h",  5, 288, 3.0, 0.008, 0.016, 288, "mr",  "rolling_ols", 0.0),
        ("MR | 15m 48h Z=3.0| FixTP=1.0% SL=2.0% MH=48h", 15, 192, 3.0, 0.010, 0.020, 192, "mr",  "rolling_ols", 0.0),
        ("MOM| 1h 5d  Z=2.0 | FixTP=2.0% SL=1.5% MH=96h", 60, 120, 2.0, 0.020, 0.015,  96, "mom", "vol_parity",  0.0),
        ("MOM| 1h 10d Z=2.0 | FixTP=3.0% SL=1.5% MH=120h",60, 240, 2.0, 0.030, 0.015, 120, "mom", "vol_parity",  0.0),
        ("MOM| 1h 10d Z=2.0 | FixTP=4.0% SL=2.0% MH=168h",60, 240, 2.0, 0.040, 0.020, 168, "mom", "fixed_ratio", 0.0),
        ("MOM| 15m 5d Z=2.5 | FixTP=2.5% SL=1.5% MH=96h", 15, 480, 2.5, 0.025, 0.015, 384, "mom", "vol_parity",  0.0),
    ]
    for label, tf, win, ez, tp, sl, mh, mode, hm, mm in anchored_grid:
        ts_all = []
        for sym_a, sym_b, _ in PAIRS:
            ts_all.extend(
                run_anchored_or_shock_backtest(
                    tf_data[tf][sym_a], tf_data[tf][sym_b], fundings[sym_a], fundings[sym_b],
                    tf_min=tf, window=win, entry_z=ez, tp_pct=tp, sl_pct=sl,
                    max_hold_bars=mh, mode=mode, hedge_mode=hm, min_exp_move=mm,
                )
            )
        ts_all.sort(key=lambda x: x["exit_ts"])
        s0 = summarize_trades(ts_all, 0.0)
        smm = summarize_trades(ts_all, 0.0004)
        smt = summarize_trades(ts_all, 0.0007)
        print(f"{label:46s} {s0['n']:5d} {smt['wr']:5.1f} {s0['gross']:+8.1f} {s0['avg_bps']:+7.2f} | "
              f"{smm['net']:+7.1f}({smm['pf']:4.2f}) | {smt['net']:+7.1f}({smt['pf']:4.2f}) | "
              f"{smt['y25']:+7.1f}/{smt['y26']:+7.1f}")

    # 4. Pure Return-Gap Shock Fade (Zero rolling mean drift)
    print("\n" + "=" * 120)
    print("4. PURE RETURN-GAP SHOCK FADE vs MOMENTUM (r_A - r_B >= thresh, Vol-Parity, 5-PAIR SUM)")
    print("=" * 120)
    print(f"{'Variant':46s} {'N':>5s} {'WR%':>5s} {'Gross$':>8s} {'AvgBps':>7s} | {'M+M(PF)':>14s} | {'M+T(PF)':>14s} | {'25/26 @M+T':>16s}")
    shock_grid = [
        ("Fade 15m gap>=1.5% | TP=0.5% SL=1.0% MH=4h",   5,  3, 0.015, 0.005, 0.010, 48, "mr"),
        ("Fade 15m gap>=2.0% | TP=0.6% SL=1.2% MH=4h",   5,  3, 0.020, 0.006, 0.012, 48, "mr"),
        ("Fade 15m gap>=3.0% | TP=0.8% SL=1.5% MH=6h",   5,  3, 0.030, 0.008, 0.015, 72, "mr"),
        ("Fade 1h  gap>=2.5% | TP=0.8% SL=1.5% MH=12h",  5, 12, 0.025, 0.008, 0.015, 144, "mr"),
        ("Fade 1h  gap>=4.0% | TP=1.0% SL=2.0% MH=12h",  5, 12, 0.040, 0.010, 0.020, 144, "mr"),
        ("Fade 4h  gap>=4.0% | TP=1.2% SL=2.0% MH=24h", 15, 16, 0.040, 0.012, 0.020, 96, "mr"),
        ("Mom  4h  gap>=4.0% | TP=2.5% SL=1.5% MH=48h", 15, 16, 0.040, 0.025, 0.015, 192, "mom"),
        ("Mom  24h gap>=6.0% | TP=3.5% SL=2.0% MH=96h", 60, 24, 0.060, 0.035, 0.020, 96, "mom"),
    ]
    for label, tf, sb, gt, tp, sl, mh, mode in shock_grid:
        ts_all = []
        for sym_a, sym_b, _ in PAIRS:
            ts_all.extend(
                run_return_shock_fade(
                    tf_data[tf][sym_a], tf_data[tf][sym_b], fundings[sym_a], fundings[sym_b],
                    tf_min=tf, shock_bars=sb, gap_thresh=gt, tp_pct=tp, sl_pct=sl,
                    max_hold_bars=mh, mode=mode,
                )
            )
        ts_all.sort(key=lambda x: x["exit_ts"])
        s0 = summarize_trades(ts_all, 0.0)
        smm = summarize_trades(ts_all, 0.0004)
        smt = summarize_trades(ts_all, 0.0007)
        print(f"{label:46s} {s0['n']:5d} {smt['wr']:5.1f} {s0['gross']:+8.1f} {s0['avg_bps']:+7.2f} | "
              f"{smm['net']:+7.1f}({smm['pf']:4.2f}) | {smt['net']:+7.1f}({smt['pf']:4.2f}) | "
              f"{smt['y25']:+7.1f}/{smt['y26']:+7.1f}")

    print(f"\nElapsed: {time.time()-t0:.1f}s")


if __name__ == "__main__":
    main()
