"""Tier 1 Pairs Trading (Statistical Arbitrage) 2-Year Backtest & Cointegration Diagnostics.

Pairs tested (2025-01-01 ~ 2026-12-24, with 2024-12 warmup):
  1. XRPUSDT / XLMUSDT      (Payment twins)
  2. ARBUSDT / OPUSDT       (ETH L2 twins)
  3. SUIUSDT / APTUSDT      (Move L1 twins)
  4. DOGEUSDT / 1000SHIBUSDT (Meme twins A)
  5. DOGEUSDT / 1000PEPEUSDT (Meme twins B)

Key guarantees:
  - Strict zero-lookahead rolling stats (OLS / Vol-Parity / Fixed ratio).
  - Strict Next-Bar-Open execution (signal at bar t close -> fill at bar t+1 open).
  - Exact 8h Binance historical funding-rate cashflow accounting.
  - Gross notional = 1,000 U per trade (notional_A + notional_B = 1,000 U).
    Fee tiers on 1,000 U gross (2,000 U round-trip turnover across 4 leg fills):
      * Gross (0.00%): raw price + funding alpha check
      * Maker+Maker (0.02%/leg = 0.04% gross RT = 0.40 U/trade)
      * Maker+Taker (0.02%+0.05% = 0.07% gross RT = 0.70 U/trade)
      * Taker+Taker (0.05%/leg = 0.10% gross RT = 1.00 U/trade)
      * Strict Taker+Slip (0.07%/leg = 0.14% gross RT = 1.40 U/trade)
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
import sqlite3
import time
from typing import Any

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DB_PATH = PROJECT_ROOT / "data" / "pairs_tier1_5m_202412_202612.sqlite3"

PAIRS: tuple[tuple[str, str, str], ...] = (
    ("XRPUSDT", "XLMUSDT", "Payment"),
    ("ARBUSDT", "OPUSDT", "ETH_L2"),
    ("SUIUSDT", "APTUSDT", "Move_L1"),
    ("DOGEUSDT", "1000SHIBUSDT", "Meme_A"),
    ("DOGEUSDT", "1000PEPEUSDT", "Meme_B"),
)

EVAL_START_MS = int(datetime(2025, 1, 1, 0, 0, tzinfo=UTC).timestamp() * 1000)
YEAR_2026_MS = int(datetime(2026, 1, 1, 0, 0, tzinfo=UTC).timestamp() * 1000)
GROSS_NOTIONAL = 1000.0


def load_5m_and_funding(db_path: Path) -> tuple[dict[str, pd.DataFrame], dict[str, pd.Series]]:
    symbols = sorted({s for a, b, _ in PAIRS for s in (a, b)})
    klines: dict[str, pd.DataFrame] = {}
    fundings: dict[str, pd.Series] = {}
    with closing(sqlite3.connect(db_path)) as db:
        for sym in symbols:
            df = pd.read_sql_query(
                "SELECT open_time_ms, open, high, low, close, quote_vol "
                "FROM klines_5m WHERE symbol=? ORDER BY open_time_ms ASC",
                db,
                params=(sym,),
            )
            df = df.drop_duplicates("open_time_ms").set_index("open_time_ms")
            klines[sym] = df

            fdf = pd.read_sql_query(
                "SELECT calc_time_ms, funding_rate FROM funding_rates WHERE symbol=? ORDER BY calc_time_ms ASC",
                db,
                params=(sym,),
            )
            if not fdf.empty:
                fdf = fdf.drop_duplicates("calc_time_ms").set_index("calc_time_ms")
                fundings[sym] = fdf["funding_rate"]
            else:
                fundings[sym] = pd.Series(dtype=float)
    return klines, fundings


def resample_ohlcv(df_5m: pd.DataFrame, tf_min: int) -> pd.DataFrame:
    if tf_min == 5:
        return df_5m
    step_ms = tf_min * 60_000
    bucket = (df_5m.index.to_numpy(dtype=np.int64) // step_ms) * step_ms
    g = df_5m.groupby(bucket, sort=True)
    out = pd.DataFrame(
        {
            "open": g["open"].first(),
            "high": g["high"].max(),
            "low": g["low"].min(),
            "close": g["close"].last(),
            "quote_vol": g["quote_vol"].sum(),
            "cnt": g["close"].count(),
        }
    )
    expected = tf_min // 5
    out = out[out["cnt"] == expected].drop(columns=["cnt"])
    out.index.name = "open_time_ms"
    return out


def adf_tstat_and_halflife(series: np.ndarray) -> tuple[float, float]:
    """Simple zero-lag Dickey-Fuller t-stat and OU half-life (in bars) on a 1D spread slice."""
    n = len(series)
    if n < 30:
        return np.nan, np.nan
    y_lag = series[:-1]
    dy = series[1:] - y_lag
    x_mean = y_lag.mean()
    y_mean = dy.mean()
    dx = y_lag - x_mean
    sxx = float(np.dot(dx, dx))
    if sxx <= 1e-18:
        return np.nan, np.nan
    beta = float(np.dot(dx, dy - y_mean)) / sxx
    resid = (dy - y_mean) - beta * dx
    s2 = float(np.dot(resid, resid)) / max(1, n - 3)
    se = np.sqrt(s2 / sxx)
    tstat = beta / se if se > 1e-18 else np.nan
    if beta < -1e-9:
        hl = -np.log(2.0) / beta
    else:
        hl = np.nan
    return float(tstat), float(hl)


def compute_pair_signals(
    df_a: pd.DataFrame,
    df_b: pd.DataFrame,
    *,
    window: int,
    hedge_mode: str,
) -> pd.DataFrame:
    """Align pair bars and compute zero-lookahead beta, spread_std, and Z-score."""
    common_idx = df_a.index.intersection(df_b.index)
    a = df_a.loc[common_idx]
    b = df_b.loc[common_idx]

    la = np.log(a["close"].astype(float))
    lb = np.log(b["close"].astype(float))

    # Center log prices to avoid any floating-point catastrophic cancellation
    la0 = la - la.iloc[0]
    lb0 = lb - lb.iloc[0]

    if hedge_mode == "rolling_ols":
        cov_ab = la0.rolling(window, min_periods=window).cov(lb0)
        var_b = lb0.rolling(window, min_periods=window).var()
        var_a = la0.rolling(window, min_periods=window).var()
        beta = (cov_ab / var_b.replace(0.0, np.nan)).clip(0.3, 3.0)
        mean_a = la0.rolling(window, min_periods=window).mean()
        mean_b = lb0.rolling(window, min_periods=window).mean()
        # Residual of current bar using the SAME rolling beta estimated at bar t
        resid = (la0 - mean_a) - beta * (lb0 - mean_b)
        var_e = (var_a - 2.0 * beta * cov_ab + (beta ** 2) * var_b).clip(lower=1e-12)
        spread_std = np.sqrt(var_e)
        z = resid / spread_std
    elif hedge_mode == "vol_parity":
        ra = la.diff()
        rb = lb.diff()
        vol_a = ra.rolling(window, min_periods=window).std()
        vol_b = rb.rolling(window, min_periods=window).std()
        beta = (vol_a / vol_b.replace(0.0, np.nan)).clip(0.3, 3.0)
        # Compute in-window spread using bar t's beta: spread_k = la0_k - beta_t * lb0_k
        mean_a = la0.rolling(window, min_periods=window).mean()
        mean_b = lb0.rolling(window, min_periods=window).mean()
        var_a = la0.rolling(window, min_periods=window).var()
        var_b = lb0.rolling(window, min_periods=window).var()
        cov_ab = la0.rolling(window, min_periods=window).cov(lb0)
        resid = (la0 - mean_a) - beta * (lb0 - mean_b)
        var_e = (var_a - 2.0 * beta * cov_ab + (beta ** 2) * var_b).clip(lower=1e-12)
        spread_std = np.sqrt(var_e)
        z = resid / spread_std
    elif hedge_mode == "fixed_ratio":
        beta = pd.Series(1.0, index=common_idx)
        spread = la0 - lb0
        s_mean = spread.rolling(window, min_periods=window).mean()
        spread_std = spread.rolling(window, min_periods=window).std().clip(lower=1e-6)
        z = (spread - s_mean) / spread_std
    else:
        raise ValueError(f"Unknown hedge_mode: {hedge_mode}")

    out = pd.DataFrame(
        {
            "open_a": a["open"].to_numpy(dtype=np.float64),
            "close_a": a["close"].to_numpy(dtype=np.float64),
            "open_b": b["open"].to_numpy(dtype=np.float64),
            "close_b": b["close"].to_numpy(dtype=np.float64),
            "beta": beta.to_numpy(dtype=np.float64),
            "spread_std": spread_std.to_numpy(dtype=np.float64),
            "z": z.to_numpy(dtype=np.float64),
        },
        index=common_idx,
    )
    return out


def compute_rolling_adf_series(
    df_a: pd.DataFrame,
    df_b: pd.DataFrame,
    *,
    window: int,
    step: int,
) -> tuple[pd.Series, pd.Series]:
    """Compute rolling ADF t-stat and half-life every `step` bars (forward-filled, zero lookahead)."""
    common_idx = df_a.index.intersection(df_b.index)
    la = np.log(df_a.loc[common_idx, "close"].to_numpy(dtype=np.float64))
    lb = np.log(df_b.loc[common_idx, "close"].to_numpy(dtype=np.float64))
    n = len(common_idx)
    adf_arr = np.full(n, np.nan, dtype=np.float64)
    hl_arr = np.full(n, np.nan, dtype=np.float64)

    last_adf = np.nan
    last_hl = np.nan
    for i in range(window - 1, n):
        if (i - (window - 1)) % step == 0:
            ya = la[i - window + 1 : i + 1]
            xb = lb[i - window + 1 : i + 1]
            xm = xb.mean()
            ym = ya.mean()
            dx = xb - xm
            sxx = float(np.dot(dx, dx))
            if sxx > 1e-18:
                b_hat = float(np.dot(dx, ya - ym)) / sxx
                b_hat = max(0.3, min(3.0, b_hat))
                sp = (ya - ym) - b_hat * dx
                last_adf, last_hl = adf_tstat_and_halflife(sp)
            else:
                last_adf, last_hl = np.nan, np.nan
        adf_arr[i] = last_adf
        hl_arr[i] = last_hl

    return (
        pd.Series(adf_arr, index=common_idx),
        pd.Series(hl_arr, index=common_idx),
    )


@dataclass
class BacktestConfig:
    tf_min: int
    window: int
    hedge_mode: str
    entry_z: float
    exit_z: float
    stop_z: float            # 0 disables Z-stop
    hard_stop_pct: float     # e.g. 0.025 = -2.5% on 1000 U gross; 0 disables
    max_hold_bars: int
    cooldown_bars: int = 2
    min_expected_move: float = 0.0  # min (entry_z - exit_z) * spread_std * 0.5 (gross return %)
    adf_max: float = 0.0            # e.g. -2.86; 0 disables


def run_pair_backtest(
    sig: pd.DataFrame,
    fr_a: pd.Series,
    fr_b: pd.Series,
    cfg: BacktestConfig,
    adf_series: pd.Series | None = None,
) -> list[dict[str, Any]]:
    """Simulate strict Next-Bar-Open trades over EVAL_START_MS+."""
    ts = sig.index.to_numpy(dtype=np.int64)
    open_a = sig["open_a"].to_numpy()
    close_a = sig["close_a"].to_numpy()
    open_b = sig["open_b"].to_numpy()
    close_b = sig["close_b"].to_numpy()
    beta_arr = sig["beta"].to_numpy()
    std_arr = sig["spread_std"].to_numpy()
    z_arr = sig["z"].to_numpy()
    adf_arr = adf_series.reindex(sig.index).to_numpy() if adf_series is not None else None

    # Pre-index funding rates for fast binary search
    fr_a_ts = fr_a.index.to_numpy(dtype=np.int64) if len(fr_a) else np.array([], dtype=np.int64)
    fr_a_val = fr_a.to_numpy(dtype=np.float64) if len(fr_a) else np.array([], dtype=np.float64)
    fr_b_ts = fr_b.index.to_numpy(dtype=np.int64) if len(fr_b) else np.array([], dtype=np.int64)
    fr_b_val = fr_b.to_numpy(dtype=np.float64) if len(fr_b) else np.array([], dtype=np.float64)

    def _funding_pnl(t0: int, t1: int, dir_a: int, not_a: float, dir_b: int, not_b: float) -> float:
        pnl = 0.0
        if len(fr_a_ts):
            i0 = int(np.searchsorted(fr_a_ts, t0, side="right"))
            i1 = int(np.searchsorted(fr_a_ts, t1, side="right"))
            if i1 > i0:
                pnl += -dir_a * not_a * float(fr_a_val[i0:i1].sum())
        if len(fr_b_ts):
            j0 = int(np.searchsorted(fr_b_ts, t0, side="right"))
            j1 = int(np.searchsorted(fr_b_ts, t1, side="right"))
            if j1 > j0:
                pnl += -dir_b * not_b * float(fr_b_val[j0:j1].sum())
        return pnl

    n = len(ts)
    pos = 0  # +1 = LONG spread (Long A, Short B); -1 = SHORT spread (Short A, Long B)
    entry_idx = -1
    entry_ts = 0
    entry_pa = 0.0
    entry_pb = 0.0
    not_a = 0.0
    not_b = 0.0
    entry_beta = 1.0
    entry_z_val = 0.0
    cooldown_until = -1

    trades: list[dict[str, Any]] = []

    # Loop bar t from 0 to n-2; signal at close of bar t executes at open of bar t+1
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
            # Current MTM PnL at close of bar t (before next open fill)
            dir_a = pos
            dir_b = -pos
            mtm_pnl = (
                dir_a * not_a * (close_a[t] / entry_pa - 1.0)
                + dir_b * not_b * (close_b[t] / entry_pb - 1.0)
            )
            mtm_pct = mtm_pnl / GROSS_NOTIONAL

            exit_reason = ""
            if (pos == 1 and zt >= -cfg.exit_z) or (pos == -1 and zt <= cfg.exit_z):
                exit_reason = "TP"
            elif cfg.hard_stop_pct > 0 and mtm_pct <= -cfg.hard_stop_pct:
                exit_reason = "PNL_STOP"
            elif cfg.stop_z > 0 and ((pos == 1 and zt <= -cfg.stop_z) or (pos == -1 and zt >= cfg.stop_z)):
                exit_reason = "Z_STOP"
            elif bars_held >= cfg.max_hold_bars:
                exit_reason = "TIME_STOP"

            if exit_reason:
                exit_ts = int(ts[t + 1])
                exit_pa = float(open_a[t + 1])
                exit_pb = float(open_b[t + 1])
                price_pnl = (
                    dir_a * not_a * (exit_pa / entry_pa - 1.0)
                    + dir_b * not_b * (exit_pb / entry_pb - 1.0)
                )
                fund_pnl = _funding_pnl(entry_ts, exit_ts, dir_a, not_a, dir_b, not_b)
                trades.append(
                    {
                        "entry_ts": entry_ts,
                        "exit_ts": exit_ts,
                        "dir": pos,
                        "beta": entry_beta,
                        "entry_z": entry_z_val,
                        "exit_z": float(zt),
                        "bars_held": bars_held,
                        "hold_h": bars_held * cfg.tf_min / 60.0,
                        "price_pnl": price_pnl,
                        "fund_pnl": fund_pnl,
                        "gross_pnl": price_pnl + fund_pnl,
                        "reason": exit_reason,
                    }
                )
                pos = 0
                if exit_reason in ("PNL_STOP", "Z_STOP"):
                    cooldown_until = t + 1 + cfg.cooldown_bars
            continue

        # Flat -> check entry
        if t < cooldown_until:
            continue
        if cfg.adf_max < 0 and adf_arr is not None:
            av = adf_arr[t]
            if not np.isfinite(av) or av > cfg.adf_max:
                continue

        # Expected gross return on 1,000 U gross when Z reverts from entry_z to exit_z
        # For spread = log(A) - beta*log(B) with w_A = 1/(1+beta), w_B = beta/(1+beta):
        # 1 unit of spread move yields 1/(1+beta) * GROSS_NOTIONAL
        expected_gross_ret = (abs(zt) - cfg.exit_z) * st / (1.0 + bt)
        if cfg.min_expected_move > 0 and expected_gross_ret < cfg.min_expected_move:
            continue

        if zt >= cfg.entry_z and (cfg.stop_z <= 0 or zt < cfg.stop_z):
            pos = -1  # Short spread: Short A, Long B
        elif zt <= -cfg.entry_z and (cfg.stop_z <= 0 or zt > -cfg.stop_z):
            pos = 1   # Long spread: Long A, Short B

        if pos != 0:
            entry_idx = t + 1
            entry_ts = int(ts[t + 1])
            entry_pa = float(open_a[t + 1])
            entry_pb = float(open_b[t + 1])
            entry_beta = float(bt)
            not_a = GROSS_NOTIONAL / (1.0 + entry_beta)
            not_b = GROSS_NOTIONAL - not_a
            entry_z_val = float(zt)

    return trades


def summarize_trades(trades: list[dict[str, Any]], fee_rt_gross: float) -> dict[str, Any]:
    """Compute performance metrics for a given round-trip fee rate on GROSS_NOTIONAL."""
    fee_per_trade = GROSS_NOTIONAL * fee_rt_gross
    n = len(trades)
    if n == 0:
        return {
            "n": 0, "wr": 0.0, "net": 0.0, "pf": 0.0, "mdd": 0.0,
            "y25": 0.0, "y26": 0.0, "avg_h": 0.0, "fund": 0.0,
            "tp_pct": 0.0, "gross": 0.0, "avg_bps": 0.0,
        }
    nets = np.array([t["gross_pnl"] - fee_per_trade for t in trades], dtype=np.float64)
    grosses = np.array([t["gross_pnl"] for t in trades], dtype=np.float64)
    funds = sum(t["fund_pnl"] for t in trades)
    y25 = float(sum(t["gross_pnl"] - fee_per_trade for t in trades if t["exit_ts"] < YEAR_2026_MS))
    y26 = float(sum(t["gross_pnl"] - fee_per_trade for t in trades if t["exit_ts"] >= YEAR_2026_MS))

    wins = nets[nets > 0].sum()
    losses = -nets[nets < 0].sum()
    pf = float(wins / losses) if losses > 1e-9 else (99.0 if wins > 0 else 0.0)
    wr = float((nets > 0).mean() * 100.0)

    eq = GROSS_NOTIONAL + np.cumsum(nets)
    peak = np.maximum.accumulate(np.concatenate([[GROSS_NOTIONAL], eq]))[1:]
    dd = (peak - eq) / peak * 100.0
    mdd = float(dd.max()) if len(dd) else 0.0

    tp_cnt = sum(1 for t in trades if t["reason"] == "TP")
    avg_h = float(np.mean([t["hold_h"] for t in trades]))
    return {
        "n": n,
        "wr": wr,
        "gross": float(grosses.sum()),
        "fund": float(funds),
        "net": float(nets.sum()),
        "pf": pf,
        "mdd": mdd,
        "y25": y25,
        "y26": y26,
        "avg_h": avg_h,
        "tp_pct": tp_cnt / n * 100.0,
        "avg_bps": float(nets.mean() / GROSS_NOTIONAL * 10_000.0),
    }


def main() -> None:
    t0 = time.time()
    print(f"Loading 5m dataset from {DB_PATH}...")
    klines_5m, fundings = load_5m_and_funding(DB_PATH)

    # Pre-build 5m / 15m / 1h DataFrames
    tf_data: dict[int, dict[str, pd.DataFrame]] = {5: klines_5m}
    for tf in (15, 60):
        tf_data[tf] = {sym: resample_ohlcv(df, tf) for sym, df in klines_5m.items()}
    print(f"Loaded & resampled in {time.time()-t0:.1f}s\n")

    # =========================================================================
    # SECTION 1: Rolling Cointegration & Half-Life Diagnostics (2025-2026)
    # =========================================================================
    print("=" * 108)
    print("SECTION 1: COINTEGRATION, CORRELATION & HALF-LIFE DIAGNOSTICS (2025-01 ~ 2026-12)")
    print("=" * 108)
    print(f"{'Pair':24s} {'TF':>4s} {'Win':>6s} {'RetCorr':>8s} {'MedBeta':>8s} {'MedStd%':>8s} "
          f"{'ADF<-2.86':>10s} {'ADF<-3.43':>10s} {'MedHL(h)':>9s} {'HL<=48h%':>9s}")
    diag_configs = [
        (5, 288 * 5, 288),   # 5m: 5-day window (1440 bars), evaluate daily
        (15, 96 * 7, 96),    # 15m: 7-day window (672 bars), evaluate daily
        (60, 24 * 14, 24),   # 1h: 14-day window (336 bars), evaluate daily
    ]
    adf_cache: dict[tuple[str, str, int, int], pd.Series] = {}
    for sym_a, sym_b, sector in PAIRS:
        for tf, win, step in diag_configs:
            da = tf_data[tf][sym_a]
            db = tf_data[tf][sym_b]
            common = da.index.intersection(db.index)
            eval_mask = common >= EVAL_START_MS
            ra = np.log(da.loc[common, "close"]).diff()[eval_mask]
            rb = np.log(db.loc[common, "close"]).diff()[eval_mask]
            corr = float(ra.corr(rb))

            sig = compute_pair_signals(da, db, window=win, hedge_mode="rolling_ols")
            adf_s, hl_s = compute_rolling_adf_series(da, db, window=win, step=step)
            adf_cache[(sym_a, sym_b, tf, win)] = adf_s

            sig_e = sig.loc[sig.index >= EVAL_START_MS]
            adf_e = adf_s.loc[adf_s.index >= EVAL_START_MS].dropna()
            hl_e = hl_s.loc[hl_s.index >= EVAL_START_MS]
            hl_hours = hl_e * (tf / 60.0)
            valid_hl = hl_hours[(hl_hours > 0) & (hl_hours <= 500)]
            med_hl = float(valid_hl.median()) if len(valid_hl) else np.nan
            pct_hl48 = float(((hl_hours > 0) & (hl_hours <= 48.0)).mean() * 100.0)
            pct_5 = float((adf_e < -2.86).mean() * 100.0) if len(adf_e) else 0.0
            pct_1 = float((adf_e < -3.43).mean() * 100.0) if len(adf_e) else 0.0
            print(
                f"{sym_a+'/'+sym_b:24s} {f'{tf}m':>4s} {win:6d} {corr:8.3f} "
                f"{sig_e['beta'].median():8.3f} {sig_e['spread_std'].median()*100:7.2f}% "
                f"{pct_5:9.1f}% {pct_1:9.1f}% {med_hl:9.1f} {pct_hl48:8.1f}%"
            )

    # =========================================================================
    # SECTION 2: Core Multi-Timeframe Grid (Baseline Z=2.0 -> 0.0, Stop Z=4.0 / -2.5%)
    # =========================================================================
    print("\n" + "=" * 124)
    print("SECTION 2: BASELINE BACKTEST ACROSS 5m / 15m / 1h (Rolling OLS, Z=2.0->0.0, ZStop=4.0, PnLStop=-2.5%)")
    print("Cost basis on 1,000 U gross: Gross=0% | M+M=0.04% | M+T=0.07% | T+T=0.10% | Strict=0.14%")
    print("=" * 124)
    print(f"{'Pair':22s} {'TF':>3s} {'N':>5s} {'WR%':>5s} {'AvgH':>5s} "
          f"{'Gross$':>8s} {'Fund$':>6s} | {'M+M(PF)':>13s} | {'M+T(PF)':>13s} | {'T+T(PF)':>13s} | {'25/26 @M+T':>16s} {'MDD%':>6s}")

    tf_base_params = [
        (5, 288, 288),      # 5m: 24h lookback (288 bars), 24h max hold
        (5, 864, 288),      # 5m: 3d lookback (864 bars), 24h max hold
        (15, 96 * 2, 96 * 2),   # 15m: 2d lookback (192 bars), 48h max hold
        (15, 96 * 5, 96 * 2),   # 15m: 5d lookback (480 bars), 48h max hold
        (60, 24 * 5, 24 * 4),   # 1h: 5d lookback (120 bars), 96h max hold
        (60, 24 * 10, 24 * 4),  # 1h: 10d lookback (240 bars), 96h max hold
    ]

    for tf, win, max_hold in tf_base_params:
        print(f"\n--- TF={tf}m | Lookback={win} bars ({win*tf/60:.0f}h) | MaxHold={max_hold*tf/60:.0f}h ---")
        port_trades: list[dict[str, Any]] = []
        for sym_a, sym_b, _ in PAIRS:
            sig = compute_pair_signals(tf_data[tf][sym_a], tf_data[tf][sym_b], window=win, hedge_mode="rolling_ols")
            cfg = BacktestConfig(
                tf_min=tf, window=win, hedge_mode="rolling_ols",
                entry_z=2.0, exit_z=0.0, stop_z=4.0, hard_stop_pct=0.025,
                max_hold_bars=max_hold, cooldown_bars=max(2, int(60 // tf)),
            )
            trades = run_pair_backtest(sig, fundings[sym_a], fundings[sym_b], cfg)
            port_trades.extend(trades)
            s0 = summarize_trades(trades, 0.0)
            smm = summarize_trades(trades, 0.0004)
            smt = summarize_trades(trades, 0.0007)
            stt = summarize_trades(trades, 0.0010)
            print(
                f"{sym_a+'/'+sym_b:22s} {f'{tf}m':>3s} {s0['n']:5d} {smt['wr']:5.1f} {s0['avg_h']:5.1f} "
                f"{s0['gross']:+8.1f} {s0['fund']:+6.1f} | "
                f"{smm['net']:+6.1f}({smm['pf']:4.2f}) | "
                f"{smt['net']:+6.1f}({smt['pf']:4.2f}) | "
                f"{stt['net']:+6.1f}({stt['pf']:4.2f}) | "
                f"{smt['y25']:+7.1f}/{smt['y26']:+7.1f} {smt['mdd']:5.1f}%"
            )
        port_trades.sort(key=lambda x: x["exit_ts"])
        p0 = summarize_trades(port_trades, 0.0)
        pmm = summarize_trades(port_trades, 0.0004)
        pmt = summarize_trades(port_trades, 0.0007)
        ptt = summarize_trades(port_trades, 0.0010)
        print(
            f"{'>> 5-PAIR SUM':22s} {f'{tf}m':>3s} {p0['n']:5d} {pmt['wr']:5.1f} {p0['avg_h']:5.1f} "
            f"{p0['gross']:+8.1f} {p0['fund']:+6.1f} | "
            f"{pmm['net']:+6.1f}({pmm['pf']:4.2f}) | "
            f"{pmt['net']:+6.1f}({pmt['pf']:4.2f}) | "
            f"{ptt['net']:+6.1f}({ptt['pf']:4.2f}) | "
            f"{pmt['y25']:+7.1f}/{pmt['y26']:+7.1f} {pmt['mdd']:5.1f}%"
        )

    # =========================================================================
    # SECTION 3: Systematic Ablation — Hedge Mode, Entry Z, Min Edge Filter, ADF Gate
    # =========================================================================
    print("\n" + "=" * 124)
    print("SECTION 3: ABLATION GRID (5-PAIR COMBINED) — HEDGE MODE / ENTRY_Z / MIN_EXPECTED_MOVE / ADF GATE")
    print("=" * 124)
    print(f"{'Variant':46s} {'N':>5s} {'WR%':>5s} {'Gross$':>8s} | {'M+M(PF)':>14s} | {'M+T(PF)':>14s} | {'T+T(PF)':>14s} | {'25/26 @M+T':>16s}")

    ablations = [
        # (label, tf, win, hedge, ez, xz, sz, hs, mh, min_move, adf_max)
        ("15m 5d | OLS | Z=2.0->0.0 (base)",            15, 480, "rolling_ols", 2.0, 0.0, 4.0, 0.025, 192, 0.0,   0.0),
        ("15m 5d | VolParity | Z=2.0->0.0",             15, 480, "vol_parity",  2.0, 0.0, 4.0, 0.025, 192, 0.0,   0.0),
        ("15m 5d | Fixed1:1 | Z=2.0->0.0",              15, 480, "fixed_ratio", 2.0, 0.0, 4.0, 0.025, 192, 0.0,   0.0),
        ("15m 5d | OLS | Z=2.5->0.0",                   15, 480, "rolling_ols", 2.5, 0.0, 4.5, 0.025, 192, 0.0,   0.0),
        ("15m 5d | OLS | Z=2.5->0.0 + MinMove>=0.5%",   15, 480, "rolling_ols", 2.5, 0.0, 4.5, 0.025, 192, 0.005, 0.0),
        ("15m 5d | OLS | Z=2.5->0.0 + MinMove>=0.8%",   15, 480, "rolling_ols", 2.5, 0.0, 4.5, 0.025, 192, 0.008, 0.0),
        ("15m 5d | OLS | Z=2.5->0.0 + NoZStop (PnL3%)", 15, 480, "rolling_ols", 2.5, 0.0, 0.0, 0.030, 192, 0.005, 0.0),
        ("15m 7d | OLS | Z=2.5->0.0 + ADF<-2.86",       15, 672, "rolling_ols", 2.5, 0.0, 4.5, 0.025, 192, 0.0,  -2.86),
        ("15m 7d | OLS | Z=2.5->0.0 + ADF<-2.5 + 0.5%", 15, 672, "rolling_ols", 2.5, 0.0, 4.5, 0.025, 192, 0.005,-2.50),
        ("15m 7d | Fixed1:1 | Z=2.5->0.0 + MinMove0.5%",15, 672, "fixed_ratio", 2.5, 0.0, 4.5, 0.025, 192, 0.005, 0.0),
        ("1h 10d | OLS | Z=2.0->0.0",                   60, 240, "rolling_ols", 2.0, 0.0, 4.0, 0.030,  96, 0.0,   0.0),
        ("1h 10d | VolParity | Z=2.0->0.0",             60, 240, "vol_parity",  2.0, 0.0, 4.0, 0.030,  96, 0.0,   0.0),
        ("1h 10d | Fixed1:1 | Z=2.0->0.0",              60, 240, "fixed_ratio", 2.0, 0.0, 4.0, 0.030,  96, 0.0,   0.0),
        ("1h 10d | OLS | Z=2.5->0.0 + MinMove>=0.8%",   60, 240, "rolling_ols", 2.5, 0.0, 4.5, 0.030,  96, 0.008, 0.0),
        ("1h 14d | OLS | Z=2.5->0.0 + ADF<-2.86",       60, 336, "rolling_ols", 2.5, 0.0, 4.5, 0.030, 120, 0.0,  -2.86),
        ("1h 14d | Fixed1:1 | Z=2.5->0.0 + MinMove0.8%",60, 336, "fixed_ratio", 2.5, 0.0, 4.5, 0.030, 120, 0.008, 0.0),
        ("5m 3d  | OLS | Z=2.5->0.0 + MinMove>=0.5%",    5, 864, "rolling_ols", 2.5, 0.0, 4.5, 0.020, 288, 0.005, 0.0),
        ("5m 3d  | Fixed1:1 | Z=2.5->0.0 + MinMove0.5%", 5, 864, "fixed_ratio", 2.5, 0.0, 4.5, 0.020, 288, 0.005, 0.0),
        ("5m 5d  | OLS | Z=2.5->0.0 + ADF<-2.86+0.5%",   5,1440, "rolling_ols", 2.5, 0.0, 4.5, 0.020, 288, 0.005,-2.86),
    ]

    for label, tf, win, hedge, ez, xz, sz, hs, mh, mm, adf_max in ablations:
        all_t: list[dict[str, Any]] = []
        for sym_a, sym_b, _ in PAIRS:
            sig = compute_pair_signals(tf_data[tf][sym_a], tf_data[tf][sym_b], window=win, hedge_mode=hedge)
            adf_s = adf_cache.get((sym_a, sym_b, tf, win)) if adf_max < 0 else None
            cfg = BacktestConfig(
                tf_min=tf, window=win, hedge_mode=hedge,
                entry_z=ez, exit_z=xz, stop_z=sz, hard_stop_pct=hs,
                max_hold_bars=mh, cooldown_bars=max(2, int(60 // tf)),
                min_expected_move=mm, adf_max=adf_max,
            )
            all_t.extend(run_pair_backtest(sig, fundings[sym_a], fundings[sym_b], cfg, adf_series=adf_s))
        all_t.sort(key=lambda x: x["exit_ts"])
        s0 = summarize_trades(all_t, 0.0)
        smm = summarize_trades(all_t, 0.0004)
        smt = summarize_trades(all_t, 0.0007)
        stt = summarize_trades(all_t, 0.0010)
        print(
            f"{label:46s} {s0['n']:5d} {smt['wr']:5.1f} {s0['gross']:+8.1f} | "
            f"{smm['net']:+7.1f}({smm['pf']:4.2f}) | "
            f"{smt['net']:+7.1f}({smt['pf']:4.2f}) | "
            f"{stt['net']:+7.1f}({stt['pf']:4.2f}) | "
            f"{smt['y25']:+7.1f}/{smt['y26']:+7.1f}"
        )

    print(f"\nTotal elapsed: {time.time()-t0:.1f}s")


if __name__ == "__main__":
    main()
