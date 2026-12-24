"""方向 C：1h 级短周期结构（避开已证伪的裸均值回归，聚焦顺势突破、放量脉冲与多周期结构）。

测试三类非裸回归短周期原型（Point-in-Time Top 20~30 永续币池，共享资金池）：
1. Squeeze_BO（波动率压缩突破）：1h BB 带宽 <= 120h P20 压缩 + 放量突破 20h 高/低点 + 顺 4h EMA60，移动止损 + 硬止损；
2. Pulse_Cont（放量+主动买盘脉冲延续）：1h 实体涨跌幅 > 2.0*ATR14 + 成交额 > 2.5*MA24 + Taker Buy Ratio 失衡 + 顺 4h EMA60；
3. MTF_PB（4h 顺势 + 1h 深度回调收回确认）：4h close > EMA60 + 前一根 1h Z20 <= -2.0 + 当前 1h 收阳确认反弹（非盲接飞刀）。

成本口径：常规双边 0.10% + 严苛双边 0.14% + 真实资金费率。

用法：
    uv run python research/dir2_high_freq_rotation/backtest_short_term_structures.py
"""

from __future__ import annotations

from dataclasses import dataclass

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


@dataclass
class ShortPos:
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


def _atr14(h: pd.DataFrame, l: pd.DataFrame, c: pd.DataFrame) -> pd.DataFrame:
    pc = c.shift(1)
    tr = np.fmax(
        (h - l).to_numpy(),
        np.fmax((h - pc).abs().to_numpy(), (l - pc).abs().to_numpy()),
    )
    return pd.DataFrame(tr, index=c.index, columns=c.columns).rolling(14, min_periods=14).mean()


