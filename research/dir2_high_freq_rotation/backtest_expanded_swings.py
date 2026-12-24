"""方向 B：扩币池高胜率 4h 波段研究（H3b 扩容至 Top 20~40 + 同类 4h 顺势回调结构 + 并发槽位/同向风控）。

核心检验：
1. 将已实盘的 H3b（4h 顺 EMA60 + BB20 Z>=1.8 回调 → 限价 MA20 止盈 + 2.0*ATR14 硬损 + 72h 超时）
   扩展至 Point-in-Time Top 20 / Top 30 / Top 40 永续币池，检验样本外泛化能力与频次放大效果；
2. 解决扩币后的“大盘同向急跌扎堆接飞刀”问题：对比不同 max_slots、max_per_side（单边上限）与多信号排序规则；
3. 对比常规成本（Taker 进 0.05% + Maker 止盈 0.02% / Taker 止损 0.05%）与严苛成本（全 Taker+滑点双边 0.14%）+ 真实资金费率；
4. 同框架横向对比其他 4h 高胜率波段变体（Z=1.6/1.8/2.0、RSI6 顺势回调、剔除低波动币）。

用法：
    uv run python research/dir2_high_freq_rotation/backtest_expanded_swings.py
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from common import (
    EVAL_START,
    SPLIT_2026,
    UniversePanel,
    build_pit_top_n_mask,
    compute_equity_metrics,
    load_universe_1h,
    resample_panel,
)


@dataclass
class Position:
    sym_idx: int
    side: int  # +1 long, -1 short
    entry_price: float
    stop_price: float
    tp_price: float
    entry_hour_idx: int
    max_hold_hours: int
    notional_weight: float
    funding_accum: float = 0.0


def _compute_atr14(high: pd.DataFrame, low: pd.DataFrame, close: pd.DataFrame) -> pd.DataFrame:
    prev_c = close.shift(1)
    tr = pd.concat(
        [
            high - low,
            (high - prev_c).abs(),
            (low - prev_c).abs(),
        ],
        axis=1,
    )
    # Compute column-wise max across the 3 blocks
    n = close.shape[1]
    h_l = (high - low).to_numpy()
    h_pc = (high - prev_c).abs().to_numpy()
    l_pc = (low - prev_c).abs().to_numpy()
    tr_arr = np.fmax(h_l, np.fmax(h_pc, l_pc))
    tr_df = pd.DataFrame(tr_arr, index=close.index, columns=close.columns)
    return tr_df.rolling(14, min_periods=14).mean()


def _compute_rsi(close: pd.DataFrame, period: int = 6) -> pd.DataFrame:
    delta = close.diff()
    gain = delta.clip(lower=0.0).rolling(period, min_periods=period).mean()
    loss = (-delta.clip(upper=0.0)).rolling(period, min_periods=period).mean()
    rs = gain / loss.replace(0.0, np.nan)
    return 100.0 - (100.0 / (1.0 + rs))


def simulate_4h_swings(
    panel_1h: UniversePanel,
    panel_4h: UniversePanel,
    top_n: int = 30,
    strategy_type: str = "h3b",
    z_thresh: float = 1.8,
    atr_sl_mult: float = 2.0,
    max_hold_hours: int = 72,
    max_slots: int = 4,
    max_per_side: int = 3,
    slot_weight: float = 0.25,
    rank_by: str = "zscore",  # "zscore" or "volume"
    min_vol_pct: float = 0.0,  # e.g. 0.25 excludes bottom 25% volatility coins
    fee_entry: float = 0.0005,
    fee_tp: float = 0.0002,
    fee_sl: float = 0.0005,
) -> dict[str, float]:
    """在 4h K 线收盘产生信号，在后续 1h K 线内逐小时检查硬止损（保守先损后盈）、限价止盈、超时与真实资金费率。"""
    c4 = panel_4h.close
    h4 = panel_4h.high
    l4 = panel_4h.low
    qv4 = panel_4h.quote_vol

    ema60 = c4.ewm(span=60, adjust=False).mean()
    ma20 = c4.rolling(20, min_periods=20).mean()
    std20 = c4.rolling(20, min_periods=20).std()
    zscore = (c4 - ma20) / std20.replace(0.0, np.nan)
    atr14 = _compute_atr14(h4, l4, c4)
    rsi6 = _compute_rsi(c4, 6)
    vol30d = c4.pct_change(1).rolling(30 * 6, min_periods=60).std()
    vol_pct_rank = vol30d.rank(axis=1, pct=True)

    pit_mask = build_pit_top_n_mask(
        qv4, c4, top_n=top_n, lookback_bars=30 * 6, min_history_bars=30 * 6
    )
    roll_qv = qv4.fillna(0.0).rolling(30 * 6, min_periods=60).sum()

    # 4h bar index -> 1h bar index mapping
    # A 4h bar with open_time T closes at T + 4h, so entry happens at 1h bar T + 4h
    idx_1h = panel_1h.close.index
    ts_to_1h = {ts: i for i, ts in enumerate(idx_1h)}

    # Pre-extract 1h numpy arrays for fast intra-bar simulation
    o1 = panel_1h.open.to_numpy(dtype=float)
    h1 = panel_1h.high.to_numpy(dtype=float)
    l1 = panel_1h.low.to_numpy(dtype=float)
    c1 = panel_1h.close.to_numpy(dtype=float)
    fr1 = panel_1h.funding.to_numpy(dtype=float)

    n_1h, n_syms = c1.shape

    # Precompute 4h signals keyed by the 1h index where the 4h bar CLOSES (entry bar open)
    signals_at_1h: dict[int, list[tuple[int, int, float, float, float, float]]] = {}
    # tuple: (sym_idx, side, score, stop_dist, tp_price, ref_close)

    c4_arr = c4.to_numpy(dtype=float)
    ema_arr = ema60.to_numpy(dtype=float)
    ma20_arr = ma20.to_numpy(dtype=float)
    z_arr = zscore.to_numpy(dtype=float)
    atr_arr = atr14.to_numpy(dtype=float)
    rsi_arr = rsi6.to_numpy(dtype=float)
    mask_arr = pit_mask.to_numpy(dtype=bool)
    vp_arr = vol_pct_rank.to_numpy(dtype=float)
    rqv_arr = roll_qv.to_numpy(dtype=float)

    idx_4h = c4.index
    for t4 in range(60, len(idx_4h)):
        entry_ts = idx_4h[t4] + pd.Timedelta(hours=4)
        if entry_ts < EVAL_START:
            continue
        i1 = ts_to_1h.get(entry_ts)
        if i1 is None:
            continue

        cands = []
        for s in range(n_syms):
            if not mask_arr[t4, s]:
                continue
            if min_vol_pct > 0 and (not np.isfinite(vp_arr[t4, s]) or vp_arr[t4, s] < min_vol_pct):
                continue
            cl = c4_arr[t4, s]
            em = ema_arr[t4, s]
            m20 = ma20_arr[t4, s]
            at = atr_arr[t4, s]
            if not (np.isfinite(cl) and np.isfinite(em) and np.isfinite(m20) and np.isfinite(at) and at > 0):
                continue

            side = 0
            strength = 0.0
            if strategy_type == "h3b":
                zv = z_arr[t4, s]
                if not np.isfinite(zv):
                    continue
                if cl > em and zv <= -z_thresh and m20 > cl:
                    side = 1
                    strength = abs(zv)
                elif cl < em and zv >= z_thresh and m20 < cl:
                    side = -1
                    strength = abs(zv)
            elif strategy_type == "rsi_pb":
                rv = rsi_arr[t4, s]
                if not np.isfinite(rv):
                    continue
                if cl > em and rv <= 15.0 and m20 > cl:
                    side = 1
                    strength = 100.0 - rv
                elif cl < em and rv >= 85.0 and m20 < cl:
                    side = -1
                    strength = rv

            if side != 0:
                score = strength if rank_by == "zscore" else float(rqv_arr[t4, s])
                cands.append((s, side, score, atr_sl_mult * at, m20, cl))

        if cands:
            cands.sort(key=lambda x: x[2], reverse=True)
            signals_at_1h[i1] = cands

    # Run 1h simulation loop
    positions: dict[int, Position] = {}
    hour_pnl = np.zeros(n_1h, dtype=float)
    hour_exp = np.zeros(n_1h, dtype=float)
    trades_pnl: list[tuple[pd.Timestamp, float, str]] = []  # (exit_ts, net_ret_on_1x_slot, reason)

    eval_start_i = int(np.searchsorted(idx_1h, EVAL_START))

    for i in range(eval_start_i, n_1h):
        # 1. Open new positions at bar i open (from 4h bar just closed)
        if i in signals_at_1h:
            for sym_idx, side, _score, stop_dist, tp_price, _ref_c in signals_at_1h[i]:
                if sym_idx in positions:
                    continue
                if len(positions) >= max_slots:
                    break
                n_same = sum(1 for p in positions.values() if p.side == side)
                if n_same >= max_per_side:
                    continue
                ep = o1[i, sym_idx]
                if not np.isfinite(ep) or ep <= 0:
                    continue
                # Sanity check TP still favorable after 4h close -> next 1h open
                if (side == 1 and tp_price <= ep * 1.002) or (side == -1 and tp_price >= ep * 0.998):
                    continue
                sp = ep - stop_dist if side == 1 else ep + stop_dist
                positions[sym_idx] = Position(
                    sym_idx=sym_idx,
                    side=side,
                    entry_price=ep,
                    stop_price=sp,
                    tp_price=tp_price,
                    entry_hour_idx=i,
                    max_hold_hours=max_hold_hours,
                    notional_weight=slot_weight,
                )

        # Record exposure during hour i
        hour_exp[i] = sum(p.notional_weight for p in positions.values())

        # 2. Check exits & funding during hour i
        to_close: list[tuple[int, float, float, str]] = []  # (sym_idx, exit_px, exit_fee, reason)
        for sym_idx, pos in positions.items():
            hi = h1[i, sym_idx]
            lo = l1[i, sym_idx]
            cl = c1[i, sym_idx]
            if not (np.isfinite(hi) and np.isfinite(lo) and np.isfinite(cl)):
                continue

            # Funding settlement in this hour (negative = cost for long when fr > 0)
            pos.funding_accum += -pos.side * fr1[i, sym_idx]

            # Conservative SL-first check
            if pos.side == 1:
                if lo <= pos.stop_price:
                    to_close.append((sym_idx, pos.stop_price, fee_sl, "SL"))
                elif hi >= pos.tp_price:
                    to_close.append((sym_idx, pos.tp_price, fee_tp, "TP"))
                elif (i - pos.entry_hour_idx + 1) >= pos.max_hold_hours:
                    to_close.append((sym_idx, cl, fee_sl, "TIMEOUT"))
            else:
                if hi >= pos.stop_price:
                    to_close.append((sym_idx, pos.stop_price, fee_sl, "SL"))
                elif lo <= pos.tp_price:
                    to_close.append((sym_idx, pos.tp_price, fee_tp, "TP"))
                elif (i - pos.entry_hour_idx + 1) >= pos.max_hold_hours:
                    to_close.append((sym_idx, cl, fee_sl, "TIMEOUT"))

        for sym_idx, exit_px, exit_fee, reason in to_close:
            pos = positions.pop(sym_idx)
            gross = pos.side * (exit_px - pos.entry_price) / pos.entry_price
            net_unit = gross + pos.funding_accum - (fee_entry + exit_fee)
            hour_pnl[i] += net_unit * pos.notional_weight
            trades_pnl.append((idx_1h[i], net_unit, reason))

    pnl_s = pd.Series(hour_pnl, index=idx_1h)
    eval_slice = hour_exp[eval_start_i:]
    avg_util = float(eval_slice.mean()) if len(eval_slice) else 0.0
    in_mkt_pct = float((eval_slice > 0).mean()) if len(eval_slice) else 0.0

    m = compute_equity_metrics(pnl_s, trades_count=len(trades_pnl), utilization=avg_util)
    m["in_mkt_pct"] = in_mkt_pct
    m["n_trades"] = float(len(trades_pnl))
    if trades_pnl:
        rets = np.array([x[1] for x in trades_pnl])
        m["win_rate"] = float((rets > 0).mean())
        pos_sum = float(rets[rets > 0].sum())
        neg_sum = float(-rets[rets < 0].sum())
        m["trade_pf"] = (pos_sum / neg_sum) if neg_sum > 1e-12 else 99.0
        m["avg_trade"] = float(rets.mean())
    else:
        m["win_rate"] = 0.0
        m["trade_pf"] = 0.0
        m["avg_trade"] = 0.0
    return m


def main() -> None:
    print("加载全市场 1h 面板并合成 4h...", flush=True)
    p1 = load_universe_1h()
    p4 = resample_panel(p1, "4h")

    configs = [
        # (label, top_n, strat, z, sl_atr, max_slots, max_side, slot_w, rank_by, min_vp)
        ("H3b_Top10_Z1.8_S3", 10, "h3b", 1.8, 2.0, 3, 2, 0.33, "zscore", 0.0),
        ("H3b_Top20_Z1.8_S4", 20, "h3b", 1.8, 2.0, 4, 3, 0.25, "zscore", 0.0),
        ("H3b_Top30_Z1.8_S4", 30, "h3b", 1.8, 2.0, 4, 3, 0.25, "zscore", 0.0),
        ("H3b_Top30_Z1.8_S6", 30, "h3b", 1.8, 2.0, 6, 4, 0.20, "zscore", 0.0),
        ("H3b_Top40_Z1.8_S6", 40, "h3b", 1.8, 2.0, 6, 4, 0.20, "zscore", 0.0),
        ("H3b_Top30_Z1.6_S6", 30, "h3b", 1.6, 2.0, 6, 4, 0.20, "zscore", 0.0),
        ("H3b_Top40_Z1.6_S6", 40, "h3b", 1.6, 2.0, 6, 4, 0.20, "zscore", 0.0),
        ("H3b_Top30_Z2.0_S4", 30, "h3b", 2.0, 2.0, 4, 3, 0.25, "zscore", 0.0),
        ("H3b_Top30_Z1.8_S4_VolRank", 30, "h3b", 1.8, 2.0, 4, 3, 0.25, "volume", 0.0),
        ("H3b_Top30_Z1.8_S4_HiVol", 30, "h3b", 1.8, 2.0, 4, 3, 0.25, "zscore", 0.25),
        ("H3b_Top30_Z1.8_S4_Side2", 30, "h3b", 1.8, 2.0, 4, 2, 0.25, "zscore", 0.0),
        ("H3b_Top40_Z1.6_S6_Side3", 40, "h3b", 1.6, 2.0, 6, 3, 0.20, "zscore", 0.0),
        ("RSI6_PB_Top30_S4", 30, "rsi_pb", 1.8, 2.0, 4, 3, 0.25, "zscore", 0.0),
        ("RSI6_PB_Top40_S6", 40, "rsi_pb", 1.8, 2.0, 6, 4, 0.20, "zscore", 0.0),
    ]

    rows_base = []
    rows_strict = []
    for label, top_n, strat, z, sl_atr, ms, mside, sw, rby, mvp in configs:
        mb = simulate_4h_swings(
            p1, p4, top_n, strat, z, sl_atr, 72, ms, mside, sw, rby, mvp,
            fee_entry=0.0005, fee_tp=0.0002, fee_sl=0.0005,
        )
        ms_res = simulate_4h_swings(
            p1, p4, top_n, strat, z, sl_atr, 72, ms, mside, sw, rby, mvp,
            fee_entry=0.0007, fee_tp=0.0007, fee_sl=0.0007,
        )
        rows_base.append({"name": label, **mb})
        rows_strict.append({"name": label, "strict_pf": ms_res["trade_pf"], "strict_ret": ms_res["total_ret"], "strict_sr": ms_res["sharpe"]})

    df = pd.DataFrame(rows_base).merge(pd.DataFrame(rows_strict), on="name")
    show = pd.DataFrame(
        {
            "策略配置": df["name"],
            "笔数": df["n_trades"].astype(int),
            "日均笔": df["trades_per_day"].map(lambda x: f"{x:.2f}"),
            "在场率": df["in_mkt_pct"].map(lambda x: f"{x*100:.0f}%"),
            "均仓位": df["utilization"].map(lambda x: f"{x*100:.0f}%"),
            "胜率": df["win_rate"].map(lambda x: f"{x*100:.1f}%"),
            "TradePF": df["trade_pf"].map(lambda x: f"{x:.2f}"),
            "2年净利": df["total_ret"].map(lambda x: f"{x*100:+.1f}%"),
            "MDD": df["mdd"].map(lambda x: f"{x*100:+.1f}%"),
            "Sharpe": df["sharpe"].map(lambda x: f"{x:.2f}"),
            "Calmar": df["calmar"].map(lambda x: f"{x:.2f}"),
            "2025": df["ret_2025"].map(lambda x: f"{x*100:+.1f}%"),
            "2026": df["ret_2026"].map(lambda x: f"{x*100:+.1f}%"),
            "严苛0.14%PF": df["strict_pf"].map(lambda x: f"{x:.2f}"),
            "严苛净利": df["strict_ret"].map(lambda x: f"{x*100:+.1f}%"),
        }
    )
    print("\n=== 方向 B（扩币池高胜率 4h 波段）对比结果 ===")
    print(show.to_string(index=False))


if __name__ == "__main__":
    main()
