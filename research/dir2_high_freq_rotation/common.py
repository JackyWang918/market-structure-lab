"""高资金利用率 / 高频策略研究公共模块：统一加载 Top 50+ 永续合约库、动态防幸存者筛池与绩效统计。"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
import sqlite3

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[2]
UNIVERSE_DB = PROJECT_ROOT / "data" / "universe_top50_202412_2026.sqlite3"

EVAL_START = pd.Timestamp("2024-12-01 00:00:00", tz="UTC")
SPLIT_2026 = pd.Timestamp("2026-01-01 00:00:00", tz="UTC")


@dataclass
class UniversePanel:
    open: pd.DataFrame
    high: pd.DataFrame
    low: pd.DataFrame
    close: pd.DataFrame
    quote_vol: pd.DataFrame
    taker_buy_qvol: pd.DataFrame
    funding: pd.DataFrame  # aligned to 1h index (0 on non-settlement hours)
    symbols: list[str]


def load_universe_1h(db_path: Path = UNIVERSE_DB) -> UniversePanel:
    """加载全市场 1h 面板与对齐的 1h 资金费率矩阵。"""
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=30)) as db:
        df_k = pd.read_sql_query(
            """
            SELECT symbol, open_time_ms, open, high, low, close, quote_volume, taker_buy_quote_volume
            FROM klines_1h
            ORDER BY open_time_ms
            """,
            db,
        )
        df_f = pd.read_sql_query(
            """
            SELECT symbol, funding_time_ms, funding_rate
            FROM funding_rates
            ORDER BY funding_time_ms
            """,
            db,
        )

    df_k["dt"] = pd.to_datetime(df_k["open_time_ms"], unit="ms", utc=True)
    open_df = df_k.pivot(index="dt", columns="symbol", values="open").sort_index()
    high_df = df_k.pivot(index="dt", columns="symbol", values="high").sort_index()
    low_df = df_k.pivot(index="dt", columns="symbol", values="low").sort_index()
    close_df = df_k.pivot(index="dt", columns="symbol", values="close").sort_index()
    qvol_df = df_k.pivot(index="dt", columns="symbol", values="quote_volume").sort_index()
    tb_qvol_df = df_k.pivot(index="dt", columns="symbol", values="taker_buy_quote_volume").sort_index()

    # 将资金费率时间戳四舍五入对齐到整点小时（Binance 结算偶尔延迟数毫秒）
    df_f["hour_ms"] = ((df_f["funding_time_ms"] + 1_800_000) // 3_600_000) * 3_600_000
    df_f["dt"] = pd.to_datetime(df_f["hour_ms"], unit="ms", utc=True)
    fr_df = df_f.pivot_table(index="dt", columns="symbol", values="funding_rate", aggfunc="sum")
    fr_df = fr_df.reindex(index=close_df.index, columns=close_df.columns).fillna(0.0)

    return UniversePanel(
        open=open_df,
        high=high_df,
        low=low_df,
        close=close_df,
        quote_vol=qvol_df,
        taker_buy_qvol=tb_qvol_df,
        funding=fr_df,
        symbols=list(close_df.columns),
    )


def resample_panel(panel: UniversePanel, freq: str) -> UniversePanel:
    """将 1h 面板无损聚合为 4h / 8h / 1d 面板（UTC 整点对齐）。"""
    o = panel.open.resample(freq, label="left", closed="left").first()
    h = panel.high.resample(freq, label="left", closed="left").max()
    l = panel.low.resample(freq, label="left", closed="left").min()
    c = panel.close.resample(freq, label="left", closed="left").last()
    qv = panel.quote_vol.resample(freq, label="left", closed="left").sum(min_count=1)
    tb = panel.taker_buy_qvol.resample(freq, label="left", closed="left").sum(min_count=1)
    fr = panel.funding.resample(freq, label="left", closed="left").sum()
    return UniversePanel(
        open=o,
        high=h,
        low=l,
        close=c,
        quote_vol=qv,
        taker_buy_qvol=tb,
        funding=fr,
        symbols=panel.symbols,
    )


def build_pit_top_n_mask(
    quote_vol: pd.DataFrame,
    close: pd.DataFrame,
    top_n: int = 25,
    lookback_bars: int = 30 * 24,
    min_history_bars: int = 30 * 24,
    exclude_symbols: set[str] | None = None,
) -> pd.DataFrame:
    """Point-in-Time 动态 Top N 流动性币池掩码（严格零未来函数，要求已上市满 min_history_bars）。"""
    valid_hist = close.notna().cumsum() >= min_history_bars
    roll_qv = quote_vol.fillna(0.0).rolling(lookback_bars, min_periods=max(1, lookback_bars // 2)).sum()
    roll_qv = roll_qv.where(valid_hist & close.notna())
    if exclude_symbols:
        for sym in exclude_symbols:
            if sym in roll_qv.columns:
                roll_qv[sym] = np.nan
    ranks = roll_qv.rank(axis=1, ascending=False, method="first")
    return ranks <= top_n


def compute_equity_metrics(
    bar_returns: pd.Series,
    trades_count: int,
    utilization: float,
    eval_start: pd.Timestamp = EVAL_START,
) -> dict[str, float]:
    """统一口径绩效指标（按单利净值曲线 + 日度收益计算 Sharpe / MDD / PF / 分年）。"""
    s = bar_returns.loc[bar_returns.index >= eval_start].fillna(0.0)
    if s.empty:
        return {}

    daily = s.resample("1D").sum()
    n_days = max(1, len(daily))

    # 单利曲线（与项目其他报告一致，便于直接对比）
    eq = 1.0 + daily.cumsum()
    peak = eq.cummax()
    dd = eq - peak
    mdd = float(dd.min())  # negative

    total_ret = float(daily.sum())
    ann_ret = total_ret * (365.0 / n_days)
    std_d = float(daily.std(ddof=1)) if n_days > 1 else 0.0
    sharpe = (float(daily.mean()) / std_d * np.sqrt(365.0)) if std_d > 1e-12 else 0.0
    calmar = (ann_ret / abs(mdd)) if abs(mdd) > 1e-9 else 0.0

    pos_d = float(daily[daily > 0].sum())
    neg_d = float(-daily[daily < 0].sum())
    daily_pf = (pos_d / neg_d) if neg_d > 1e-12 else 99.0

    d25 = daily.loc[daily.index < SPLIT_2026]
    d26 = daily.loc[daily.index >= SPLIT_2026]
    ret_2025 = float(d25.sum()) if len(d25) else 0.0
    ret_2026 = float(d26.sum()) if len(d26) else 0.0

    def _pf(x: pd.Series) -> float:
        p = float(x[x > 0].sum())
        n = float(-x[x < 0].sum())
        return (p / n) if n > 1e-12 else 99.0

    return {
        "days": float(n_days),
        "total_ret": total_ret,
        "ann_ret": ann_ret,
        "mdd": mdd,
        "sharpe": sharpe,
        "calmar": calmar,
        "daily_pf": daily_pf,
        "ret_2025": ret_2025,
        "ret_2026": ret_2026,
        "pf_2025": _pf(d25),
        "pf_2026": _pf(d26),
        "trades_per_day": trades_count / n_days,
        "utilization": utilization,
    }