def simulate_1h_structure(
    p1: UniversePanel,
    p4: UniversePanel,
    archetype: str,
    top_n: int = 25,
    max_slots: int = 4,
    max_per_side: int = 3,
    slot_weight: float = 0.25,
    fee_one_way: float = 0.0005,
    sl_atr: float = 1.8,
    tp_atr: float = 3.0,
    max_hold: int = 24,
) -> dict[str, float]:
    c1 = p1.close
    h1 = p1.high
    l1 = p1.low
    o1 = p1.open
    qv1 = p1.quote_vol
    tb1 = p1.taker_buy_qvol
    fr1 = p1.funding

    # 4h trend aligned to 1h without lookahead: shift 4h by 1 bar then ffill onto 1h
    ema60_4h = p4.close.ewm(span=60, adjust=False).mean()
    trend_4h = (p4.close > ema60_4h).astype(float) - (p4.close < ema60_4h).astype(float)
    trend_4h_avail = trend_4h.shift(1).reindex(c1.index, method="ffill").fillna(0.0)

    atr = _atr14(h1, l1, c1)
    ma20 = c1.rolling(20, min_periods=20).mean()
    std20 = c1.rolling(20, min_periods=20).std()
    z20 = (c1 - ma20) / std20.replace(0.0, np.nan)
    bbw = (4.0 * std20) / ma20.replace(0.0, np.nan)
    bbw_p20 = bbw.rolling(120, min_periods=60).quantile(0.20)
    hi20 = h1.rolling(20, min_periods=20).max().shift(1)
    lo20 = l1.rolling(20, min_periods=20).min().shift(1)
    qv_ma24 = qv1.rolling(24, min_periods=12).mean().shift(1)
    tb_ratio = tb1 / qv1.replace(0.0, np.nan)

    pit_mask = build_pit_top_n_mask(qv1, c1, top_n=top_n, lookback_bars=30 * 24, min_history_bars=30 * 24)

    # Precompute signal direction matrix at bar i close (entry at i+1 open)
    sig = np.zeros(c1.shape, dtype=np.int8)
    score = np.zeros(c1.shape, dtype=float)

    t4_arr = trend_4h_avail.to_numpy(dtype=float)
    mask_arr = pit_mask.to_numpy(dtype=bool)
    c_arr = c1.to_numpy(dtype=float)
    o_arr = o1.to_numpy(dtype=float)
    h_arr = h1.to_numpy(dtype=float)
    l_arr = l1.to_numpy(dtype=float)
    atr_arr = atr.to_numpy(dtype=float)
    z_arr = z20.to_numpy(dtype=float)
    ma20_arr = ma20.to_numpy(dtype=float)
    bbw_arr = bbw.to_numpy(dtype=float)
    bbw_p20_arr = bbw_p20.to_numpy(dtype=float)
    hi20_arr = hi20.to_numpy(dtype=float)
    lo20_arr = lo20.to_numpy(dtype=float)
    qv_arr = qv1.to_numpy(dtype=float)
    qvm_arr = qv_ma24.to_numpy(dtype=float)
    tbr_arr = tb_ratio.to_numpy(dtype=float)
    fr_arr = fr1.to_numpy(dtype=float)

    if archetype == "squeeze_bo":
        # 前一根处于低波压缩 + 当前放量突破 20h 高/低点 + 顺 4h 大势
        prev_sq = np.zeros_like(mask_arr)
        prev_sq[1:] = bbw_arr[:-1] <= bbw_p20_arr[:-1]
        vol_ok = qv_arr >= 1.8 * qvm_arr
        long_cond = mask_arr & prev_sq & vol_ok & (t4_arr > 0) & (c_arr > hi20_arr)
        short_cond = mask_arr & prev_sq & vol_ok & (t4_arr < 0) & (c_arr < lo20_arr)
        sig[long_cond] = 1
        sig[short_cond] = -1
        score = np.where(qvm_arr > 0, qv_arr / np.maximum(qvm_arr, 1.0), 0.0)

    elif archetype == "pulse_cont":
        # 放量 + 强实体 + 主动买卖失衡 + 顺 4h 大势
        body = c_arr - o_arr
        vol_ok = qv_arr >= 2.5 * qvm_arr
        long_cond = mask_arr & vol_ok & (t4_arr > 0) & (body >= 1.8 * atr_arr) & (tbr_arr >= 0.60)
        short_cond = mask_arr & vol_ok & (t4_arr < 0) & (body <= -1.8 * atr_arr) & (tbr_arr <= 0.40)
        sig[long_cond] = 1
        sig[short_cond] = -1
        score = np.abs(body) / np.maximum(atr_arr, 1e-9)

    elif archetype == "mtf_pb":
        # 4h 顺势 + 前一根 1h Z20 极端回调 + 当前 1h 收回确认（阳线/阴线反转确认）
        prev_z = np.full_like(z_arr, np.nan)
        prev_z[1:] = z_arr[:-1]
        long_cond = mask_arr & (t4_arr > 0) & (prev_z <= -2.0) & (c_arr > o_arr) & (c_arr < ma20_arr)
        short_cond = mask_arr & (t4_arr < 0) & (prev_z >= 2.0) & (c_arr < o_arr) & (c_arr > ma20_arr)
        sig[long_cond] = 1
        sig[short_cond] = -1
        score = np.abs(prev_z)

    elif archetype == "donchian_1h_trend":
        # 顺 4h 大势的 1h 20h 通道突破 + 移动止损
        vol_ok = qv_arr >= 1.5 * qvm_arr
        long_cond = mask_arr & vol_ok & (t4_arr > 0) & (c_arr > hi20_arr) & (tbr_arr >= 0.56)
        short_cond = mask_arr & vol_ok & (t4_arr < 0) & (c_arr < lo20_arr) & (tbr_arr <= 0.44)
        sig[long_cond] = 1
        sig[short_cond] = -1
        score = np.where(qvm_arr > 0, qv_arr / np.maximum(qvm_arr, 1.0), 0.0)

    idx = c1.index
    n_bars, n_syms = c_arr.shape
    eval_start_i = max(120, int(np.searchsorted(idx, EVAL_START)))

    positions: dict[int, ShortPos] = {}
    hour_pnl = np.zeros(n_bars, dtype=float)
    hour_exp = np.zeros(n_bars, dtype=float)
    trade_rets: list[float] = []

    use_trailing = archetype in ("squeeze_bo", "donchian_1h_trend")

    for i in range(eval_start_i, n_bars):
        # 1. Open positions at bar i open using signal from bar i-1 close
        prev_sig = sig[i - 1]
        fired = np.flatnonzero(prev_sig != 0)
        if len(fired) > 0:
            order = fired[np.argsort(score[i - 1, fired])[::-1]]
            for s in order:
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
                if archetype == "mtf_pb":
                    tp = ma20_arr[i - 1, si]
                    if (sd == 1 and tp <= ep * 1.003) or (sd == -1 and tp >= ep * 0.997):
                        continue
                    trd = None
                elif use_trailing:
                    tp = None
                    trd = tp_atr * at
                else:
                    tp = ep + tp_atr * at if sd == 1 else ep - tp_atr * at
                    trd = None

                positions[si] = ShortPos(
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
                )

        hour_exp[i] = sum(p.weight for p in positions.values())

        # 2. Check exits in bar i
        to_close: list[tuple[int, float]] = []
        for si, pos in positions.items():
            hi = h_arr[i, si]
            lo = l_arr[i, si]
            cl = c_arr[i, si]
            if not (np.isfinite(hi) and np.isfinite(lo) and np.isfinite(cl)):
                continue

            pos.funding_accum += -pos.side * fr_arr[i, si]

            if pos.side == 1:
                if lo <= pos.stop_price:
                    to_close.append((si, pos.stop_price))
                    continue
                if pos.tp_price is not None and hi >= pos.tp_price:
                    to_close.append((si, pos.tp_price))
                    continue
                if pos.trail_dist is not None:
                    if hi > pos.peak_price:
                        pos.peak_price = hi
                        pos.stop_price = max(pos.stop_price, pos.peak_price - pos.trail_dist)
            else:
                if hi >= pos.stop_price:
                    to_close.append((si, pos.stop_price))
                    continue
                if pos.tp_price is not None and lo <= pos.tp_price:
                    to_close.append((si, pos.tp_price))
                    continue
                if pos.trail_dist is not None:
                    if lo < pos.peak_price:
                        pos.peak_price = lo
                        pos.stop_price = min(pos.stop_price, pos.peak_price + pos.trail_dist)

            if (i - pos.entry_i + 1) >= pos.max_hold:
                to_close.append((si, cl))

        for si, exit_px in to_close:
            pos = positions.pop(si)
            gross = pos.side * (exit_px - pos.entry_price) / pos.entry_price
            net_u = gross + pos.funding_accum - 2.0 * fee_one_way
            hour_pnl[i] += net_u * pos.weight
            trade_rets.append(net_u)

    pnl_s = pd.Series(hour_pnl, index=idx)
    ev_exp = hour_exp[eval_start_i:]
    util = float(ev_exp.mean()) if len(ev_exp) else 0.0
    in_mkt = float((ev_exp > 0).mean()) if len(ev_exp) else 0.0

    m = compute_equity_metrics(pnl_s, trades_count=len(trade_rets), utilization=util)
    m["in_mkt_pct"] = in_mkt
    m["n_trades"] = float(len(trade_rets))
    if trade_rets:
        arr = np.array(trade_rets)
        m["win_rate"] = float((arr > 0).mean())
        p_sum = float(arr[arr > 0].sum())
        n_sum = float(-arr[arr < 0].sum())
        m["trade_pf"] = (p_sum / n_sum) if n_sum > 1e-12 else 99.0
    else:
        m["win_rate"] = 0.0
        m["trade_pf"] = 0.0
    return m


