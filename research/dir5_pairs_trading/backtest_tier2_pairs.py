"""Zero-Tuning Cross-Asset OOS Validation for Tier 2 Pairs (2025-01 ~ 2026-12).

Applies the EXACT frozen parameters discovered on Tier 1 (zero re-tuning):
  - Frozen Config A: 5m 12h Rolling OLS, Z=3.5 -> 0.0, No ZStop, Hard SL=-2.0%, MaxHold=24h, MinMv=0.6%
  - Frozen Config B: 5m 12h Rolling OLS, Z=4.0 -> 0.0, No ZStop, Hard SL=-2.0%, MaxHold=24h, MinMv=0.6%
  - Frozen Config C: 5m 12h Rolling OLS, Z=4.0 -> 0.0, No ZStop, Hard SL=-2.5%, MaxHold=24h, MinMv=0.8%
  - Also checks 15m 48h & 1h 10d baselines to verify whether the timeframe phase transition holds OOS!
  - Finally evaluates the combined Tier 1 + Tier 2 portfolio (all pairs & top survivors) including
    realized daily Sharpe, MaxDD, and correlation with BTC/ETH daily returns.
"""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import time
from typing import Any

import numpy as np
import pandas as pd

from backtest_tier1_pairs import (
    DB_PATH as TIER1_DB,
    EVAL_START_MS,
    GROSS_NOTIONAL,
    PAIRS as TIER1_PAIRS,
    BacktestConfig,
    compute_pair_signals,
    compute_rolling_adf_series,
    resample_ohlcv,
    run_pair_backtest,
    summarize_trades,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
TIER2_DB = PROJECT_ROOT / "data" / "pairs_tier2_5m_202412_202612.sqlite3"

TIER2_PAIRS: tuple[tuple[str, str, str], ...] = (
    ("ETHUSDT", "LDOUSDT", "ETH_Stake"),
    ("AAVEUSDT", "UNIUSDT", "ETH_DeFi"),
    ("ETHUSDT", "SOLUSDT", "Major_L1"),
    ("BTCUSDT", "ETHUSDT", "Big2"),
    ("SOLUSDT", "SUIUSDT", "Next_L1"),
    ("AVAXUSDT", "NEARUSDT", "Alt_L1"),
    ("WIFUSDT", "1000BONKUSDT", "Sol_Meme"),
)


def load_symbols_from_dbs(
    dbs: list[Path], symbols: list[str]
) -> tuple[dict[str, pd.DataFrame], dict[str, pd.Series]]:
    klines: dict[str, pd.DataFrame] = {}
    fundings: dict[str, pd.Series] = {}
    for db_path in dbs:
        if not db_path.exists():
            continue
        with closing(sqlite3.connect(db_path)) as db:
            for sym in symbols:
                if sym in klines:
                    continue
                cnt = db.execute(
                    "SELECT COUNT(*) FROM klines_5m WHERE symbol=?", (sym,)
                ).fetchone()[0]
                if cnt == 0:
                    continue
                df = pd.read_sql_query(
                    "SELECT open_time_ms, open, high, low, close, quote_vol "
                    "FROM klines_5m WHERE symbol=? ORDER BY open_time_ms ASC",
                    db,
                    params=(sym,),
                )
                klines[sym] = df.drop_duplicates("open_time_ms").set_index("open_time_ms")
                fdf = pd.read_sql_query(
                    "SELECT calc_time_ms, funding_rate FROM funding_rates WHERE symbol=? ORDER BY calc_time_ms ASC",
                    db,
                    params=(sym,),
                )
                fundings[sym] = (
                    fdf.drop_duplicates("calc_time_ms").set_index("calc_time_ms")["funding_rate"]
                    if not fdf.empty
                    else pd.Series(dtype=float)
                )
    return klines, fundings


def portfolio_daily_stats(
    trades: list[dict[str, Any]],
    fee_rt_gross: float,
    capital_base: float,
    bench_daily_ret: pd.Series | None = None,
) -> dict[str, float]:
    if not trades:
        return {"net": 0.0, "pf": 0.0, "mdd_pct": 0.0, "sharpe": 0.0, "corr": np.nan}
    fee = GROSS_NOTIONAL * fee_rt_gross
    daily: dict[int, float] = {}
    wins = 0.0
    losses = 0.0
    for tr in trades:
        net = tr["gross_pnl"] - fee
        if net > 0:
            wins += net
        else:
            losses += -net
        d = tr["exit_ts"] // 86_400_000
        daily[d] = daily.get(d, 0.0) + net

    d_min, d_max = min(daily), max(daily)
    days = list(range(d_min, d_max + 1))
    pnls = np.array([daily.get(d, 0.0) for d in days], dtype=np.float64)
    rets = pnls / capital_base
    eq = capital_base + np.cumsum(pnls)
    peak = np.maximum.accumulate(np.concatenate([[capital_base], eq]))[1:]
    mdd_pct = float(((peak - eq) / peak * 100.0).max())
    sharpe = float(rets.mean() / rets.std() * np.sqrt(365)) if rets.std() > 1e-12 else 0.0
    pf = float(wins / losses) if losses > 1e-9 else 99.0

    corr = np.nan
    if bench_daily_ret is not None:
        s_port = pd.Series(rets, index=days)
        common = s_port.index.intersection(bench_daily_ret.index)
        if len(common) > 30:
            corr = float(s_port.loc[common].corr(bench_daily_ret.loc[common]))
    return {"net": float(pnls.sum()), "pf": pf, "mdd_pct": mdd_pct, "sharpe": sharpe, "corr": corr}


def main() -> None:
    t0 = time.time()
    all_syms = sorted(
        {s for a, b, _ in (TIER1_PAIRS + TIER2_PAIRS) for s in (a, b)}
    )
    print(f"Loading {len(all_syms)} symbols from Tier 1 + Tier 2 SQLite DBs...")
    klines_5m, fundings = load_symbols_from_dbs([TIER2_DB, TIER1_DB], all_syms)
    print(f"Loaded {len(klines_5m)} symbols in {time.time()-t0:.1f}s\n")

    # Daily benchmark returns for correlation check (BTC & ETH)
    def _daily_ret(df: pd.DataFrame) -> pd.Series:
        s = df["close"].groupby(df.index // 86_400_000).last()
        return s.pct_change().dropna()

    btc_dret = _daily_ret(klines_5m["BTCUSDT"])
    eth_dret = _daily_ret(klines_5m["ETHUSDT"])

    # =========================================================================
    # SECTION 1: Tier 2 Cointegration & Half-Life Diagnostics
    # =========================================================================
    print("=" * 112)
    print("SECTION 1: TIER 2 COINTEGRATION, CORRELATION & HALF-LIFE DIAGNOSTICS (2025-01 ~ 2026-12)")
    print("=" * 112)
    print(f"{'Pair':24s} {'Sector':10s} {'5mCorr':>7s} {'MedBeta':>8s} {'MedStd%':>8s} "
          f"{'5m ADF<5%':>10s} {'5m MedHL':>9s} {'1h ADF<5%':>10s} {'1h MedHL':>9s}")

    for a, b, sec in TIER2_PAIRS:
        da5, db5 = klines_5m[a], klines_5m[b]
        common = da5.index.intersection(db5.index)
        mask = common >= EVAL_START_MS
        corr5 = float(np.log(da5.loc[common, "close"]).diff()[mask].corr(
            np.log(db5.loc[common, "close"]).diff()[mask]
        ))
        sig5 = compute_pair_signals(da5, db5, window=1440, hedge_mode="rolling_ols")
        adf5, hl5 = compute_rolling_adf_series(da5, db5, window=1440, step=288)
        sig5_e = sig5.loc[sig5.index >= EVAL_START_MS]
        adf5_e = adf5.loc[adf5.index >= EVAL_START_MS].dropna()
        hl5_h = (hl5.loc[hl5.index >= EVAL_START_MS] * (5 / 60.0))
        hl5_med = float(hl5_h[(hl5_h > 0) & (hl5_h <= 500)].median())

        da60, db60 = resample_ohlcv(da5, 60), resample_ohlcv(db5, 60)
        adf60, hl60 = compute_rolling_adf_series(da60, db60, window=336, step=24)
        adf60_e = adf60.loc[adf60.index >= EVAL_START_MS].dropna()
        hl60_h = hl60.loc[hl60.index >= EVAL_START_MS]
        hl60_med = float(hl60_h[(hl60_h > 0) & (hl60_h <= 500)].median())

        print(
            f"{a+'/'+b:24s} {sec:10s} {corr5:7.3f} {sig5_e['beta'].median():8.3f} "
            f"{sig5_e['spread_std'].median()*100:7.2f}% "
            f"{(adf5_e < -2.86).mean()*100:9.1f}% {hl5_med:8.1f}h "
            f"{(adf60_e < -2.86).mean()*100:9.1f}% {hl60_med:8.1f}h"
        )

    # =========================================================================
    # SECTION 2: Zero-Tuning Frozen Tier-1 Configs Applied to Tier 2 (Pure OOS!)
    # =========================================================================
    frozen_configs = [
        ("A: 5m 12h Z=3.5 MinMv=0.6% SL=2.0%", 144, 3.5, 0.006, 0.020, "rolling_ols"),
        ("B: 5m 12h Z=4.0 MinMv=0.6% SL=2.0%", 144, 4.0, 0.006, 0.020, "rolling_ols"),
        ("C: 5m 12h Z=4.0 MinMv=0.8% SL=2.5%", 144, 4.0, 0.008, 0.025, "rolling_ols"),
        ("D: 5m 12h Z=4.0 MinMv=0.6% VolPar",  144, 4.0, 0.006, 0.020, "vol_parity"),
    ]

    tier2_trades_by_cfg: dict[str, dict[tuple[str, str], list[dict[str, Any]]]] = {}
    for label, win, ez, mm, hs, hm in frozen_configs:
        print("\n" + "=" * 126)
        print(f"TIER 2 PURE OOS — {label}")
        print("=" * 126)
        print(f"{'Pair':22s} {'Sector':10s} {'N':>4s} {'WR%':>5s} {'Gross$(bp)':>13s} | "
              f"{'M+M(PF)':>13s} | {'M+T(PF)':>13s} | {'T+T(PF)':>13s} | {'25/26 @M+T':>14s} {'MDD%':>5s}")
        all_t: list[dict[str, Any]] = []
        per_pair_map: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for a, b, sec in TIER2_PAIRS:
            sig = compute_pair_signals(klines_5m[a], klines_5m[b], window=win, hedge_mode=hm)
            cfg = BacktestConfig(
                tf_min=5, window=win, hedge_mode=hm,
                entry_z=ez, exit_z=0.0, stop_z=0.0, hard_stop_pct=hs,
                max_hold_bars=288, cooldown_bars=6, min_expected_move=mm,
            )
            tr = run_pair_backtest(sig, fundings[a], fundings[b], cfg)
            per_pair_map[(a, b)] = tr
            all_t.extend(tr)
            s0 = summarize_trades(tr, 0.0)
            smm = summarize_trades(tr, 0.0004)
            smt = summarize_trades(tr, 0.0007)
            stt = summarize_trades(tr, 0.0010)
            print(
                f"{a+'/'+b:22s} {sec:10s} {s0['n']:4d} {smt['wr']:5.1f} "
                f"{s0['gross']:+6.1f}({s0['avg_bps']:+5.1f}) | "
                f"{smm['net']:+6.1f}({smm['pf']:4.2f}) | "
                f"{smt['net']:+6.1f}({smt['pf']:4.2f}) | "
                f"{stt['net']:+6.1f}({stt['pf']:4.2f}) | "
                f"{smt['y25']:+6.0f}/{smt['y26']:+6.0f} {smt['mdd']:5.1f}%"
            )
        tier2_trades_by_cfg[label] = per_pair_map
        all_t.sort(key=lambda x: x["exit_ts"])
        s0 = summarize_trades(all_t, 0.0)
        smm = summarize_trades(all_t, 0.0004)
        smt = summarize_trades(all_t, 0.0007)
        stt = summarize_trades(all_t, 0.0010)
        sstr = summarize_trades(all_t, 0.0014)
        print(
            f"{'>> TIER 2 SUM (7p)':22s} {'ALL':10s} {s0['n']:4d} {smt['wr']:5.1f} "
            f"{s0['gross']:+6.1f}({s0['avg_bps']:+5.1f}) | "
            f"{smm['net']:+6.1f}({smm['pf']:4.2f}) | "
            f"{smt['net']:+6.1f}({smt['pf']:4.2f}) | "
            f"{stt['net']:+6.1f}({stt['pf']:4.2f}) | "
            f"{smt['y25']:+6.0f}/{smt['y26']:+6.0f}   Strict={sstr['net']:+.1f}({sstr['pf']:.2f})"
        )

    # =========================================================================
    # SECTION 3: Check Timeframe Phase Transition on Tier 2 (1h 10d MR vs MOM)
    # =========================================================================
    print("\n" + "=" * 112)
    print("SECTION 3: VERIFY TIMEFRAME PHASE TRANSITION ON TIER 2 (1h 10d Z=2.0 MR BASELINE)")
    print("=" * 112)
    t2_1h_all: list[dict[str, Any]] = []
    for a, b, sec in TIER2_PAIRS:
        da60, db60 = resample_ohlcv(klines_5m[a], 60), resample_ohlcv(klines_5m[b], 60)
        sig = compute_pair_signals(da60, db60, window=240, hedge_mode="rolling_ols")
        cfg = BacktestConfig(tf_min=60, window=240, hedge_mode="rolling_ols",
                             entry_z=2.0, exit_z=0.0, stop_z=4.0, hard_stop_pct=0.030,
                             max_hold_bars=96, cooldown_bars=2)
        tr = run_pair_backtest(sig, fundings[a], fundings[b], cfg)
        t2_1h_all.extend(tr)
        s0 = summarize_trades(tr, 0.0)
        smt = summarize_trades(tr, 0.0007)
        print(f"  {a+'/'+b:22s} ({sec:9s}) N={s0['n']:3d} Gross={s0['gross']:+7.1f} | M+T={smt['net']:+7.1f} (PF {smt['pf']:.2f})")
    s0 = summarize_trades(t2_1h_all, 0.0)
    smt = summarize_trades(t2_1h_all, 0.0007)
    print(f"  >> TIER 2 1h 10d MR SUM: N={s0['n']:4d} Gross={s0['gross']:+7.1f} | M+T={smt['net']:+7.1f} (PF {smt['pf']:.2f})")

    # =========================================================================
    # SECTION 4: Combined Tier 1 + Tier 2 Portfolio Summary (Config B & Config C)
    # =========================================================================
    print("\n" + "=" * 120)
    print("SECTION 4: COMBINED 12-PAIR UNIVERSE SUMMARY (FROZEN CONFIG B: 5m 12h Z=4.0 MinMv=0.6% SL=2.0%)")
    print("=" * 120)
    all_12_trades: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for a, b, sec in TIER1_PAIRS:
        sig = compute_pair_signals(klines_5m[a], klines_5m[b], window=144, hedge_mode="rolling_ols")
        cfg = BacktestConfig(tf_min=5, window=144, hedge_mode="rolling_ols",
                             entry_z=4.0, exit_z=0.0, stop_z=0.0, hard_stop_pct=0.020,
                             max_hold_bars=288, cooldown_bars=6, min_expected_move=0.006)
        all_12_trades[(a, b)] = run_pair_backtest(sig, fundings[a], fundings[b], cfg)
    all_12_trades.update(tier2_trades_by_cfg["B: 5m 12h Z=4.0 MinMv=0.6% SL=2.0%"])

    all_flat = sorted([tr for lst in all_12_trades.values() for tr in lst], key=lambda x: x["exit_ts"])
    # Capital base: assume 2,000 U shared pool (allows up to 2 simultaneous 1,000 U pairs at 1x, or 4 at 2x)
    for pool_name, trades_pool, cap in [
        ("ALL 12 PAIRS (zero selection, cap=2000U)", all_flat, 2000.0),
        (
            "TIER 2 ONLY (7 pairs pure OOS, cap=2000U)",
            sorted([tr for p in TIER2_PAIRS for tr in all_12_trades[(p[0], p[1])]], key=lambda x: x["exit_ts"]),
            2000.0,
        ),
    ]:
        print(f"\n--- {pool_name} | N={len(trades_pool)} ({len(trades_pool)/723:.2f}/day) ---")
        for fn, fr in [("Gross(0.00%)", 0.0), ("M+M(0.04%)", 0.0004), ("M+T(0.07%)", 0.0007), ("T+T(0.10%)", 0.0010), ("Strict(0.14%)", 0.0014)]:
            st = portfolio_daily_stats(trades_pool, fr, cap, btc_dret)
            st_eth = portfolio_daily_stats(trades_pool, fr, cap, eth_dret)
            s_yr = summarize_trades(trades_pool, fr)
            print(
                f"  {fn:13s}: Net={st['net']:+8.1f} ({st['net']/cap*100:+6.1f}%) | PF={st['pf']:.2f} | "
                f"25/26={s_yr['y25']:+6.0f}/{s_yr['y26']:+6.0f} | MDD={st['mdd_pct']:5.1f}% | "
                f"Sharpe={st['sharpe']:+.2f} | r_BTC={st['corr']:+.3f} r_ETH={st_eth['corr']:+.3f}"
            )

    print(f"\nTotal elapsed: {time.time()-t0:.1f}s")


if __name__ == "__main__":
    main()
