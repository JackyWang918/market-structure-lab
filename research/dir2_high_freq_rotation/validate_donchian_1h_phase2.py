"""1h 顺势放量通道突破（Donchian_Trend）Phase 2 深度证伪与组合协同审计脚本。

严格零未来函数，修复 Phase 1 未计盘中浮亏的盲区，升级为逐小时真实 Mark-to-Market（MTM）净值与回撤口径。
审计维度：
  1. Phase 1 复现 vs 真实小时 MTM 回撤 & 多档手续费/止损滑点压测（含 Ex-Top5% 右尾依赖度 & 多空拆解）
  2. 因子消融（4h 趋势 / 放量 / Taker Buy Ratio / 移动止损）与 36 组参数高原检验
  3. 波动率排雷门控（ETH DVOL 双排雷 / ETH RV7<P70 / 单币本地 RV7<P70 / 反向高波过滤 / BTC 宏观共振）
  4. 防拥挤测试（单边槽位上限、同小时开仓上限）与四大牛熊阶段 / 极端连损解剖
  5. 实盘币种隔离（剔 ETH/BTC/SOL/ZEC 及 Rank 15~45）与现有三大策略（eth_pulse / h3b / cs_mom）正交性与组合增量验证

用法：
    uv run python research/dir2_high_freq_rotation/validate_donchian_1h_phase2.py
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
import sys

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "research" / "dir2_high_freq_rotation"))
sys.path.insert(0, str(PROJECT_ROOT / "research" / "dir4_volatility"))

from common import (
    EVAL_START,
    SPLIT_2026,
    UniversePanel,
    compute_equity_metrics,
    load_universe_1h,
    resample_panel,
)
from deep_dive_dir2 import REGIMES, simulate_detailed
from eth_pulse_live.config import NORMAL_QUANTITY
from eth_pulse_live.strategy import ActivePosition, evaluate_hour
from zec_replay.data import Candle

ETH_5Y_DB = PROJECT_ROOT / "data" / "ETHUSDT_5y_dvol_audit.sqlite3"
RV7_HOURS = 168
LOOKBACK_DAYS = 60
ANN_FACTOR = math.sqrt(8760.0) * 100.0


@dataclass
class OpenPos:
    sym_idx: int
    side: int
    entry_price: float
    stop_price: float
    tp_price: float | None
    trail_dist: float | None
    peak_price: float
    entry_i: int
    max_hold: int
    weight: float
    funding_accum: float = 0.0
    entry_fee: float = 0.0


@dataclass
class TradeLog:
    entry_i: int
    exit_i: int
    sym_idx: int
    side: int
    gross_ret: float
    funding_ret: float
    fee_ret: float
    net_ret: float
    weight: float
    exit_reason: str  # "STOP" | "TRAIL" | "TP" | "TIMEOUT"


@dataclass
class SimResult:
    metrics_mtm: dict[str, float]
    metrics_realized: dict[str, float]
    hourly_mtm_ret: pd.Series
    daily_mtm_ret: pd.Series
    trades: list[TradeLog]
    intrabar_mdd: float
    max_consec_losses: int
    max_underwater_days: int
    worst_1h_mtm: float
    worst_1d_mtm: float
    worst_7d_mtm: float
    max_stops_1h: int
    max_stops_24h: int
    long_net: float
    short_net: float
    total_fee: float
    total_funding: float
    ex_top5_net: float
    ex_top5_pf: float
    trade_pf: float
    win_rate: float
    in_mkt_pct: float
    utilization: float
    regime_rets: dict[str, float]


def _atr14(h: pd.DataFrame, l: pd.DataFrame, c: pd.DataFrame) -> pd.DataFrame:
    pc = c.shift(1)
    tr = np.fmax(
        (h - l).to_numpy(),
        np.fmax((h - pc).abs().to_numpy(), (l - pc).abs().to_numpy()),
    )
    return pd.DataFrame(tr, index=c.index, columns=c.columns).rolling(14, min_periods=14).mean()


def _build_pit_rank_mask(
    quote_vol: pd.DataFrame,
    close: pd.DataFrame,
    rank_min: int = 1,
    rank_max: int = 30,
    lookback_bars: int = 30 * 24,
    min_history_bars: int = 30 * 24,
    exclude_symbols: set[str] | None = None,
) -> pd.DataFrame:
    valid_hist = close.notna().cumsum() >= min_history_bars
    roll_qv = quote_vol.fillna(0.0).rolling(lookback_bars, min_periods=max(1, lookback_bars // 2)).sum()
    roll_qv = roll_qv.where(valid_hist & close.notna())
    if exclude_symbols:
        for sym in exclude_symbols:
            if sym in roll_qv.columns:
                roll_qv[sym] = np.nan
    ranks = roll_qv.rank(axis=1, ascending=False, method="first")
    return (ranks >= rank_min) & (ranks <= rank_max)


def load_eth_dvol_features(idx: pd.DatetimeIndex) -> pd.DataFrame:
    """从 ETHUSDT_5y_dvol_audit.sqlite3 加载严格因果的 ETH DVOL、RV7 及 60d 分位，对齐至 1h 索引。"""
    with closing(sqlite3.connect(ETH_5Y_DB, timeout=30)) as db:
        df_k = pd.read_sql_query(
            "SELECT open_time_ms, close FROM klines_1h ORDER BY open_time_ms", db
        )
        df_d = pd.read_sql_query(
            "SELECT open_time_ms, close AS dvol FROM dvol_1h ORDER BY open_time_ms", db
        )
    df_k["dt"] = pd.to_datetime(df_k["open_time_ms"], unit="ms", utc=True)
    df_d["dt"] = pd.to_datetime(df_d["open_time_ms"], unit="ms", utc=True)
    m = pd.merge(df_k[["dt", "close"]], df_d[["dt", "dvol"]], on="dt", how="left").set_index("dt").sort_index()
    lr = np.log(m["close"] / m["close"].shift(1))
    m["rv7"] = lr.rolling(RV7_HOURS, min_periods=RV7_HOURS).std(ddof=0) * ANN_FACTOR

    # 60d rolling percentile strictly causal (uses daily values at 24h steps like eth_pulse_live)
    win = LOOKBACK_DAYS * 24
    m["dvol_p75"] = m["dvol"].rolling(win, min_periods=20 * 24).quantile(0.75)
    m["dvol_p60"] = m["dvol"].rolling(win, min_periods=20 * 24).quantile(0.60)
    m["rv7_p70"] = m["rv7"].rolling(win, min_periods=20 * 24).quantile(0.70)
    m["rv7_p80"] = m["rv7"].rolling(win, min_periods=20 * 24).quantile(0.80)
    m["dual_ok"] = (m["dvol"] < m["dvol_p75"]) & (m["dvol"] >= m["rv7"])
    m["rv7_ok"] = m["rv7"] < m["rv7_p70"]
    return m.reindex(idx)


def precompute_panel_cache(p1: UniversePanel, p4: UniversePanel) -> dict[str, object]:
    """预计算公共特征矩阵，加速网格回测。"""
    c1, h1, l1, o1 = p1.close, p1.high, p1.low, p1.open
    qv1, tb1, fr1 = p1.quote_vol, p1.taker_buy_qvol, p1.funding

    ema60_4h = p4.close.ewm(span=60, adjust=False).mean()
    trend_4h = (p4.close > ema60_4h).astype(float) - (p4.close < ema60_4h).astype(float)
    trend_4h_avail = trend_4h.shift(1).reindex(c1.index, method="ffill").fillna(0.0)

    atr = _atr14(h1, l1, c1)
    qv_ma24 = qv1.rolling(24, min_periods=12).mean().shift(1)
    tb_ratio = tb1 / qv1.replace(0.0, np.nan)

    # Per-coin causal RV7 and 60d P70 / P80
    lr = np.log(c1 / c1.shift(1))
    coin_rv7 = lr.rolling(RV7_HOURS, min_periods=RV7_HOURS).std(ddof=0) * ANN_FACTOR
    coin_rv7_p70 = coin_rv7.rolling(LOOKBACK_DAYS * 24, min_periods=20 * 24).quantile(0.70)
    coin_rv7_p80 = coin_rv7.rolling(LOOKBACK_DAYS * 24, min_periods=20 * 24).quantile(0.80)

    btc_col = c1.columns.get_loc("BTCUSDT") if "BTCUSDT" in c1.columns else -1
    btc_t4 = trend_4h_avail["BTCUSDT"].to_numpy(dtype=float) if btc_col >= 0 else np.zeros(len(c1))

    eth_feat = load_eth_dvol_features(c1.index)

    return {
        "idx": c1.index,
        "symbols": list(c1.columns),
        "o": o1.to_numpy(dtype=float),
        "h": h1.to_numpy(dtype=float),
        "l": l1.to_numpy(dtype=float),
        "c": c1.to_numpy(dtype=float),
        "qv": qv1.to_numpy(dtype=float),
        "qvm": qv_ma24.to_numpy(dtype=float),
        "tbr": tb_ratio.to_numpy(dtype=float),
        "fr": fr1.to_numpy(dtype=float),
        "atr": atr.to_numpy(dtype=float),
        "t4": trend_4h_avail.to_numpy(dtype=float),
        "btc_t4": btc_t4,
        "coin_rv7_ok70": (coin_rv7 < coin_rv7_p70).fillna(True).to_numpy(dtype=bool),
        "coin_rv7_ok80": (coin_rv7 < coin_rv7_p80).fillna(True).to_numpy(dtype=bool),
        "eth_dual_ok": eth_feat["dual_ok"].fillna(True).to_numpy(dtype=bool),
        "eth_rv7_ok": eth_feat["rv7_ok"].fillna(True).to_numpy(dtype=bool),
        "eth_dvol_gt_p75": (eth_feat["dvol"] >= eth_feat["dvol_p75"]).fillna(False).to_numpy(dtype=bool),
        "c_df": c1,
        "h_df": h1,
        "l_df": l1,
        "qv_df": qv1,
        "mask_cache": {},
        "donch_cache": {},
    }


def simulate_donchian_1h(
    cache: dict[str, object],
    *,
    donchian_len: int = 20,
    vol_mult: float = 1.5,
    tbr_delta: float = 0.06,      # long >= 0.50 + tbr_delta, short <= 0.50 - tbr_delta
    use_4h_trend: bool = True,
    rank_min: int = 1,
    rank_max: int = 30,
    exclude_symbols: tuple[str, ...] = (),
    max_slots: int = 6,
    max_per_side: int = 3,
    same_bar_max_entries: int = 6,
    slot_weight: float = 0.20,
    fee_one_way: float = 0.0007,
    sl_slippage: float = 0.0,     # extra slippage applied ONLY on STOP / TRAIL exits
    sl_atr: float = 2.0,
    trail_atr: float | None = 3.5,
    fixed_tp_atr: float | None = None,
    max_hold: int = 72,
    vol_gate: str = "none",       # none | eth_dvol_dual | eth_rv7_p70 | coin_rv7_p70 | coin_rv7_p80 | btc_trend | eth_dvol_dual+btc_trend
) -> SimResult:
    idx: pd.DatetimeIndex = cache["idx"]  # type: ignore[assignment]
    o_arr: np.ndarray = cache["o"]  # type: ignore[assignment]
    h_arr: np.ndarray = cache["h"]  # type: ignore[assignment]
    l_arr: np.ndarray = cache["l"]  # type: ignore[assignment]
    c_arr: np.ndarray = cache["c"]  # type: ignore[assignment]
    qv_arr: np.ndarray = cache["qv"]  # type: ignore[assignment]
    qvm_arr: np.ndarray = cache["qvm"]  # type: ignore[assignment]
    tbr_arr: np.ndarray = cache["tbr"]  # type: ignore[assignment]
    fr_arr: np.ndarray = cache["fr"]  # type: ignore[assignment]
    atr_arr: np.ndarray = cache["atr"]  # type: ignore[assignment]
    t4_arr: np.ndarray = cache["t4"]  # type: ignore[assignment]
    btc_t4: np.ndarray = cache["btc_t4"]  # type: ignore[assignment]

    mask_key = (rank_min, rank_max, exclude_symbols)
    mask_cache: dict = cache["mask_cache"]  # type: ignore[assignment]
    if mask_key not in mask_cache:
        mask_cache[mask_key] = _build_pit_rank_mask(
            cache["qv_df"],  # type: ignore[arg-type]
            cache["c_df"],  # type: ignore[arg-type]
            rank_min=rank_min,
            rank_max=rank_max,
            exclude_symbols=set(exclude_symbols) if exclude_symbols else None,
        ).to_numpy(dtype=bool)
    mask_arr: np.ndarray = mask_cache[mask_key]

    donch_cache: dict = cache["donch_cache"]  # type: ignore[assignment]
    if donchian_len not in donch_cache:
        h_df: pd.DataFrame = cache["h_df"]  # type: ignore[assignment]
        l_df: pd.DataFrame = cache["l_df"]  # type: ignore[assignment]
        hi_d = h_df.rolling(donchian_len, min_periods=donchian_len).max().shift(1).to_numpy(dtype=float)
        lo_d = l_df.rolling(donchian_len, min_periods=donchian_len).min().shift(1).to_numpy(dtype=float)
        donch_cache[donchian_len] = (hi_d, lo_d)
    hi_d, lo_d = donch_cache[donchian_len]

    vol_ok = (qv_arr >= vol_mult * qvm_arr) if vol_mult > 0 else np.ones_like(mask_arr)
    tbr_long = (tbr_arr >= 0.50 + tbr_delta) if tbr_delta > 0 else np.ones_like(mask_arr)
    tbr_short = (tbr_arr <= 0.50 - tbr_delta) if tbr_delta > 0 else np.ones_like(mask_arr)
    t4_long = (t4_arr > 0) if use_4h_trend else np.ones_like(mask_arr)
    t4_short = (t4_arr < 0) if use_4h_trend else np.ones_like(mask_arr)

    long_cond = mask_arr & vol_ok & t4_long & (c_arr > hi_d) & tbr_long
    short_cond = mask_arr & vol_ok & t4_short & (c_arr < lo_d) & tbr_short

    if vol_gate == "eth_dvol_dual":
        gate = cache["eth_dual_ok"][:, None]  # type: ignore[index]
        long_cond &= gate
        short_cond &= gate
    elif vol_gate == "eth_rv7_p70":
        gate = cache["eth_rv7_ok"][:, None]  # type: ignore[index]
        long_cond &= gate
        short_cond &= gate
    elif vol_gate == "coin_rv7_p70":
        gate = cache["coin_rv7_ok70"]  # type: ignore[assignment]
        long_cond &= gate
        short_cond &= gate
    elif vol_gate == "coin_rv7_p80":
        gate = cache["coin_rv7_ok80"]  # type: ignore[assignment]
        long_cond &= gate
        short_cond &= gate
    elif vol_gate == "btc_trend":
        long_cond &= (btc_t4 > 0)[:, None]
        short_cond &= (btc_t4 < 0)[:, None]
    elif vol_gate == "eth_dvol_dual+btc_trend":
        gate = cache["eth_dual_ok"][:, None]  # type: ignore[index]
        long_cond &= gate & (btc_t4 > 0)[:, None]
        short_cond &= gate & (btc_t4 < 0)[:, None]

    sig = np.zeros(c_arr.shape, dtype=np.int8)
    sig[long_cond] = 1
    sig[short_cond] = -1
    score = np.where(qvm_arr > 0, qv_arr / np.maximum(qvm_arr, 1.0), 0.0)

    n_bars = c_arr.shape[0]
    eval_start_i = max(120, int(np.searchsorted(idx, EVAL_START)))

    positions: dict[int, OpenPos] = {}
    trades: list[TradeLog] = []

    realized_cash = 0.0
    prev_mtm_eq = 1.0
    peak_mtm_eq = 1.0
    intrabar_mdd = 0.0

    hour_realized_pnl = np.zeros(n_bars, dtype=float)
    hour_mtm_ret = np.zeros(n_bars, dtype=float)
    hour_exp = np.zeros(n_bars, dtype=float)
    stops_per_bar = np.zeros(n_bars, dtype=int)

    for i in range(eval_start_i, n_bars):
        # 1. Entries at bar i open from signal at bar i-1 close
        prev_sig = sig[i - 1]
        fired = np.flatnonzero(prev_sig != 0)
        opened_this_bar = 0
        if len(fired) > 0:
            order = fired[np.argsort(score[i - 1, fired])[::-1]]
            for s in order:
                if opened_this_bar >= same_bar_max_entries:
                    break
                si = int(s)
                if si in positions:
                    continue
                if len(positions) >= max_slots:
                    break
                sd = int(prev_sig[si])
                if sum(1 for p in positions.values() if p.side == sd) >= max_per_side:
                    continue
                ep = o_arr[i, si]
                at = atr_arr[i - 1, si]
                if not (np.isfinite(ep) and ep > 0 and np.isfinite(at) and at > 0):
                    continue
                sp = ep - sl_atr * at if sd == 1 else ep + sl_atr * at
                tp = (
                    (ep + fixed_tp_atr * at if sd == 1 else ep - fixed_tp_atr * at)
                    if fixed_tp_atr is not None
                    else None
                )
                trd = (trail_atr * at) if trail_atr is not None else None
                entry_fee = fee_one_way
                realized_cash -= entry_fee * slot_weight
                positions[si] = OpenPos(
                    sym_idx=si,
                    side=sd,
                    entry_price=ep,
                    stop_price=sp,
                    tp_price=tp,
                    trail_dist=trd,
                    peak_price=ep,
                    entry_i=i,
                    max_hold=max_hold,
                    weight=slot_weight,
                    entry_fee=entry_fee,
                )
                opened_this_bar += 1

        hour_exp[i] = sum(p.weight for p in positions.values())

        # Estimate worst intrabar MTM before exits finalize (conservative: low for long / high for short, capped at stop)
        worst_unr = 0.0
        for si, pos in positions.items():
            hi, lo = h_arr[i, si], l_arr[i, si]
            if not (np.isfinite(hi) and np.isfinite(lo)):
                continue
            if pos.side == 1:
                w_px = max(lo, pos.stop_price * (1.0 - sl_slippage))
                worst_unr += ((w_px - pos.entry_price) / pos.entry_price + pos.funding_accum) * pos.weight
            else:
                w_px = min(hi, pos.stop_price * (1.0 + sl_slippage))
                worst_unr += ((pos.entry_price - w_px) / pos.entry_price + pos.funding_accum) * pos.weight
        worst_eq = 1.0 + realized_cash + worst_unr
        intrabar_mdd = min(intrabar_mdd, worst_eq - peak_mtm_eq)

        # 2. Check exits on bar i (conservative: stop checked before TP / trailing update)
        to_close: list[tuple[int, float, str]] = []
        for si, pos in positions.items():
            hi = h_arr[i, si]
            lo = l_arr[i, si]
            cl = c_arr[i, si]
            if not (np.isfinite(hi) and np.isfinite(lo) and np.isfinite(cl)):
                continue

            pos.funding_accum += -pos.side * fr_arr[i, si]
            is_trailed = (pos.side == 1 and pos.stop_price > pos.entry_price) or (
                pos.side == -1 and pos.stop_price < pos.entry_price
            )

            if pos.side == 1:
                if lo <= pos.stop_price:
                    exit_px = pos.stop_price * (1.0 - sl_slippage)
                    reason = "TRAIL" if is_trailed else "STOP"
                    to_close.append((si, exit_px, reason))
                    continue
                if pos.tp_price is not None and hi >= pos.tp_price:
                    to_close.append((si, pos.tp_price, "TP"))
                    continue
                if pos.trail_dist is not None and hi > pos.peak_price:
                    pos.peak_price = hi
                    pos.stop_price = max(pos.stop_price, pos.peak_price - pos.trail_dist)
            else:
                if hi >= pos.stop_price:
                    exit_px = pos.stop_price * (1.0 + sl_slippage)
                    reason = "TRAIL" if is_trailed else "STOP"
                    to_close.append((si, exit_px, reason))
                    continue
                if pos.tp_price is not None and lo <= pos.tp_price:
                    to_close.append((si, pos.tp_price, "TP"))
                    continue
                if pos.trail_dist is not None and lo < pos.peak_price:
                    pos.peak_price = lo
                    pos.stop_price = min(pos.stop_price, pos.peak_price + pos.trail_dist)

            if (i - pos.entry_i + 1) >= pos.max_hold:
                to_close.append((si, cl, "TIMEOUT"))

        for si, exit_px, reason in to_close:
            pos = positions.pop(si)
            gross = pos.side * (exit_px - pos.entry_price) / pos.entry_price
            exit_fee = fee_one_way
            realized_cash += (gross + pos.funding_accum - exit_fee) * pos.weight
            net_u = gross + pos.funding_accum - pos.entry_fee - exit_fee
            hour_realized_pnl[i] += net_u * pos.weight
            if reason == "STOP":
                stops_per_bar[i] += 1
            trades.append(
                TradeLog(
                    entry_i=pos.entry_i,
                    exit_i=i,
                    sym_idx=si,
                    side=pos.side,
                    gross_ret=gross,
                    funding_ret=pos.funding_accum,
                    fee_ret=pos.entry_fee + exit_fee,
                    net_ret=net_u,
                    weight=pos.weight,
                    exit_reason=reason,
                )
            )

        # 3. Hourly close MTM equity
        cur_unr = 0.0
        for si, pos in positions.items():
            cl = c_arr[i, si]
            if np.isfinite(cl):
                cur_unr += (pos.side * (cl - pos.entry_price) / pos.entry_price + pos.funding_accum) * pos.weight
        cur_mtm_eq = 1.0 + realized_cash + cur_unr
        hour_mtm_ret[i] = cur_mtm_eq - prev_mtm_eq
        prev_mtm_eq = cur_mtm_eq
        if cur_mtm_eq > peak_mtm_eq:
            peak_mtm_eq = cur_mtm_eq

    mtm_s = pd.Series(hour_mtm_ret, index=idx)
    real_s = pd.Series(hour_realized_pnl, index=idx)
    ev_exp = hour_exp[eval_start_i:]
    util = float(ev_exp.mean()) if len(ev_exp) else 0.0
    in_mkt = float((ev_exp > 0).mean()) if len(ev_exp) else 0.0

    m_mtm = compute_equity_metrics(mtm_s, trades_count=len(trades), utilization=util)
    m_real = compute_equity_metrics(real_s, trades_count=len(trades), utilization=util)

    # Exact hourly MTM MDD (not just daily resampled!)
    ev_mtm = mtm_s.loc[mtm_s.index >= EVAL_START]
    eq_h = 1.0 + ev_mtm.cumsum()
    dd_h = eq_h - eq_h.cummax()
    m_mtm["mdd_hourly"] = float(dd_h.min())
    daily_mtm = ev_mtm.resample("1D").sum()

    # Underwater duration (days)
    eq_d = 1.0 + daily_mtm.cumsum()
    pk_d = eq_d.cummax()
    uw_run = 0
    max_uw = 0
    for val in (eq_d < pk_d - 1e-12):
        if val:
            uw_run += 1
            max_uw = max(max_uw, uw_run)
        else:
            uw_run = 0

    # Consecutive losing trades
    cur_l = 0
    max_l = 0
    for t in trades:
        if t.net_ret <= 0:
            cur_l += 1
            max_l = max(max_l, cur_l)
        else:
            cur_l = 0

    # Trade stats & Ex-Top5%
    w_rets = np.array([t.net_ret * t.weight for t in trades], dtype=float)
    if len(w_rets) > 0:
        wr = float((w_rets > 0).mean())
        ps = float(w_rets[w_rets > 0].sum())
        ns = float(-w_rets[w_rets < 0].sum())
        t_pf = (ps / ns) if ns > 1e-12 else 99.0
        k_drop = max(1, int(math.ceil(len(w_rets) * 0.05)))
        sorted_r = np.sort(w_rets)
        rem = sorted_r[:-k_drop] if k_drop < len(sorted_r) else np.array([])
        ex5_net = float(rem.sum()) if len(rem) else 0.0
        ps5 = float(rem[rem > 0].sum()) if len(rem) else 0.0
        ns5 = float(-rem[rem < 0].sum()) if len(rem) else 0.0
        ex5_pf = (ps5 / ns5) if ns5 > 1e-12 else 0.0
    else:
        wr = t_pf = ex5_net = ex5_pf = 0.0

    long_net = sum(t.net_ret * t.weight for t in trades if t.side == 1)
    short_net = sum(t.net_ret * t.weight for t in trades if t.side == -1)
    total_fee = sum(t.fee_ret * t.weight for t in trades)
    total_funding = sum(t.funding_ret * t.weight for t in trades)

    ev_stops = pd.Series(stops_per_bar, index=idx).loc[idx >= EVAL_START]
    max_s1 = int(ev_stops.max()) if len(ev_stops) else 0
    max_s24 = int(ev_stops.rolling(24).sum().max()) if len(ev_stops) >= 24 else max_s1

    reg_rets = {}
    for rname, rs, re in REGIMES:
        sub = daily_mtm.loc[(daily_mtm.index >= rs) & (daily_mtm.index < re)]
        reg_rets[rname] = float(sub.sum())

    return SimResult(
        metrics_mtm=m_mtm,
        metrics_realized=m_real,
        hourly_mtm_ret=ev_mtm,
        daily_mtm_ret=daily_mtm,
        trades=trades,
        intrabar_mdd=intrabar_mdd,
        max_consec_losses=max_l,
        max_underwater_days=max_uw,
        worst_1h_mtm=float(ev_mtm.min()) if len(ev_mtm) else 0.0,
        worst_1d_mtm=float(daily_mtm.min()) if len(daily_mtm) else 0.0,
        worst_7d_mtm=float(daily_mtm.rolling(7).sum().min()) if len(daily_mtm) >= 7 else 0.0,
        max_stops_1h=max_s1,
        max_stops_24h=max_s24,
        long_net=long_net,
        short_net=short_net,
        total_fee=total_fee,
        total_funding=total_funding,
        ex_top5_net=ex5_net,
        ex_top5_pf=ex5_pf,
        trade_pf=t_pf,
        win_rate=wr,
        in_mkt_pct=in_mkt,
        utilization=util,
        regime_rets=reg_rets,
    )


def simulate_eth_pulse_daily_2y() -> pd.Series:
    """从 ETHUSDT_5y_dvol_audit.sqlite3 计算 2024-12 ~ 2026-12 现行实盘主线（COMBO_B2+F2+DVOL双排雷）日收益。"""
    with closing(sqlite3.connect(ETH_5Y_DB, timeout=30)) as db:
        h1_rows = db.execute(
            "SELECT open_time_ms, close_time_ms, open, high, low, close, volume_eth FROM klines_1h ORDER BY open_time_ms"
        ).fetchall()
        pulse_rows = db.execute(
            "SELECT open_time_ms, bar_count, max_up_body, max_down_body, max_range FROM pulse_1h"
        ).fetchall()
        dvol_rows = db.execute("SELECT open_time_ms, close FROM dvol_1h ORDER BY open_time_ms").fetchall()

    pulse_synth: dict[int, list[dict]] = {}
    for open_ms, bc, mu, md, mr in pulse_rows:
        pulse_synth[open_ms] = (
            []
            if bc <= 0
            else [
                {"open": 1.0, "close": 1.0 + mu, "high": 1.0 + mr, "low": 1.0},
                {"open": 1.0, "close": 1.0 - md, "high": 1.0, "low": 1.0},
            ]
        )
    dvol_map = dict(dvol_rows)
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

    # Precompute causal DVOL/RV7 features
    ts_list = [r[0] for r in h1_rows]
    cl_s = pd.Series([r[5] for r in h1_rows], index=ts_list)
    dv_s = pd.Series([dvol_map.get(t, np.nan) for t in ts_list], index=ts_list)
    rv7_s = np.log(cl_s / cl_s.shift(1)).rolling(RV7_HOURS).std(ddof=0) * ANN_FACTOR
    p75_s = dv_s.rolling(LOOKBACK_DAYS * 24, min_periods=20 * 24).quantile(0.75)
    rv7_p70_s = rv7_s.rolling(LOOKBACK_DAYS * 24, min_periods=20 * 24).quantile(0.70)
    dual_ok_map = ((dv_s < p75_s) & (dv_s >= rv7_s)).to_dict()
    rv7_ok_map = (rv7_s < rv7_p70_s).to_dict()

    start_ms = int(EVAL_START.timestamp() * 1000)
    # Use 1,000 U base notional / 1x normalized return
    active: ActivePosition | None = None
    daily_pnl: dict[int, float] = defaultdict(float)

    for i in range(60, len(h1_rows)):
        open_ms = h1_rows[i][0]
        if open_ms < start_ms - 60 * 86_400_000:
            continue
        if open_ms < start_ms:
            continue
        cur_m1 = pulse_synth.get(open_ms, [])
        day = open_ms // 86_400_000

        if active is not None and active.disaster_stop_price is not None:
            hit = (active.side == "LONG" and h1_rows[i][4] <= active.disaster_stop_price) or (
                active.side == "SHORT" and h1_rows[i][3] >= active.disaster_stop_price
            )
            if hit:
                mult = float(active.quantity) / float(NORMAL_QUANTITY)
                ep, xp = active.entry_price, active.disaster_stop_price
                raw = ((xp - ep) / ep if active.side == "LONG" else (ep - xp) / ep) * mult
                daily_pnl[day] += raw - 0.0010 * mult
                active = None
                continue

        decision = evaluate_hour(candles[: i + 1], cur_m1, active_position=active)
        close_px = candles[i].close
        if decision.action in ("CLOSE", "FLIP_LONG", "FLIP_SHORT") and active is not None:
            mult = float(active.quantity) / float(NORMAL_QUANTITY)
            ep = active.entry_price
            raw = ((close_px - ep) / ep if active.side == "LONG" else (ep - close_px) / ep) * mult
            daily_pnl[day] += raw - 0.0010 * mult
            active = None

        if decision.action in ("OPEN_LONG", "OPEN_SHORT", "FLIP_LONG", "FLIP_SHORT"):
            dv = dvol_map.get(open_ms)
            allow = bool(dual_ok_map.get(open_ms, True)) if (dv is not None and not np.isnan(dv)) else bool(rv7_ok_map.get(open_ms, True))
            if allow:
                side = "LONG" if decision.action.endswith("LONG") else "SHORT"
                oq = decision.open_quantity if decision.open_quantity is not None else Decimal(str(decision.filtered_signal.quantity))
                sp = close_px * 0.97 if side == "LONG" else close_px * 1.03
                active = ActivePosition(
                    side=side,
                    quantity=oq,
                    entry_price=close_px,
                    opened_at=candles[i].open_time,
                    reason=decision.filtered_signal.reason,
                    invalidation=decision.filtered_signal.invalidation,
                    disaster_stop_price=sp,
                )

    d0 = start_ms // 86_400_000
    d1 = h1_rows[-1][0] // 86_400_000
    idx = [pd.Timestamp(d * 86400, unit="s", tz="UTC") for d in range(d0, d1 + 1)]
    return pd.Series([daily_pnl.get(d, 0.0) for d in range(d0, d1 + 1)], index=idx)


def simulate_h3b_daily_2y(p1: UniversePanel, p4: UniversePanel) -> pd.Series:
    """简化复现 H3b（4h 顺 EMA60 + Z>=1.8 回调回归 MA20 + 2*ATR14 硬损，Top 12 币池）日收益，用于相关性对比。"""
    c4, h4, l4, o4, qv4 = p4.close, p4.high, p4.low, p4.open, p4.quote_vol
    ema60 = c4.ewm(span=60, adjust=False).mean()
    ma20 = c4.rolling(20).mean()
    std20 = c4.rolling(20).std()
    z20 = (c4 - ma20) / std20.replace(0.0, np.nan)
    atr = _atr14(h4, l4, c4)
    mask = _build_pit_rank_mask(qv4, c4, 1, 12, 30 * 6, 30 * 6, exclude_symbols={"ETHUSDT"})

    c_a, h_a, l_a, o_a = c4.to_numpy(float), h4.to_numpy(float), l4.to_numpy(float), o4.to_numpy(float)
    ma_a, z_a, e_a, atr_a, m_a = ma20.to_numpy(float), z20.to_numpy(float), ema60.to_numpy(float), atr.to_numpy(float), mask.to_numpy(bool)
    sig = np.zeros(c_a.shape, dtype=np.int8)
    sig[m_a & (c_a > e_a) & (z_a <= -1.8)] = 1
    sig[m_a & (c_a < e_a) & (z_a >= 1.8)] = -1

    idx = c4.index
    start_i = max(60, int(np.searchsorted(idx, EVAL_START)))
    pos: dict[int, tuple[int, float, float, float, int]] = {}  # side, ep, sl, tp, ei
    bar_pnl = np.zeros(len(idx), dtype=float)
    for i in range(start_i, len(idx)):
        ps = sig[i - 1]
        fired = np.flatnonzero(ps != 0)
        if len(fired):
            order = fired[np.argsort(np.abs(z_a[i - 1, fired]))[::-1]]
            for s in order:
                si = int(s)
                if si in pos or len(pos) >= 3:
                    continue
                sd = int(ps[si])
                ep, at, tp = o_a[i, si], atr_a[i - 1, si], ma_a[i - 1, si]
                if not (np.isfinite(ep) and ep > 0 and np.isfinite(at) and at > 0 and np.isfinite(tp)):
                    continue
                if (sd == 1 and tp <= ep * 1.003) or (sd == -1 and tp >= ep * 0.997):
                    continue
                sl = ep - 2.0 * at if sd == 1 else ep + 2.0 * at
                pos[si] = (sd, ep, sl, tp, i)
        done = []
        for si, (sd, ep, sl, tp, ei) in pos.items():
            hi, lo, cl = h_a[i, si], l_a[i, si], c_a[i, si]
            if sd == 1:
                if lo <= sl:
                    done.append((si, sl, 0.0012))
                elif hi >= tp:
                    done.append((si, tp, 0.0007))
                elif (i - ei + 1) >= 18:
                    done.append((si, cl, 0.0010))
            else:
                if hi >= sl:
                    done.append((si, sl, 0.0012))
                elif lo <= tp:
                    done.append((si, tp, 0.0007))
                elif (i - ei + 1) >= 18:
                    done.append((si, cl, 0.0010))
        for si, xp, fee in done:
            sd, ep, *_ = pos.pop(si)
            bar_pnl[i] += (sd * (xp - ep) / ep - fee) * (1.0 / 3.0)
    return pd.Series(bar_pnl, index=idx).loc[idx >= EVAL_START].resample("1D").sum()


def fmt_row(label: str, r: SimResult) -> str:
    m = r.metrics_mtm
    return (
        f"{label:38s} | N={len(r.trades):4d} ({m['trades_per_day']:.2f}/d) | "
        f"WR={r.win_rate*100:4.1f}% PF={r.trade_pf:4.2f} | "
        f"2Y={m['total_ret']*100:+6.1f}% | MTM_DD={m['mdd_hourly']*100:+6.1f}% (Intra={r.intrabar_mdd*100:+6.1f}%) | "
        f"SR={m['sharpe']:+5.2f} Cal={m['calmar']:+4.2f} | "
        f"25/26={m['ret_2025']*100:+5.1f}%/{m['ret_2026']*100:+5.1f}% | "
        f"ExT5={r.ex_top5_net*100:+6.1f}%({r.ex_top5_pf:.2f})"
    )


def main() -> None:
    print("加载 2 年全市场 1h 面板并预计算特征...", flush=True)
    p1 = load_universe_1h()
    p4 = resample_panel(p1, "4h")
    p8 = resample_panel(p1, "8h")
    cache = precompute_panel_cache(p1, p4)
    print(f"加载完成：{len(p1.symbols)} 币，{len(p1.close)} 小时（{p1.close.index[0]} ~ {p1.close.index[-1]}）\n", flush=True)

    # =========================================================================
    # PART 1: Phase 1 Reproduction vs True MTM & Slippage Stress Test
    # =========================================================================
    print("=" * 120)
    print("PART 1: Phase 1 复现 vs 真实小时 MTM 回撤 & 滑点压测（基准: Top30, S6/side3, 20h, vol>=1.5x, tbr>=56%, SL=2.0/Trail=3.5 ATR, 72h）")
    print("=" * 120)
    stress_cases = [
        ("1a. 常规成本 0.10% (无额外SL滑点)", 0.0005, 0.0000),
        ("1b. 严苛成本 0.14% (Phase1口径)", 0.0007, 0.0000),
        ("1c. 现实压测 0.14% + 0.10% SL滑点", 0.0007, 0.0010),
        ("1d. 重压测   0.14% + 0.20% SL滑点", 0.0007, 0.0020),
        ("1e. 极限成本 0.20% + 0.10% SL滑点", 0.0010, 0.0010),
        ("1f. 地狱成本 0.20% + 0.20% SL滑点", 0.0010, 0.0020),
        ("1g. 极端滑点 0.30% + 0.20% SL滑点", 0.0015, 0.0020),
    ]
    base_res: SimResult | None = None
    for lbl, fee, slip in stress_cases:
        r = simulate_donchian_1h(cache, fee_one_way=fee, sl_slippage=slip)
        if lbl.startswith("1c."):
            base_res = r
        print(fmt_row(lbl, r))
        if lbl.startswith("1b.") or lbl.startswith("1c."):
            print(
                f"    -> Realized_DD={r.metrics_realized['mdd']*100:+.1f}% vs Hourly_MTM_DD={r.metrics_mtm['mdd_hourly']*100:+.1f}% vs Intrabar_DD={r.intrabar_mdd*100:+.1f}% | "
                f"Long={r.long_net*100:+.1f}% Short={r.short_net*100:+.1f}% | Fee={-r.total_fee*100:+.1f}% Fund={r.total_funding*100:+.1f}% | "
                f"MaxLossStreak={r.max_consec_losses} MaxUW={r.max_underwater_days}d | Worst 1h/1d/7d={r.worst_1h_mtm*100:+.1f}%/{r.worst_1d_mtm*100:+.1f}%/{r.worst_7d_mtm*100:+.1f}% | "
                f"MaxStops(1h/24h)={r.max_stops_1h}/{r.max_stops_24h}"
            )
            print("    -> 牛熊四阶段:", " | ".join(f"{k}:{v*100:+.1f}%" for k, v in r.regime_rets.items()))

    # =========================================================================
    # PART 2: Feature Ablation & 36-Combo Parameter Plateau (at 0.14% + 0.10% SL slip)
    # =========================================================================
    print("\n" + "=" * 120)
    print("PART 2: 核心组件消融 & 36 组参数高原检验（统一口径: 双边 0.14% + 0.10% SL滑点）")
    print("=" * 120)
    ablations = [
        ("基准完整版 (4hEMA60 + Vol1.5 + TBR56)", dict()),
        ("消融1: 去掉 4h EMA60 趋势过滤", dict(use_4h_trend=False)),
        ("消融2: 去掉 1.5x 放量过滤", dict(vol_mult=0.0)),
        ("消融3: 去掉 TakerBuy>=56% 过滤", dict(tbr_delta=0.0)),
        ("消融4: 仅裸 20h 突破 (全去掉过滤)", dict(use_4h_trend=False, vol_mult=0.0, tbr_delta=0.0)),
        ("消融5: 改固定止盈 TP=3.5 ATR (关移动)", dict(trail_atr=None, fixed_tp_atr=3.5)),
        ("消融6: 改固定止盈 TP=5.0 ATR (关移动)", dict(trail_atr=None, fixed_tp_atr=5.0)),
    ]
    for lbl, kw in ablations:
        r = simulate_donchian_1h(cache, fee_one_way=0.0007, sl_slippage=0.0010, **kw)
        print(fmt_row(lbl, r))

    print("\n--- 36 组参数高原 (donchian_len × vol_mult × trail_atr, 0.14% + 0.10% SL滑点) ---")
    grid_rows = []
    for dlen in (12, 20, 30, 48):
        for vmul in (1.2, 1.5, 2.0):
            for tratr in (2.5, 3.5, 4.5):
                r = simulate_donchian_1h(
                    cache,
                    donchian_len=dlen,
                    vol_mult=vmul,
                    trail_atr=tratr,
                    fee_one_way=0.0007,
                    sl_slippage=0.0010,
                )
                m = r.metrics_mtm
                grid_rows.append((dlen, vmul, tratr, len(r.trades), r.trade_pf, m["total_ret"], m["mdd_hourly"], m["sharpe"], m["ret_2025"], m["ret_2026"]))
    n_pos = sum(1 for x in grid_rows if x[5] > 0)
    n_both = sum(1 for x in grid_rows if x[8] > 0 and x[9] > 0)
    med_ret = float(np.median([x[5] for x in grid_rows]))
    med_sr = float(np.median([x[7] for x in grid_rows]))
    med_dd = float(np.median([x[6] for x in grid_rows]))
    print(
        f"高原汇总 (36组): 2年正收益={n_pos}/36 ({n_pos/36*100:.0f}%) | 双年全正={n_both}/36 ({n_both/36*100:.0f}%) | "
        f"中位2年={med_ret*100:+.1f}% | 中位MTM_DD={med_dd*100:+.1f}% | 中位Sharpe={med_sr:+.2f}"
    )
    top_g = sorted(grid_rows, key=lambda x: x[7], reverse=True)
    print("  Top 8 (按 Sharpe):")
    for x in top_g[:8]:
        print(f"    len={x[0]:2d} vol={x[1]:.1f} trail={x[2]:.1f} | N={x[3]:4d} PF={x[4]:.2f} | 2Y={x[5]*100:+6.1f}% DD={x[6]*100:+6.1f}% SR={x[7]:+.2f} | 25/26={x[8]*100:+5.1f}%/{x[9]*100:+5.1f}%")
    print("  Bottom 5 (按 Sharpe):")
    for x in top_g[-5:]:
        print(f"    len={x[0]:2d} vol={x[1]:.1f} trail={x[2]:.1f} | N={x[3]:4d} PF={x[4]:.2f} | 2Y={x[5]*100:+6.1f}% DD={x[6]*100:+6.1f}% SR={x[7]:+.2f} | 25/26={x[8]*100:+5.1f}%/{x[9]*100:+5.1f}%")

    # =========================================================================
    # PART 3: Volatility Gate & Crowding Control Tests
    # =========================================================================
    print("\n" + "=" * 120)
    print("PART 3: 波动率排雷门控 & 防拥挤控制（统一口径: 双边 0.14% + 0.10% SL滑点）")
    print("=" * 120)
    gate_cases = [
        ("G0. 无波动率门控 (基准)", dict(vol_gate="none")),
        ("G1. ETH DVOL 双排雷 (DVOL<P75 & >=RV7)", dict(vol_gate="eth_dvol_dual")),
        ("G2. ETH 本地 RV7 < 60d P70", dict(vol_gate="eth_rv7_p70")),
        ("G3. 单币本地 RV7 < 60d P70", dict(vol_gate="coin_rv7_p70")),
        ("G4. 单币本地 RV7 < 60d P80", dict(vol_gate="coin_rv7_p80")),
        ("G5. BTC 4h EMA60 宏观同向过滤", dict(vol_gate="btc_trend")),
        ("G6. ETH DVOL双排雷 + BTC 4h同向", dict(vol_gate="eth_dvol_dual+btc_trend")),
        ("C1. 防拥挤: 同小时最多新开 1 币", dict(same_bar_max_entries=1)),
        ("C2. 防拥挤: 同小时最多新开 2 币", dict(same_bar_max_entries=2)),
        ("C3. 防拥挤: 单边上限降为 2 (S4/w25%)", dict(max_slots=4, max_per_side=2, slot_weight=0.25)),
        ("C4. 防拥挤: 降单槽权重 S6/w15% (0.9x)", dict(max_slots=6, max_per_side=3, slot_weight=0.15)),
    ]
    gate_results: dict[str, SimResult] = {}
    for lbl, kw in gate_cases:
        r = simulate_donchian_1h(cache, fee_one_way=0.0007, sl_slippage=0.0010, **kw)
        gate_results[lbl] = r
        print(fmt_row(lbl, r))

    # =========================================================================
    # PART 4: Universe Isolation & Portfolio Synergy with Live Strategies
    # =========================================================================
    print("\n" + "=" * 120)
    print("PART 4: 币种隔离（避开实盘币池）& 与现有策略（eth_pulse / h3b / cs_mom / BTC）相关性及组合增量")
    print("=" * 120)
    iso_cases = [
        ("I0. 全 Top 30 (无隔离)", dict(rank_min=1, rank_max=30, exclude_symbols=())),
        ("I1. 剔 ETH/BTC/SOL/ZEC (Top 30)", dict(rank_min=1, rank_max=30, exclude_symbols=("ETHUSDT", "BTCUSDT", "SOLUSDT", "ZECUSDT"))),
        ("I2. Rank 15~45 (与 cs_mom 同池)", dict(rank_min=15, rank_max=45, exclude_symbols=("ETHUSDT",))),
        ("I3. 仅 Top 15 主流大币", dict(rank_min=1, rank_max=15, exclude_symbols=())),
        ("I4. 剔4币 + 最佳门控(BTC同向/DVOL对比)", dict(rank_min=1, rank_max=30, exclude_symbols=("ETHUSDT", "BTCUSDT", "SOLUSDT", "ZECUSDT"), vol_gate="eth_dvol_dual")),
    ]
    iso_results: dict[str, SimResult] = {}
    for lbl, kw in iso_cases:
        r = simulate_donchian_1h(cache, fee_one_way=0.0007, sl_slippage=0.0010, **kw)
        iso_results[lbl] = r
        print(fmt_row(lbl, r))

    print("\n计算现有三条实盘/模拟线日收益用于相关性矩阵...", flush=True)
    s_eth_pulse = simulate_eth_pulse_daily_2y()
    s_h3b = simulate_h3b_daily_2y(p1, p4)
    r_csmom = simulate_detailed(
        p1, p8, 8, 14, 0, 30, 5, 5, False, 0.0007,
        {"ETHUSDT", "BTCUSDT", "SOLUSDT", "ZECUSDT"}, 0.20, -0.001
    )
    s_csmom = r_csmom.daily_pnl
    s_btc = p1.close["BTCUSDT"].resample("1D").last().pct_change().loc[lambda s: s.index >= EVAL_START].fillna(0.0)
    s_eth = p1.close["ETHUSDT"].resample("1D").last().pct_change().loc[lambda s: s.index >= EVAL_START].fillna(0.0)

    s_donch_all = iso_results["I0. 全 Top 30 (无隔离)"].daily_mtm_ret
    s_donch_iso = iso_results["I1. 剔 ETH/BTC/SOL/ZEC (Top 30)"].daily_mtm_ret
    s_donch_dvol = gate_results["G1. ETH DVOL 双排雷 (DVOL<P75 & >=RV7)"].daily_mtm_ret

    df_corr = pd.DataFrame(
        {
            "Donch_All": s_donch_all,
            "Donch_Iso4": s_donch_iso,
            "Donch_DVOL": s_donch_dvol,
            "ETH_Pulse": s_eth_pulse,
            "H3b_MR": s_h3b,
            "CS_Mom": s_csmom,
            "BTC_BH": s_btc,
            "ETH_BH": s_eth,
        }
    ).dropna()

    print(f"\n--- 日收益相关性矩阵（对齐 {len(df_corr)} 天）---")
    print(df_corr.corr().round(3).to_string())

    print("\n--- 组合增量测试（现有三策略等权基准 vs 叠加 Donchian_Trend）---")
    ci = df_corr.index
    base_port = (df_corr["ETH_Pulse"] + df_corr["H3b_MR"] + df_corr["CS_Mom"]) / 3.0
    for name, ser in [
        ("仅 ETH_Pulse (DVOL双排雷)", df_corr["ETH_Pulse"]),
        ("仅 H3b_MR (Top12)", df_corr["H3b_MR"]),
        ("仅 CS_Mom (全隔离4币)", df_corr["CS_Mom"]),
        ("仅 Donch_All (0.14%+0.10%SL)", df_corr["Donch_All"]),
        ("仅 Donch_Iso4 (剔4币)", df_corr["Donch_Iso4"]),
        ("现有三策略等权 (Pulse+H3b+CS_Mom)", base_port),
        ("75% 三策略 + 25% Donch_Iso4", 0.75 * base_port + 0.25 * df_corr["Donch_Iso4"]),
        ("80% 三策略 + 20% Donch_All", 0.80 * base_port + 0.20 * df_corr["Donch_All"]),
        ("75% 三策略 + 25% Donch_DVOL", 0.75 * base_port + 0.25 * df_corr["Donch_DVOL"]),
    ]:
        cm = compute_equity_metrics(ser, 0, 1.0, eval_start=ci[0])
        print(
            f"  {name:36s} | 2Y={cm['total_ret']*100:+6.1f}% | MDD={cm['mdd']*100:+6.1f}% | "
            f"SR={cm['sharpe']:+.2f} | Cal={cm['calmar']:+.2f} | "
            f"25/26={cm['ret_2025']*100:+5.1f}%/{cm['ret_2026']*100:+5.1f}%"
        )


if __name__ == "__main__":
    main()