def main() -> None:
    print("加载全市场 1h 面板并合成 4h...", flush=True)
    p1 = load_universe_1h()
    p4 = resample_panel(p1, "4h")

    configs = [
        ("1h_Squeeze_BO_Top25_48h", "squeeze_bo", 25, 4, 3, 0.25, 1.8, 2.5, 48),
        ("1h_Squeeze_BO_Top30_72h", "squeeze_bo", 30, 4, 3, 0.25, 2.0, 3.0, 72),
        ("1h_Pulse_Cont_Top25_24h", "pulse_cont", 25, 4, 3, 0.25, 1.5, 2.5, 24),
        ("1h_Pulse_Cont_Top30_36h", "pulse_cont", 30, 4, 3, 0.25, 1.8, 3.0, 36),
        ("1h_MTF_PB_Top25_24h", "mtf_pb", 25, 4, 3, 0.25, 1.8, 2.0, 24),
        ("1h_MTF_PB_Top30_36h", "mtf_pb", 30, 6, 3, 0.20, 2.0, 2.0, 36),
        ("1h_Donchian_Trend_Top25", "donchian_1h_trend", 25, 4, 3, 0.25, 2.0, 3.0, 48),
        ("1h_Donchian_Trend_Top30", "donchian_1h_trend", 30, 6, 3, 0.20, 2.0, 3.5, 72),
    ]

    rows = []
    for name, arch, top_n, ms, mside, sw, sl_a, tp_a, mh in configs:
        mb = simulate_1h_structure(p1, p4, arch, top_n, ms, mside, sw, 0.0005, sl_a, tp_a, mh)
        ms_res = simulate_1h_structure(p1, p4, arch, top_n, ms, mside, sw, 0.0007, sl_a, tp_a, mh)
        rows.append(
            {
                "策略配置": name,
                "笔数": int(mb["n_trades"]),
                "日均笔": f"{mb['trades_per_day']:.2f}",
                "在场率": f"{mb['in_mkt_pct']*100:.0f}%",
                "均仓位": f"{mb['utilization']*100:.0f}%",
                "胜率": f"{mb['win_rate']*100:.1f}%",
                "PF(0.10%)": f"{mb['trade_pf']:.2f}",
                "2年净利": f"{mb['total_ret']*100:+.1f}%",
                "MDD": f"{mb['mdd']*100:+.1f}%",
                "Sharpe": f"{mb['sharpe']:.2f}",
                "2025": f"{mb['ret_2025']*100:+.1f}%",
                "2026": f"{mb['ret_2026']*100:+.1f}%",
                "严苛0.14%PF": f"{ms_res['trade_pf']:.2f}",
                "严苛净利": f"{ms_res['total_ret']*100:+.1f}%",
            }
        )

    print("\n=== 方向 C（1h 短周期结构）对比结果 ===")
    print(pd.DataFrame(rows).to_string(index=False))


if __name__ == "__main__":
    main()
