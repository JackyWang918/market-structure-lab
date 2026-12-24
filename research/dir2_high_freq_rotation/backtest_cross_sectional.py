"""方向 2：Top 20~30 永续合约 4h / 8h / 1d 截面多空强弱轮动研究。

核心检验：
1. 动量（追强空弱）vs 反转（空强多弱）在 4h / 8h / 1d 周期的真实扣费表现；
2. 8 类经典可解释因子（短/中/长动量、波动率调整动量、主动买盘失衡、资金费率套利/反转、复合因子）；
3. 换手缓冲带（Rank Buffer）与波动率倒数加权（Vol-Parity）对降低手续费磨损和防逼空的效果；
4. 常规成本（双边 0.10%）与严苛成本（双边 0.14%）+ 真实历史资金费率逐期扣减 + 2025/2026 分年检验。

用法：
    uv run python research/dir2_high_freq_rotation/backtest_cross_sectional.py
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from common import (
    EVAL_START,
    UniversePanel,
    build_pit_top_n_mask,
    compute_equity_metrics,
    load_universe_1h,
    resample_panel,
)


def compute_factors(panel: UniversePanel, bars_per_day: int) -> dict[str, pd.DataFrame]:
    """计算严格无未来函数的截面因子（在 bar t 收盘时已知，用于决定 bar t+1 的持仓）。"""
    c = panel.close
    ret1 = c.pct_change(1)
    vol_7d = ret1.rolling(7 * bars_per_day, min_periods=max(3, 3 * bars_per_day)).std()
    vol_14d = ret1.rolling(14 * bars_per_day, min_periods=max(5, 5 * bars_per_day)).std()

    mom_1d = c.pct_change(max(1, 1 * bars_per_day))
    mom_3d = c.pct_change(max(1, 3 * bars_per_day))
    mom_7d = c.pct_change(max(1, 7 * bars_per_day))
    mom_14d = c.pct_change(max(1, 14 * bars_per_day))

    radj_3d = mom_3d / vol_7d.replace(0.0, np.nan)
    radj_7d = mom_7d / vol_14d.replace(0.0, np.nan)

    # 24h 主动买盘占比（Taker Buy Ratio - 0.5）
    qv_1d = panel.quote_vol.rolling(max(1, bars_per_day)).sum()
    tb_1d = panel.taker_buy_qvol.rolling(max(1, bars_per_day)).sum()
    taker_imb_1d = (tb_1d / qv_1d.replace(0.0, np.nan)) - 0.5

    # 近 24h 累计资金费率（正值=多头拥挤，负值=空头拥挤）
    fr_1d = panel.funding.rolling(max(1, bars_per_day)).sum()

    def _cs_z(df: pd.DataFrame) -> pd.DataFrame:
        m = df.mean(axis=1)
        s = df.std(axis=1).replace(0.0, np.nan)
        return df.sub(m, axis=0).div(s, axis=0)

    # 复合因子：中短期动量 + 主动买盘 - 拥挤度惩罚
    comp_mom_tb = _cs_z(radj_3d) + _cs_z(radj_7d) + 0.5 * _cs_z(taker_imb_1d)
    comp_mom_fr = _cs_z(radj_3d) + _cs_z(radj_7d) - 0.5 * _cs_z(fr_1d)

    return {
        "mom_1d": mom_1d,
        "mom_3d": mom_3d,
        "mom_7d": mom_7d,
        "mom_14d": mom_14d,
        "radj_3d": radj_3d,
        "radj_7d": radj_7d,
        "taker_imb_1d": taker_imb_1d,
        "funding_1d": fr_1d,
        "comp_mom_tb": comp_mom_tb,
        "comp_mom_fr": comp_mom_fr,
    }


def simulate_ls_rotation(
    panel: UniversePanel,
    factor: pd.DataFrame,
    pit_mask: pd.DataFrame,
    direction: int,
    k_legs: int,
    buffer: int,
    vol_parity: bool,
    fee_one_way: float,
    bars_per_day: int,
) -> dict[str, float]:
    """向量化+状态机精确模拟截面多空轮动。

    时序严谨性：
    - 在 bar t 收盘（t_close）观察 factor[t] 与 pit_mask[t]，决定下一根 bar t+1 的目标持仓 w[t+1]；
    - 持仓 w[t+1] 吃到的价格收益是 close[t+1]/close[t] - 1（等价于 t 收盘价调仓）；
    - 同时按 w[t+1] 真实扣减/收取 bar t+1 内发生的资金费率：-w[t+1] * funding[t+1]；
    - 换仓手续费按 |w[t+1] - w[t]| * fee_one_way 计提；
    - 总名义敞口标准化为 1.0（多头 0.5 + 空头 0.5），与 1x 资金口径对齐。
    """
    c = panel.close
    fwd_ret = c.pct_change(1).shift(-1)  # bar t -> t+1 return
    fwd_fr = panel.funding.shift(-1).fillna(0.0)
    ret1 = c.pct_change(1)
    vol_7d = ret1.rolling(7 * bars_per_day, min_periods=max(3, 3 * bars_per_day)).std()

    idx = c.index
    cols = c.columns
    n_bars, n_syms = len(idx), len(cols)

    fac_vals = (factor * direction).to_numpy(dtype=float)
    mask_vals = pit_mask.to_numpy(dtype=bool)
    ret_vals = fwd_ret.to_numpy(dtype=float)
    fr_vals = fwd_fr.to_numpy(dtype=float)
    vol_vals = vol_7d.to_numpy(dtype=float)

    prev_long: set[int] = set()
    prev_short: set[int] = set()
    prev_w = np.zeros(n_syms, dtype=float)

    bar_pnl = np.zeros(n_bars, dtype=float)
    gross_exp = np.zeros(n_bars, dtype=float)
    trade_legs = 0
    total_turnover = 0.0

    eval_mask = idx >= EVAL_START

    for t in range(n_bars - 1):
        if not eval_mask[t]:
            continue

        valid = mask_vals[t] & np.isfinite(fac_vals[t]) & np.isfinite(ret_vals[t])
        valid_idx = np.flatnonzero(valid)
        if len(valid_idx) < 2 * k_legs:
            # 退出空仓
            turn = float(np.abs(prev_w).sum())
            bar_pnl[t] = -turn * fee_one_way
            prev_w[:] = 0.0
            prev_long.clear()
            prev_short.clear()
            continue

        scores = fac_vals[t, valid_idx]
        order = np.argsort(scores)  # ascending: lowest first, highest last
        ranked_asc = valid_idx[order]
        ranked_desc = ranked_asc[::-1]

        keep_cut = k_legs + buffer
        top_keep = set(ranked_desc[:keep_cut].tolist())
        bot_keep = set(ranked_asc[:keep_cut].tolist())

        # Hysteresis: 保留仍在缓冲带内的老持仓，空位按最新排名补齐
        new_long = [s for s in prev_long if s in top_keep]
        for s in ranked_desc:
            if len(new_long) >= k_legs:
                break
            si = int(s)
            if si not in new_long:
                new_long.append(si)

        new_short = [s for s in prev_short if s in bot_keep and s not in new_long]
        for s in ranked_asc:
            if len(new_short) >= k_legs:
                break
            si = int(s)
            if si not in new_short and si not in new_long:
                new_short.append(si)

        w = np.zeros(n_syms, dtype=float)
        if vol_parity:
            inv_l = np.array([1.0 / max(1e-4, vol_vals[t, s]) if np.isfinite(vol_vals[t, s]) else 1.0 for s in new_long])
            inv_s = np.array([1.0 / max(1e-4, vol_vals[t, s]) if np.isfinite(vol_vals[t, s]) else 1.0 for s in new_short])
            inv_l = inv_l / inv_l.sum() * 0.5
            inv_s = inv_s / inv_s.sum() * 0.5
            for s, wt in zip(new_long, inv_l):
                w[s] = wt
            for s, wt in zip(new_short, inv_s):
                w[s] = -wt
        else:
            for s in new_long:
                w[s] = 0.5 / len(new_long)
            for s in new_short:
                w[s] = -0.5 / len(new_short)

        # 统计真正发生开/平仓的腿数（不含微小 vol-parity 再平衡）
        entered_l = set(new_long) - prev_long
        exited_l = prev_long - set(new_long)
        entered_s = set(new_short) - prev_short
        exited_s = prev_short - set(new_short)
        trade_legs += len(entered_l) + len(exited_l) + len(entered_s) + len(exited_s)

        turn = float(np.abs(w - prev_w).sum())
        total_turnover += turn

        ret_safe = np.nan_to_num(ret_vals[t], nan=0.0)
        fr_safe = np.nan_to_num(fr_vals[t], nan=0.0)
        gross_ret = float(np.dot(w, ret_safe))
        fr_cost = float(-np.dot(w, fr_safe))  # 多头付正费率，空头收正费率
        fee_cost = turn * fee_one_way
        bar_pnl[t] = gross_ret + fr_cost - fee_cost
        gross_exp[t] = float(np.abs(w).sum())

        prev_w = w
        prev_long = set(new_long)
        prev_short = set(new_short)

    pnl_s = pd.Series(bar_pnl, index=idx)
    util = float(gross_exp[eval_mask].mean()) if eval_mask.any() else 0.0
    m = compute_equity_metrics(pnl_s, trades_count=trade_legs, utilization=util)
    m["avg_daily_turnover"] = total_turnover / max(1.0, m.get("days", 1.0))
    return m


def main() -> None:
    print("加载全市场 1h 数据面板...", flush=True)
    panel_1h = load_universe_1h()
    print(f"已加载 {len(panel_1h.symbols)} 币种, {len(panel_1h.close)} 根 1h K线", flush=True)

    rows: list[dict] = []
    for freq, bpd in [("4h", 6), ("8h", 3), ("1D", 1)]:
        p = resample_panel(panel_1h, freq)
        factors = compute_factors(p, bars_per_day=bpd)
        for top_n in (20, 30):
            pit_mask = build_pit_top_n_mask(
                p.quote_vol,
                p.close,
                top_n=top_n,
                lookback_bars=30 * bpd,
                min_history_bars=30 * bpd,
            )
            for fname, fdf in factors.items():
                for direction, d_label in [(1, "MOM"), (-1, "REV")]:
                    for k_legs, buf in [(3, 3), (5, 5)]:
                        m_base = simulate_ls_rotation(
                            p, fdf, pit_mask, direction, k_legs, buf, True, 0.0005, bpd
                        )
                        if not m_base:
                            continue
                        rows.append(
                            {
                                "freq": freq,
                                "top_n": top_n,
                                "factor": fname,
                                "dir": d_label,
                                "k": k_legs,
                                "buf": buf,
                                **m_base,
                            }
                        )

    res = pd.DataFrame(rows)
    res = res.sort_values("sharpe", ascending=False)

    print("\n=== 方向 2（截面多空轮动）全网格 Top 20（常规成本 双边0.10% + 真实资金费率，Vol-Parity）===")
    cols = [
        "freq", "top_n", "factor", "dir", "k", "trades_per_day",
        "avg_daily_turnover", "total_ret", "mdd", "sharpe", "calmar",
        "ret_2025", "ret_2026", "utilization",
    ]
    fmt = res.head(20)[cols].copy()
    for c in ("total_ret", "mdd", "ret_2025", "ret_2026", "utilization"):
        fmt[c] = fmt[c].map(lambda x: f"{x*100:+.1f}%" if c != "utilization" else f"{x*100:.0f}%")
    for c in ("trades_per_day", "avg_daily_turnover", "sharpe", "calmar"):
        fmt[c] = fmt[c].map(lambda x: f"{x:.2f}")
    print(fmt.to_string(index=False))

    # 筛选双年全正且日均交易 1~8 笔的候选做严苛 0.14% 成本压测
    both_pos = res[(res["ret_2025"] > 0.05) & (res["ret_2026"] > 0.05) & (res["sharpe"] > 0.8)].head(10)
    print(f"\n=== 双年全正候选（共 {len(res[(res['ret_2025'] > 0) & (res['ret_2026'] > 0)])} / {len(res)} 组）Top 10 严苛成本 (0.14%) 压测 ===")
    if both_pos.empty:
        print("无满足 Sharpe>0.8 且双年>+5% 的候选，展示双年全正 Top 10：")
        both_pos = res[(res["ret_2025"] > 0) & (res["ret_2026"] > 0)].head(10)

    stress_rows = []
    cache_p: dict[str, tuple[UniversePanel, dict[str, pd.DataFrame], int]] = {}
    for _, r in both_pos.iterrows():
        freq = r["freq"]
        bpd = {"4h": 6, "8h": 3, "1D": 1}[freq]
        if freq not in cache_p:
            p = resample_panel(panel_1h, freq)
            cache_p[freq] = (p, compute_factors(p, bpd), bpd)
        p, facs, bpd = cache_p[freq]
        pit_mask = build_pit_top_n_mask(p.quote_vol, p.close, int(r["top_n"]), 30 * bpd, 30 * bpd)
        d = 1 if r["dir"] == "MOM" else -1
        m_strict = simulate_ls_rotation(p, facs[r["factor"]], pit_mask, d, int(r["k"]), int(r["buf"]), True, 0.0007, bpd)
        stress_rows.append(
            {
                "freq": freq,
                "top_n": int(r["top_n"]),
                "factor": r["factor"],
                "dir": r["dir"],
                "k": int(r["k"]),
                "trd/d": f"{m_strict['trades_per_day']:.2f}",
                "turn/d": f"{m_strict['avg_daily_turnover']:.2f}",
                "0.14%_ret": f"{m_strict['total_ret']*100:+.1f}%",
                "0.14%_mdd": f"{m_strict['mdd']*100:+.1f}%",
                "0.14%_sr": f"{m_strict['sharpe']:.2f}",
                "2025": f"{m_strict['ret_2025']*100:+.1f}%",
                "2026": f"{m_strict['ret_2026']*100:+.1f}%",
            }
        )
    if stress_rows:
        print(pd.DataFrame(stress_rows).to_string(index=False))

    # 汇总各周期动量 vs 反转均值，给出宏观规律
    print("\n=== 各周期 动量(MOM) vs 反转(REV) 平均夏普与中位收益（常规成本 0.10%）===")
    summary = (
        res.groupby(["freq", "dir"])
        .agg(
            n=("sharpe", "count"),
            pos_pct=("total_ret", lambda s: f"{(s > 0).mean()*100:.0f}%"),
            both_yr_pos=("sharpe", lambda s: ""),
            med_ret=("total_ret", lambda s: f"{s.median()*100:+.1f}%"),
            med_sr=("sharpe", lambda s: f"{s.median():.2f}"),
            max_sr=("sharpe", lambda s: f"{s.max():.2f}"),
        )
        .reset_index()
    )
    both_pct = (
        res.assign(bp=(res["ret_2025"] > 0) & (res["ret_2026"] > 0))
        .groupby(["freq", "dir"])["bp"]
        .mean()
        .reset_index()
    )
    summary["both_yr_pos"] = both_pct["bp"].map(lambda x: f"{x*100:.0f}%")
    print(summary.to_string(index=False))


if __name__ == "__main__":
    main()
