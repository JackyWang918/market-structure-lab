"""方向 2（Phase 2 精调）：截面动量轮动实盘前全维度压力与风控验证。

验证维度：
1. 多空腿收益拆解（Long vs Short 各自价格 Alpha、资金费率、手续费、单腿极值亏损）；
2. 宽参数高原（Lookback 7d/10d/14d/21d/14d-skip1d × TopN 20/25/30/35 × K 3/4/5/6 × 等权/Vol-Parity）；
3. 剔除主线币种（ETHUSDT / BTCUSDT）是否影响 Alpha（解决实盘单账户持仓隔离）；
4. 1h 盘中精确单腿硬止损（-8%/-10%/-12%/-15%）与极端负资费屏蔽（防逼空 + 防与 funding-snipe 撞车）；
5. 四大牛熊阶段拆解 + 成本敏感度（0.04% Maker ~ 0.20% 极限压测）；
6. 与现行主线 ETHUSDT COMBO_B2 + DVOL双排雷 的真实日收益相关性与组合协同效应。

用法：
    uv run python research/dir2_high_freq_rotation/deep_dive_dir2.py
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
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
    build_pit_top_n_mask,
    compute_equity_metrics,
    load_universe_1h,
    resample_panel,
)

REGIMES = [
    ("急跌熊 24.12-25.04", pd.Timestamp("2024-12-01", tz="UTC"), pd.Timestamp("2025-04-10", tz="UTC")),
    ("暴涨牛 25.04-25.08", pd.Timestamp("2025-04-10", tz="UTC"), pd.Timestamp("2025-08-25", tz="UTC")),
    ("阴跌震荡 25.08-26.01", pd.Timestamp("2025-08-25", tz="UTC"), pd.Timestamp("2026-01-01", tz="UTC")),
    ("2026 全年", pd.Timestamp("2026-01-01", tz="UTC"), pd.Timestamp("2027-01-01", tz="UTC")),
]


@dataclass
class DetailedResult:
    metrics: dict[str, float]
    daily_pnl: pd.Series
    long_price_ret: float
    short_price_ret: float
    long_funding: float
    short_funding: float
    total_fee: float
    worst_bar_pnl: float
    worst_leg_ret: float
    stop_hits: int
    regime_rets: dict[str, float]


def simulate_detailed(
    p1: UniversePanel,
    p_reb: UniversePanel,
    reb_hours: int = 8,
    lookback_days: int = 14,
    skip_days: int = 0,
    top_n: int = 30,
    k_legs: int = 5,
    buffer: int = 5,
    vol_parity: bool = False,
    fee_one_way: float = 0.0007,
    exclude_symbols: set[str] | None = None,
    leg_stop_pct: float | None = None,  # e.g., 0.10 = 10% hard stop per leg checked on 1h bars
    short_min_funding_8h: float | None = None,  # e.g., -0.001 = skip shorting if last 8h funding <= -0.1%
) -> DetailedResult:
    """逐小时（1h）精确执行模拟，每 reb_hours 小时在整点调仓一次。

    优势：
    - 支持 1h 盘中精确检测单腿硬止损（leg_stop_pct），真实反映插针/逼空止损；
    - 精确逐小时累加多空两腿价格收益、资金费率与手续费，零未来函数。
    """
    bpd = 24 // reb_hours
    c_r = p_reb.close
    qv_r = p_reb.quote_vol
    fr_r = p_reb.funding

    # Factor on rebalance bar close
    if skip_days > 0:
        fac = c_r.shift(skip_days * bpd) / c_r.shift(lookback_days * bpd) - 1.0
    else:
        fac = c_r.pct_change(lookback_days * bpd)

    vol_7d = c_r.pct_change(1).rolling(7 * bpd, min_periods=max(3, 3 * bpd)).std()
    pit_mask = build_pit_top_n_mask(
        qv_r,
        c_r,
        top_n=top_n,
        lookback_bars=30 * bpd,
        min_history_bars=30 * bpd,
        exclude_symbols=exclude_symbols,
    )

    # Trailing 8h funding at rebalance bar close (for extreme negative funding shield)
    fr_last_8h = fr_r.rolling(max(1, 8 // reb_hours)).sum()

    # Map rebalance bar close timestamp (open_time + reb_hours) -> 1h bar index
    idx_1h = p1.close.index
    ts_to_1h = {ts: i for i, ts in enumerate(idx_1h)}
    reb_schedule: dict[int, int] = {}
    for tr, ts in enumerate(c_r.index):
        exec_ts = ts + pd.Timedelta(hours=reb_hours)
        i1 = ts_to_1h.get(exec_ts)
        if i1 is not None and exec_ts >= EVAL_START:
            reb_schedule[i1] = tr

    o1 = p1.open.to_numpy(dtype=float)
    h1 = p1.high.to_numpy(dtype=float)
    l1 = p1.low.to_numpy(dtype=float)
    c1 = p1.close.to_numpy(dtype=float)
    fr1 = p1.funding.to_numpy(dtype=float)

    fac_v = fac.to_numpy(dtype=float)
    mask_v = pit_mask.to_numpy(dtype=bool)
    vol_v = vol_7d.to_numpy(dtype=float)
    fr8_v = fr_last_8h.to_numpy(dtype=float)

    n_1h, n_syms = c1.shape
    eval_start_i = int(np.searchsorted(idx_1h, EVAL_START))

    # Active positions: sym_idx -> [side (+1/-1), weight (>0), entry_px_for_stop]
    active: dict[int, list] = {}
    prev_long: set[int] = set()
    prev_short: set[int] = set()

    hour_pnl = np.zeros(n_1h, dtype=float)
    hour_exp = np.zeros(n_1h, dtype=float)

    long_price_tot = 0.0
    short_price_tot = 0.0
    long_fr_tot = 0.0
    short_fr_tot = 0.0
    fee_tot = 0.0
    trade_legs = 0
    stop_hits = 0
    worst_leg_ret = 0.0
    total_turnover = 0.0

    for i in range(eval_start_i, n_1h):
        # 1. Rebalance at hour i open if scheduled
        if i in reb_schedule:
            tr = reb_schedule[i]
            valid = mask_v[tr] & np.isfinite(fac_v[tr]) & np.isfinite(o1[i]) & (o1[i] > 0)
            vi = np.flatnonzero(valid)

            new_long: list[int] = []
            new_short: list[int] = []

            if len(vi) >= 2 * k_legs:
                order = np.argsort(fac_v[tr, vi])
                asc = vi[order]
                desc = asc[::-1]
                keep_cut = k_legs + buffer
                top_keep = set(desc[:keep_cut].tolist())
                bot_keep = set(asc[:keep_cut].tolist())

                new_long = [s for s in prev_long if s in top_keep and s in active and active[s][0] == 1]
                for s in desc:
                    if len(new_long) >= k_legs:
                        break
                    si = int(s)
                    if si not in new_long:
                        new_long.append(si)

                # Short candidates with optional extreme negative funding shield
                def _short_ok(si: int) -> bool:
                    if short_min_funding_8h is None:
                        return True
                    return float(fr8_v[tr, si]) > short_min_funding_8h

                new_short = [
                    s for s in prev_short
                    if s in bot_keep and s in active and active[s][0] == -1 and s not in new_long and _short_ok(s)
                ]
                for s in asc:
                    if len(new_short) >= k_legs:
                        break
                    si = int(s)
                    if si not in new_short and si not in new_long and _short_ok(si):
                        new_short.append(si)

            # Build target signed weights
            target_w: dict[int, float] = {}
            if len(new_long) > 0 and len(new_short) > 0:
                if vol_parity:
                    il = np.array([1.0 / max(1e-4, vol_v[tr, s]) if np.isfinite(vol_v[tr, s]) else 1.0 for s in new_long])
                    is_ = np.array([1.0 / max(1e-4, vol_v[tr, s]) if np.isfinite(vol_v[tr, s]) else 1.0 for s in new_short])
                    for s, wt in zip(new_long, il / il.sum() * 0.5):
                        target_w[s] = float(wt)
                    for s, wt in zip(new_short, is_ / is_.sum() * 0.5):
                        target_w[s] = -float(wt)
                else:
                    for s in new_long:
                        target_w[s] = 0.5 / len(new_long)
                    for s in new_short:
                        target_w[s] = -0.5 / len(new_short)

            # Compute turnover & leg count
            old_w = {s: p[0] * p[1] for s, p in active.items()}
            all_s = set(old_w.keys()) | set(target_w.keys())
            turn = sum(abs(target_w.get(s, 0.0) - old_w.get(s, 0.0)) for s in all_s)
            total_turnover += turn
            fee_bar = turn * fee_one_way
            hour_pnl[i] -= fee_bar
            fee_tot += fee_bar

            entered_l = set(new_long) - prev_long
            exited_l = prev_long - set(new_long)
            entered_s = set(new_short) - prev_short
            exited_s = prev_short - set(new_short)
            trade_legs += len(entered_l) + len(exited_l) + len(entered_s) + len(exited_s)

            # Update active dict; keep original entry price for unchanged legs so leg stop tracks hold PnL
            new_active: dict[int, list] = {}
            for s, sw in target_w.items():
                sd = 1 if sw > 0 else -1
                if s in active and active[s][0] == sd:
                    new_active[s] = [sd, abs(sw), active[s][2]]
                else:
                    new_active[s] = [sd, abs(sw), float(o1[i, s])]
            active = new_active
            prev_long = set(new_long)
            prev_short = set(new_short)

        # 2. Mark-to-market & intra-hour stop check over hour i (open -> close)
        hour_exp[i] = sum(p[1] for p in active.values())
        stopped_syms: list[int] = []

        for s, (sd, wt, orig_ep) in active.items():
            op = o1[i, s]
            hi = h1[i, s]
            lo = l1[i, s]
            cl = c1[i, s]
            if not (np.isfinite(op) and op > 0 and np.isfinite(cl)):
                continue

            # Funding paid/received in hour i
            fr_pnl = -sd * wt * fr1[i, s]
            hour_pnl[i] += fr_pnl
            if sd == 1:
                long_fr_tot += fr_pnl
            else:
                short_fr_tot += fr_pnl

            # Check hard stop on cumulative leg return from orig_ep
            hit_stop = False
            if leg_stop_pct is not None:
                stop_px = orig_ep * (1.0 - leg_stop_pct) if sd == 1 else orig_ep * (1.0 + leg_stop_pct)
                if sd == 1 and lo <= stop_px:
                    exit_px = min(op, stop_px)
                    hit_stop = True
                elif sd == -1 and hi >= stop_px:
                    exit_px = max(op, stop_px)
                    hit_stop = True

            if hit_stop:
                leg_ret = sd * (exit_px - op) / op
                price_pnl = wt * leg_ret
                fee_st = wt * fee_one_way
                hour_pnl[i] += price_pnl - fee_st
                fee_tot += fee_st
                total_turnover += wt
                if sd == 1:
                    long_price_tot += price_pnl
                else:
                    short_price_tot += price_pnl
                cum_leg_ret = sd * (exit_px - orig_ep) / orig_ep
                worst_leg_ret = min(worst_leg_ret, cum_leg_ret)
                stopped_syms.append(s)
                stop_hits += 1
                trade_legs += 1
            else:
                leg_ret = sd * (cl - op) / op
                price_pnl = wt * leg_ret
                hour_pnl[i] += price_pnl
                if sd == 1:
                    long_price_tot += price_pnl
                else:
                    short_price_tot += price_pnl
                cum_leg_ret = sd * (cl - orig_ep) / orig_ep
                worst_leg_ret = min(worst_leg_ret, cum_leg_ret)

        for s in stopped_syms:
            active.pop(s, None)

    pnl_s = pd.Series(hour_pnl, index=idx_1h)
    daily_pnl = pnl_s.loc[pnl_s.index >= EVAL_START].resample("1D").sum()
    util = float(hour_exp[eval_start_i:].mean())
    m = compute_equity_metrics(pnl_s, trades_count=trade_legs, utilization=util)
    m["avg_daily_turnover"] = total_turnover / max(1.0, m.get("days", 1.0))

    # 8h bar worst PnL
    bar8_pnl = pnl_s.loc[pnl_s.index >= EVAL_START].resample("8h").sum()
    worst_bar = float(bar8_pnl.min()) if len(bar8_pnl) else 0.0

    regime_rets = {}
    for rname, rs, re in REGIMES:
        sub = daily_pnl.loc[(daily_pnl.index >= rs) & (daily_pnl.index < re)]
        regime_rets[rname] = float(sub.sum())

    return DetailedResult(
        metrics=m,
        daily_pnl=daily_pnl,
        long_price_ret=long_price_tot,
        short_price_ret=short_price_tot,
        long_funding=long_fr_tot,
        short_funding=short_fr_tot,
        total_fee=fee_tot,
        worst_bar_pnl=worst_bar,
        worst_leg_ret=worst_leg_ret,
        stop_hits=stop_hits,
        regime_rets=regime_rets,
    )


def get_mainline_dvol_daily() -> pd.Series | None:
    """复用 validate_combo_b2_dvol_gate 精确模拟现行主线（ETH COMBO_B2 + DVOL双排雷）的日度收益（1000U口径）。"""
    try:
        import validate_combo_b2_dvol_gate as vdg

        h1_rows, m1_by_hour, candles, feat_by_ts = vdg.load_data()

        def gate_4c(f):
            if f["dvol"] is None or f["p60"] is None or f["rv7"] is None:
                return 1.0 if (f["rv7_p60"] is None or f["rv7_p60"] < 0.70) else 0.0
            return 1.0 if (f["p60"] < 0.75 and f["dvol"] >= f["rv7"]) else 0.0

        res = vdg.simulate_combo_b2(h1_rows, m1_by_hour, candles, feat_by_ts, gate_4c)
        daily_map = res["daily_pnl"]  # day_int -> pnl_u (on 1000 U base)
        idx = [pd.Timestamp(d * 86400, unit="s", tz="UTC") for d in sorted(daily_map.keys())]
        vals = [daily_map[d] / 1000.0 for d in sorted(daily_map.keys())]
        return pd.Series(vals, index=idx)
    except Exception as exc:
        print(f"[WARN] 无法加载主线 DVOL 序列: {exc}", flush=True)
        return None


def main() -> None:
    print("加载全市场 1h 面板并合成 8h / 4h...", flush=True)
    p1 = load_universe_1h()
    p8 = resample_panel(p1, "8h")
    p4 = resample_panel(p1, "4h")

    # =========================================================================
    # 1. 基准核心拆解（等权 vs Vol-Parity，严苛 0.14% 成本）
    # =========================================================================
    print("\n=== 1. 核心基准多空腿与费用拆解（8h Top30 mom_14d, K=5, buf=5, 严苛 0.14%）===")
    for vp, lbl in [(False, "等权 (Equal-Weight)"), (True, "波动率倒数 (Vol-Parity)")]:
        r = simulate_detailed(p1, p8, 8, 14, 0, 30, 5, 5, vp, 0.0007)
        m = r.metrics
        print(
            f"\n[{lbl}]\n"
            f"  总净利={m['total_ret']*100:+.1f}% | MDD={m['mdd']*100:+.1f}% | Sharpe={m['sharpe']:.2f} | Calmar={m['calmar']:.2f}\n"
            f"  日均笔={m['trades_per_day']:.2f} | 日均换手={m['avg_daily_turnover']:.2f}x | 均仓位={m['utilization']*100:.0f}%\n"
            f"  2025={m['ret_2025']*100:+.1f}% | 2026={m['ret_2026']*100:+.1f}%\n"
            f"  多头价格Alpha={r.long_price_ret*100:+.1f}% (资费 {r.long_funding*100:+.1f}%) | "
            f"空头价格Alpha={r.short_price_ret*100:+.1f}% (资费 {r.short_funding*100:+.1f}%) | 手续费={-r.total_fee*100:+.1f}%\n"
            f"  单8h最差={r.worst_bar_pnl*100:+.2f}% | 单腿最惨持仓浮亏={r.worst_leg_ret*100:+.1f}%\n"
            f"  四阶段: " + " | ".join(f"{k}:{v*100:+.1f}%" for k, v in r.regime_rets.items())
        )

    # =========================================================================
    # 2. 宽参数高原（Lookback × TopN × K，均采用严苛 0.14% 成本 + 等权）
    # =========================================================================
    print("\n=== 2. 宽参数高原检验（8h 等权, buf=K, 严苛 0.14% 成本）===")
    grid_rows = []
    for lb, sk, lb_lbl in [(7, 0, "7d"), (10, 0, "10d"), (14, 0, "14d"), (14, 1, "14d-skip1d"), (21, 0, "21d"), (30, 0, "30d")]:
        for tn in (20, 25, 30, 35):
            r = simulate_detailed(p1, p8, 8, lb, sk, tn, 5, 5, False, 0.0007)
            m = r.metrics
            grid_rows.append(
                {
                    "lookback": lb_lbl,
                    "top_n": tn,
                    "trd/d": f"{m['trades_per_day']:.2f}",
                    "turn/d": f"{m['avg_daily_turnover']:.2f}",
                    "2y_ret": f"{m['total_ret']*100:+.1f}%",
                    "mdd": f"{m['mdd']*100:+.1f}%",
                    "sr": f"{m['sharpe']:.2f}",
                    "calmar": f"{m['calmar']:.2f}",
                    "2025": f"{m['ret_2025']*100:+.1f}%",
                    "2026": f"{m['ret_2026']*100:+.1f}%",
                    "both+": "Y" if (m["ret_2025"] > 0 and m["ret_2026"] > 0) else "N",
                }
            )
    gdf = pd.DataFrame(grid_rows)
    print(gdf.to_string(index=False))
    print(f"高原双年全正比例: {(gdf['both+'] == 'Y').sum()} / {len(gdf)} ({(gdf['both+'] == 'Y').mean()*100:.0f}%)")

    # =========================================================================
    # 3. 风控与实盘隔离消融（单腿硬止损 / 极端负资费屏蔽 / 剔除 ETH+BTC / K=3,4,5,6）
    # =========================================================================
    print("\n=== 3. 风控与实盘隔离消融（基准: 8h Top30 mom_14d 等权 K=5 buf=5, 严苛 0.14%）===")
    ablation = [
        ("基准 (无止损/全Top30)", 8, 30, 5, 5, False, 0.0007, None, None, None),
        ("剔除 ETHUSDT (防撞主线)", 8, 30, 5, 5, False, 0.0007, {"ETHUSDT"}, None, None),
        ("剔除 ETH+BTC (完全隔离)", 8, 30, 5, 5, False, 0.0007, {"ETHUSDT", "BTCUSDT"}, None, None),
        ("屏蔽极端负资费 (8h <= -0.10%)", 8, 30, 5, 5, False, 0.0007, {"ETHUSDT"}, None, -0.001),
        ("屏蔽极端负资费 (8h <= -0.30%)", 8, 30, 5, 5, False, 0.0007, {"ETHUSDT"}, None, -0.003),
        ("单腿硬止损 -10% (1h检测)", 8, 30, 5, 5, False, 0.0007, {"ETHUSDT"}, 0.10, -0.001),
        ("单腿硬止损 -12% (1h检测)", 8, 30, 5, 5, False, 0.0007, {"ETHUSDT"}, 0.12, -0.001),
        ("单腿硬止损 -15% (1h检测)", 8, 30, 5, 5, False, 0.0007, {"ETHUSDT"}, 0.15, -0.001),
        ("精简腿数 K=3 buf=3 (6腿)", 8, 30, 3, 3, False, 0.0007, {"ETHUSDT"}, 0.15, -0.001),
        ("精简腿数 K=4 buf=4 (8腿)", 8, 30, 4, 4, False, 0.0007, {"ETHUSDT"}, 0.15, -0.001),
        ("4h 调仓 K=5 buf=5 + 风控", 4, 30, 5, 5, False, 0.0007, {"ETHUSDT"}, 0.15, -0.001),
        ("极限成本压测 0.20% (双边)", 8, 30, 5, 5, False, 0.0010, {"ETHUSDT"}, 0.15, -0.001),
        ("Maker限价调仓 0.04% (双边)", 8, 30, 5, 5, False, 0.0002, {"ETHUSDT"}, 0.15, -0.001),
    ]
    ab_rows = []
    best_r: DetailedResult | None = None
    for lbl, rh, tn, kl, bf, vp, fee, excl, slp, sminf in ablation:
        pr = p8 if rh == 8 else p4
        r = simulate_detailed(p1, pr, rh, 14, 0, tn, kl, bf, vp, fee, excl, slp, sminf)
        if lbl == "单腿硬止损 -15% (1h检测)":
            best_r = r
        m = r.metrics
        ab_rows.append(
            {
                "方案": lbl,
                "日均笔": f"{m['trades_per_day']:.2f}",
                "止损次": r.stop_hits,
                "2年净利": f"{m['total_ret']*100:+.1f}%",
                "MDD": f"{m['mdd']*100:+.1f}%",
                "Sharpe": f"{m['sharpe']:.2f}",
                "Calmar": f"{m['calmar']:.2f}",
                "2025": f"{m['ret_2025']*100:+.1f}%",
                "2026": f"{m['ret_2026']*100:+.1f}%",
                "单8h最差": f"{r.worst_bar_pnl*100:+.1f}%",
                "单腿最差": f"{r.worst_leg_ret*100:+.1f}%",
            }
        )
    print(pd.DataFrame(ab_rows).to_string(index=False))

    # =========================================================================
    # 4. 与现行主线 ETHUSDT COMBO_B2 + DVOL双排雷 的真实组合协同
    # =========================================================================
    print("\n=== 4. 与现行主线（ETH COMBO_B2 + DVOL双排雷）组合协同验证 ===")
    main_d = get_mainline_dvol_daily()
    if main_d is not None and best_r is not None:
        dir2_d = best_r.daily_pnl
        common_idx = main_d.index.intersection(dir2_d.index)
        s_main = main_d.reindex(common_idx).fillna(0.0)
        s_dir2 = dir2_d.reindex(common_idx).fillna(0.0)
        corr = float(s_main.corr(s_dir2))
        print(f"对齐天数={len(common_idx)} 天 | 日收益相关系数 Pearson r = {corr:+.4f}")

        for w_m, w_d, name in [
            (1.0, 0.0, "仅主线 (COMBO_B2 + DVOL排雷 100%)"),
            (0.0, 1.0, "仅方向2 (8h Top30 mom_14d + 风控 100%)"),
            (0.5, 0.5, "50% 主线 + 50% 方向2"),
            (0.6, 0.4, "60% 主线 + 40% 方向2"),
            (1.0, 0.5, "100% 主线 + 50% 方向2 (保证金复用叠加)"),
            (1.0, 1.0, "100% 主线 + 100% 方向2 (独立双份资金)"),
        ]:
            comb = w_m * s_main + w_d * s_dir2
            cm = compute_equity_metrics(comb, trades_count=0, utilization=1.0, eval_start=common_idx[0])
            print(
                f"  {name:38s} | 2年={cm['total_ret']*100:+6.1f}% | MDD={cm['mdd']*100:+6.1f}% | "
                f"Sharpe={cm['sharpe']:.2f} | Calmar={cm['calmar']:.2f} | "
                f"2025={cm['ret_2025']*100:+5.1f}% / 2026={cm['ret_2026']*100:+5.1f}%"
            )


if __name__ == "__main__":
    main()
