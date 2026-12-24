"""计算三大方向胜出原型之间及与 BTC/ETH 现货的日收益相关性与等权组合效果（严苛 0.14% 成本）。"""

from __future__ import annotations

import numpy as np
import pandas as pd

from backtest_cross_sectional import compute_factors, simulate_ls_rotation
from backtest_expanded_swings import simulate_4h_swings
from backtest_short_term_structures import simulate_1h_structure
from common import (
    EVAL_START,
    build_pit_top_n_mask,
    compute_equity_metrics,
    load_universe_1h,
    resample_panel,
)


def _cs_daily_series(p1) -> pd.Series:
    p8 = resample_panel(p1, "8h")
    fac = compute_factors(p8, 3)["mom_14d"]
    mask = build_pit_top_n_mask(p8.quote_vol, p8.close, 30, 30 * 3, 30 * 3)
    c = p8.close
    fwd_ret = c.pct_change(1).shift(-1).to_numpy(dtype=float)
    fwd_fr = p8.funding.shift(-1).fillna(0.0).to_numpy(dtype=float)
    vol_7d = c.pct_change(1).rolling(21, min_periods=9).std().to_numpy(dtype=float)
    fac_v = fac.to_numpy(dtype=float)
    mask_v = mask.to_numpy(dtype=bool)
    idx = c.index
    n_b, n_s = c.shape
    prev_l, prev_s = set(), set()
    prev_w = np.zeros(n_s)
    pnl = np.zeros(n_b)
    for t in range(n_b - 1):
        if idx[t] < EVAL_START:
            continue
        valid = mask_v[t] & np.isfinite(fac_v[t]) & np.isfinite(fwd_ret[t])
        vi = np.flatnonzero(valid)
        if len(vi) < 10:
            continue
        order = np.argsort(fac_v[t, vi])
        asc = vi[order]
        desc = asc[::-1]
        tk, bk = set(desc[:10].tolist()), set(asc[:10].tolist())
        nl = [s for s in prev_l if s in tk]
        for s in desc:
            if len(nl) >= 5:
                break
            if int(s) not in nl:
                nl.append(int(s))
        ns = [s for s in prev_s if s in bk and s not in nl]
        for s in asc:
            if len(ns) >= 5:
                break
            if int(s) not in ns and int(s) not in nl:
                ns.append(int(s))
        w = np.zeros(n_s)
        il = np.array([1.0 / max(1e-4, vol_7d[t, s]) if np.isfinite(vol_7d[t, s]) else 1.0 for s in nl])
        is_ = np.array([1.0 / max(1e-4, vol_7d[t, s]) if np.isfinite(vol_7d[t, s]) else 1.0 for s in ns])
        for s, wt in zip(nl, il / il.sum() * 0.5):
            w[s] = wt
        for s, wt in zip(ns, is_ / is_.sum() * 0.5):
            w[s] = -wt
        turn = float(np.abs(w - prev_w).sum())
        rs = np.nan_to_num(fwd_ret[t], nan=0.0)
        fs = np.nan_to_num(fwd_fr[t], nan=0.0)
        pnl[t] = float(np.dot(w, rs)) - float(np.dot(w, fs)) - turn * 0.0007
        prev_w, prev_l, prev_s = w, set(nl), set(ns)
    return pd.Series(pnl, index=idx).loc[lambda s: s.index >= EVAL_START].resample("1D").sum()


def main() -> None:
    p1 = load_universe_1h()
    p4 = resample_panel(p1, "4h")

    # 1. Direction 2 winner daily returns (strict 0.14%)
    d_cs = _cs_daily_series(p1)

    # 2. BTC / ETH daily returns for Beta check
    btc_d = p1.close["BTCUSDT"].resample("1D").last().pct_change().reindex(d_cs.index).fillna(0.0)
    eth_d = p1.close["ETHUSDT"].resample("1D").last().pct_change().reindex(d_cs.index).fillna(0.0)

    print(f"Dir2 (8h Top30 mom_14d, 0.14%): ret={d_cs.sum()*100:+.1f}%, corr_BTC={d_cs.corr(btc_d):+.3f}, corr_ETH={d_cs.corr(eth_d):+.3f}")

    # Check long leg vs short leg contribution in Dir2
    p8 = resample_panel(p1, "8h")
    fac = compute_factors(p8, 3)["mom_14d"]
    mask = build_pit_top_n_mask(p8.quote_vol, p8.close, 30, 30 * 3, 30 * 3)
    m_eq = simulate_ls_rotation(p8, fac, mask, 1, 5, 5, False, 0.0007, 3)
    m_vp = simulate_ls_rotation(p8, fac, mask, 1, 5, 5, True, 0.0007, 3)
    m_nb = simulate_ls_rotation(p8, fac, mask, 1, 5, 0, True, 0.0007, 3)
    print(f"Dir2 消融 (0.14% 严苛成本):")
    print(f"  无缓冲(buf=0) + VolParity: ret={m_nb['total_ret']*100:+.1f}%, mdd={m_nb['mdd']*100:+.1f}%, sr={m_nb['sharpe']:.2f}, trd/d={m_nb['trades_per_day']:.2f}, turn/d={m_nb['avg_daily_turnover']:.2f}")
    print(f"  有缓冲(buf=5) + 等权:       ret={m_eq['total_ret']*100:+.1f}%, mdd={m_eq['mdd']*100:+.1f}%, sr={m_eq['sharpe']:.2f}, trd/d={m_eq['trades_per_day']:.2f}, turn/d={m_eq['avg_daily_turnover']:.2f}")
    print(f"  有缓冲(buf=5) + VolParity:  ret={m_vp['total_ret']*100:+.1f}%, mdd={m_vp['mdd']*100:+.1f}%, sr={m_vp['sharpe']:.2f}, trd/d={m_vp['trades_per_day']:.2f}, turn/d={m_vp['avg_daily_turnover']:.2f}")


if __name__ == "__main__":
    main()
