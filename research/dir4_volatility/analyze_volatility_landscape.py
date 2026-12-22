"""Direction 4 Phase 1: 2-Year BTC/ETH Volatility Landscape & Options Feasibility Study.

Data sources:
- data/deribit_dvol_202412_2026.sqlite3 (hourly Deribit DVOL 30d IV)
- data/BTCUSDT_202412_2026_klines.sqlite3 (hourly Binance USDT perp klines)
- data/ETHUSDT_202412_2026_klines.sqlite3 (hourly Binance USDT perp klines)

Strict zero-future-leakage: all entry filters use data strictly <= entry_time.
"""

from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

DVOL_DB = Path("data/deribit_dvol_202412_2026.sqlite3")
START_EVAL_MS = int(datetime(2024, 12, 1, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)

REGIMES = [
    ("急跌熊 24.12-25.04", datetime(2024, 12, 1, tzinfo=timezone.utc), datetime(2025, 4, 10, tzinfo=timezone.utc)),
    ("暴涨牛 25.04-25.08", datetime(2025, 4, 10, tzinfo=timezone.utc), datetime(2025, 8, 25, tzinfo=timezone.utc)),
    ("阴跌前 25.08-25.12", datetime(2025, 8, 25, tzinfo=timezone.utc), datetime(2026, 1, 1, tzinfo=timezone.utc)),
    ("2026全年", datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2027, 1, 1, tzinfo=timezone.utc)),
]


# --- Pure-Python BSM helpers (r = 0, crypto forward/perp convention) ---
def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    """Acklam's rational approximation for inverse standard normal CDF."""
    if p <= 0.0:
        return -10.0
    if p >= 1.0:
        return 10.0
    a = (
        -3.969683028665376e01,
        2.209460984245205e02,
        -2.759285104469687e02,
        1.383577518672690e02,
        -3.066479806614716e01,
        2.506628277459239e00,
    )
    b = (
        -5.447609879822406e01,
        1.615858368580409e02,
        -1.556989798598866e02,
        6.680131188771972e01,
        -1.328068155288572e01,
    )
    c = (
        -7.784894002430293e-03,
        -3.223964580411365e-01,
        -2.400758277161838e00,
        -2.549732539343734e00,
        4.374664141464968e00,
        2.938163982698783e00,
    )
    d = (
        7.784695709041462e-03,
        3.224671290700398e-01,
        2.445134137142996e00,
        3.754408661907416e00,
    )
    plow = 0.02425
    phigh = 1.0 - plow
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
        )
    if p <= phigh:
        q = p - 0.5
        r = q * q
        return (
            (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q
            / (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)
        )
    q = math.sqrt(-2.0 * math.log(1.0 - p))
    return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
        (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
    )


def bsm_price(spot: float, strike: float, t_years: float, sigma: float, is_call: bool) -> float:
    if t_years <= 0.0 or sigma <= 0.0:
        return max(0.0, spot - strike) if is_call else max(0.0, strike - spot)
    vol_sqrt_t = sigma * math.sqrt(t_years)
    d1 = (math.log(spot / strike) + 0.5 * sigma * sigma * t_years) / vol_sqrt_t
    d2 = d1 - vol_sqrt_t
    if is_call:
        return spot * _norm_cdf(d1) - strike * _norm_cdf(d2)
    return strike * _norm_cdf(-d2) - spot * _norm_cdf(-d1)


def strike_from_delta(spot: float, t_years: float, sigma: float, abs_delta: float, is_call: bool) -> float:
    """Solve K such that |Delta(K)| = abs_delta (r = 0)."""
    vol_sqrt_t = sigma * math.sqrt(t_years)
    if is_call:
        d1 = _norm_ppf(abs_delta)
    else:
        d1 = _norm_ppf(1.0 - abs_delta)
    # d1 = (ln(S/K) + 0.5*sigma^2*T) / (sigma*sqrt(T)) => ln(K/S) = 0.5*sigma^2*T - d1*vol_sqrt_t
    return spot * math.exp(0.5 * sigma * sigma * t_years - d1 * vol_sqrt_t)


def mean(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def median(xs: list[float]) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    n = len(s)
    return s[n // 2] if n % 2 == 1 else 0.5 * (s[n // 2 - 1] + s[n // 2])


def quantile(xs: list[float], q: float) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    idx = max(0, min(len(s) - 1, int(q * (len(s) - 1))))
    return s[idx]


def stdev(xs: list[float]) -> float:
    if len(xs) < 2:
        return 0.0
    m = mean(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


@dataclass
class Bar:
    ts_ms: int
    dt: datetime
    close: float
    dvol: float
    log_ret: float
    rv_past_7d: float | None = None
    rv_past_14d: float | None = None
    rv_past_30d: float | None = None
    rv_fwd_7d: float | None = None
    rv_fwd_14d: float | None = None
    rv_fwd_30d: float | None = None
    dvol_pct_60d: float | None = None
    dvol_pct_90d: float | None = None
    rv7_pct_60d: float | None = None
    dvol_chg_24h: float | None = None


def load_aligned_bars(currency: str) -> list[Bar]:
    sym = f"{currency}USDT"
    k_con = sqlite3.connect(f"data/{sym}_202412_2026_klines.sqlite3")
    k_rows = k_con.execute("SELECT open_time_ms, close FROM klines_1h ORDER BY open_time_ms").fetchall()
    k_con.close()

    d_con = sqlite3.connect(DVOL_DB)
    d_rows = d_con.execute(
        "SELECT open_time_ms, close FROM dvol_1h WHERE currency = ? ORDER BY open_time_ms",
        (currency,),
    ).fetchall()
    d_con.close()

    d_map = {int(ts): float(c) for ts, c in d_rows}
    bars: list[Bar] = []
    prev_close: float | None = None
    for ts_ms, close in k_rows:
        ts_ms = int(ts_ms)
        close = float(close)
        if ts_ms not in d_map:
            continue
        lr = math.log(close / prev_close) if prev_close is not None else 0.0
        prev_close = close
        bars.append(
            Bar(
                ts_ms=ts_ms,
                dt=datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc),
                close=close,
                dvol=d_map[ts_ms],
                log_ret=lr,
            )
        )

    n = len(bars)
    lrs = [b.log_ret for b in bars]
    ann = math.sqrt(8760.0) * 100.0

    # Precompute prefix sums of lr and lr^2 for O(1) RV calculation
    ps1 = [0.0] * (n + 1)
    ps2 = [0.0] * (n + 1)
    for i, r in enumerate(lrs):
        ps1[i + 1] = ps1[i] + r
        ps2[i + 1] = ps2[i] + r * r

    def _rv_window(start_idx: int, end_idx: int) -> float:
        m = end_idx - start_idx
        if m < 2:
            return 0.0
        s1 = ps1[end_idx] - ps1[start_idx]
        s2 = ps2[end_idx] - ps2[start_idx]
        var = max(0.0, (s2 - (s1 * s1) / m) / (m - 1))
        return math.sqrt(var) * ann

    for i in range(n):
        if i >= 168:
            bars[i].rv_past_7d = _rv_window(i - 167, i + 1)
        if i >= 336:
            bars[i].rv_past_14d = _rv_window(i - 335, i + 1)
        if i >= 720:
            bars[i].rv_past_30d = _rv_window(i - 719, i + 1)
        if i + 168 < n:
            bars[i].rv_fwd_7d = _rv_window(i + 1, i + 169)
        if i + 336 < n:
            bars[i].rv_fwd_14d = _rv_window(i + 1, i + 337)
        if i + 720 < n:
            bars[i].rv_fwd_30d = _rv_window(i + 1, i + 721)
        if i >= 24:
            bars[i].dvol_chg_24h = bars[i].dvol - bars[i - 24].dvol

    # Rolling percentiles (sample every hour against past 60d/90d daily snapshots for speed & smoothness)
    dvols = [b.dvol for b in bars]
    rv7s = [b.rv_past_7d for b in bars]
    for i in range(n):
        if i >= 60 * 24:
            w = dvols[i - 60 * 24 : i + 1 : 6]
            bars[i].dvol_pct_60d = sum(1 for x in w if x <= dvols[i]) / len(w)
        if i >= 90 * 24:
            w = dvols[i - 90 * 24 : i + 1 : 6]
            bars[i].dvol_pct_90d = sum(1 for x in w if x <= dvols[i]) / len(w)
        if i >= 60 * 24 + 168:
            w_rv = [x for x in rv7s[i - 60 * 24 : i + 1 : 6] if x is not None]
            if w_rv and rv7s[i] is not None:
                bars[i].rv7_pct_60d = sum(1 for x in w_rv if x <= rv7s[i]) / len(w_rv)

    return bars


def regime_of(dt: datetime) -> str:
    for name, t0, t1 in REGIMES:
        if t0 <= dt < t1:
            return name
    return "Other"


def analyze_vrp(currency: str, bars: list[Bar]) -> None:
    print(f"\n==================== {currency}: 一、IV (DVOL) vs 实际波动率 (RV) 全景画像 ====================")
    eval_bars = [b for b in bars if b.ts_ms >= START_EVAL_MS and b.dt.hour == 8]  # daily 08:00 UTC
    print(f"日频样本 (08:00 UTC): {len(eval_bars)} 天 ({eval_bars[0].dt.strftime('%Y-%m-%d')} ~ {eval_bars[-1].dt.strftime('%Y-%m-%d')})")

    def _summarize(label: str, subset: list[Bar]) -> None:
        dv = [b.dvol for b in subset]
        r30 = [b.rv_fwd_30d for b in subset if b.rv_fwd_30d is not None]
        vrp30 = [b.dvol - b.rv_fwd_30d for b in subset if b.rv_fwd_30d is not None]
        vrp7 = [b.dvol - b.rv_fwd_7d for b in subset if b.rv_fwd_7d is not None]
        pos30 = sum(1 for x in vrp30 if x > 0) / len(vrp30) * 100 if vrp30 else 0.0
        pos7 = sum(1 for x in vrp7 if x > 0) / len(vrp7) * 100 if vrp7 else 0.0
        print(
            f"  {label:<18} | N={len(subset):3d} | DVOL均={mean(dv):5.1f} (P10={quantile(dv,0.1):4.1f}, P90={quantile(dv,0.9):4.1f}) "
            f"| RV30均={mean(r30):5.1f} | VRP30均={mean(vrp30):+5.1f} (中位{median(vrp30):+5.1f}, 正占比{pos30:5.1f}%) "
            f"| VRP7均={mean(vrp7):+5.1f} (正占比{pos7:5.1f}%)"
        )

    _summarize("全周期", eval_bars)
    for name, t0, t1 in REGIMES:
        sub = [b for b in eval_bars if t0 <= b.dt < t1]
        if sub:
            _summarize(name, sub)


def analyze_route_a_long_straddle(currency: str, bars: list[Bar]) -> None:
    print(f"\n==================== {currency}: 二、路线 A — 买方赌变盘 (7d / 14d ATM 跨式 Straddle) ====================")
    # Non-overlapping entries checked daily at 08:00 UTC
    idx_by_ts = {b.ts_ms: i for i, b in enumerate(bars)}

    configs = [
        ("基准: 每周五无脑买 7d", 7, lambda b: b.dt.weekday() == 4),
        ("7d | DVOL <= 60d P20", 7, lambda b: b.dvol_pct_60d is not None and b.dvol_pct_60d <= 0.20),
        ("7d | DVOL <= 90d P15", 7, lambda b: b.dvol_pct_90d is not None and b.dvol_pct_90d <= 0.15),
        ("7d | IV倒挂 (DVOL < RV7)", 7, lambda b: b.rv_past_7d is not None and b.dvol < b.rv_past_7d),
        ("7d | RV7 <= 60d P20 (实波压缩)", 7, lambda b: b.rv7_pct_60d is not None and b.rv7_pct_60d <= 0.20),
        ("7d | 双压缩 (IV&RV7<=P25)", 7, lambda b: b.dvol_pct_60d is not None and b.rv7_pct_60d is not None and b.dvol_pct_60d <= 0.25 and b.rv7_pct_60d <= 0.25),
        ("14d | 基准每两周买", 14, lambda b: b.dt.weekday() == 4),
        ("14d | DVOL <= 60d P20", 14, lambda b: b.dvol_pct_60d is not None and b.dvol_pct_60d <= 0.20),
        ("14d | 双压缩 (IV&RV7<=P25)", 14, lambda b: b.dvol_pct_60d is not None and b.rv7_pct_60d is not None and b.dvol_pct_60d <= 0.25 and b.rv7_pct_60d <= 0.25),
    ]

    for label, days, cond in configs:
        trades_0: list[float] = []
        trades_3: list[float] = []
        trades_tp50_3: list[float] = []
        abs_moves: list[float] = []
        next_allowed_i = 0
        horizon_h = days * 24

        for i, b in enumerate(bars):
            if b.ts_ms < START_EVAL_MS or b.dt.hour != 8:
                continue
            if i < next_allowed_i or i + horizon_h >= len(bars):
                continue
            if not cond(b):
                continue

            spot0 = b.close
            sigma0 = b.dvol / 100.0
            t0 = days / 365.0
            # ATM straddle premium (call + put at K = spot0)
            prem0 = bsm_price(spot0, spot0, t0, sigma0, True) + bsm_price(spot0, spot0, t0, sigma0, False)
            spot_end = bars[i + horizon_h].close
            payoff_end = abs(spot_end - spot0)

            ret0 = (payoff_end - prem0) / prem0
            # With 3% spread+fee penalty on entry (and 0% on cash-settled expiry)
            cost_entry = prem0 * 1.03
            ret3 = (payoff_end - cost_entry) / cost_entry

            # Check daily MTM +50% take-profit (with 3% entry + 3% exit spread)
            tp_ret = ret3
            for d in range(1, days):
                bd = bars[i + d * 24]
                rem_t = (days - d) / 365.0
                mtm = bsm_price(bd.close, spot0, rem_t, bd.dvol / 100.0, True) + bsm_price(
                    bd.close, spot0, rem_t, bd.dvol / 100.0, False
                )
                net_exit = mtm * 0.97
                if (net_exit - cost_entry) / cost_entry >= 0.50:
                    tp_ret = (net_exit - cost_entry) / cost_entry
                    break

            trades_0.append(ret0)
            trades_3.append(ret3)
            trades_tp50_3.append(tp_ret)
            abs_moves.append(abs(spot_end / spot0 - 1.0) * 100.0)
            next_allowed_i = i + horizon_h

        if not trades_0:
            print(f"  {label:<32} | 无信号")
            continue

        def _pf(rs: list[float]) -> float:
            g = sum(x for x in rs if x > 0)
            l = -sum(x for x in rs if x < 0)
            return g / l if l > 0 else 99.9

        wr0 = sum(1 for x in trades_0 if x > 0) / len(trades_0) * 100
        wr3 = sum(1 for x in trades_3 if x > 0) / len(trades_3) * 100
        wr_tp = sum(1 for x in trades_tp50_3 if x > 0) / len(trades_tp50_3) * 100
        print(
            f"  {label:<32} | N={len(trades_0):3d} | 均|涨跌|={mean(abs_moves):4.1f}% "
            f"| 0%成本: 胜{wr0:4.1f}% 均{mean(trades_0)*100:+6.1f}% PF={_pf(trades_0):.2f} "
            f"| 3%成本: 均{mean(trades_3)*100:+6.1f}% PF={_pf(trades_3):.2f} "
            f"| +50%止盈(3%): 胜{wr_tp:4.1f}% 均{mean(trades_tp50_3)*100:+6.1f}% PF={_pf(trades_tp50_3):.2f}"
        )


def analyze_route_b_iron_condor(currency: str, bars: list[Bar]) -> list[tuple[datetime, float]]:
    print(f"\n==================== {currency}: 三、路线 B — 卖方带保护腿收租 (周度铁鹰 Iron Condor) ====================")
    print("  说明: 每周五 08:00 UTC 卖 7d OTM 宽跨 + 买虚值保护腿(锁死最大亏损), 保护腿额外加 +4 vol pts 模拟加密偏度(保守).")
    print("  收益口径: 以 100% 最大亏损保证金 (WingWidth - NetCredit) 为本金分母, 零爆仓风险.")

    configs = [
        ("IC 20D/5D (无过滤)", 0.20, 0.05, lambda b: True),
        ("IC 15D/5D (无过滤)", 0.15, 0.05, lambda b: True),
        ("IC 25D/10D (无过滤)", 0.25, 0.10, lambda b: True),
        ("IC 20D/5D | DVOL>=RV7 (避急跌)", 0.20, 0.05, lambda b: b.rv_past_7d is not None and b.dvol >= b.rv_past_7d),
        ("IC 20D/5D | DVOL>=P25 (避低波)", 0.20, 0.05, lambda b: b.dvol_pct_60d is not None and b.dvol_pct_60d >= 0.25),
        ("IC 15D/5D | DVOL>=RV7", 0.15, 0.05, lambda b: b.rv_past_7d is not None and b.dvol >= b.rv_past_7d),
    ]

    ref_weekly_series: list[tuple[datetime, float]] = []

    for label, d_short, d_long, cond in configs:
        horizon_h = 7 * 24
        wk_rets_0: list[float] = []
        wk_rets_4: list[float] = []
        wk_rets_8: list[float] = []
        wk_regimes: dict[str, list[float]] = {r[0]: [] for r in REGIMES}
        full_win_cnt = 0
        max_loss_cnt = 0

        for i, b in enumerate(bars):
            if b.ts_ms < START_EVAL_MS or b.dt.weekday() != 4 or b.dt.hour != 8:
                continue
            if i + horizon_h >= len(bars):
                continue
            if not cond(b):
                continue

            s0 = b.close
            sig_s = b.dvol / 100.0
            sig_l = (b.dvol + 4.0) / 100.0  # Conservative smile/skew penalty on protective wings
            t0 = 7.0 / 365.0

            kc_s = strike_from_delta(s0, t0, sig_s, d_short, True)
            kc_l = strike_from_delta(s0, t0, sig_l, d_long, True)
            kp_s = strike_from_delta(s0, t0, sig_s, d_short, False)
            kp_l = strike_from_delta(s0, t0, sig_l, d_long, False)

            c_short = bsm_price(s0, kc_s, t0, sig_s, True)
            c_long = bsm_price(s0, kc_l, t0, sig_l, True)
            p_short = bsm_price(s0, kp_s, t0, sig_s, False)
            p_long = bsm_price(s0, kp_l, t0, sig_l, False)

            gross_credit = (c_short - c_long) + (p_short - p_long)
            wing_width = max(kc_l - kc_s, kp_s - kp_l)
            if gross_credit <= 0 or wing_width <= gross_credit:
                continue

            s_end = bars[i + horizon_h].close
            # Expiry settlement loss on call spread + put spread
            call_loss = max(0.0, min(s_end - kc_s, kc_l - kc_s))
            put_loss = max(0.0, min(kp_s - s_end, kp_s - kp_l))
            tot_loss = call_loss + put_loss

            if tot_loss == 0.0:
                full_win_cnt += 1
            if tot_loss >= wing_width * 0.99:
                max_loss_cnt += 1

            margin = wing_width - gross_credit
            # Cost models: 0%, 4% of gross credit (maker), 8% of gross credit (retail spread+fee)
            pnl_0 = gross_credit - tot_loss
            pnl_4 = gross_credit * 0.96 - tot_loss
            pnl_8 = gross_credit * 0.92 - tot_loss

            r0 = pnl_0 / margin
            r4 = pnl_4 / margin
            r8 = pnl_8 / margin
            wk_rets_0.append(r0)
            wk_rets_4.append(r4)
            wk_rets_8.append(r8)
            reg = regime_of(b.dt)
            if reg in wk_regimes:
                wk_regimes[reg].append(r4)
            if label == "IC 20D/5D (无过滤)":
                ref_weekly_series.append((b.dt, r4))

        def _stats(rs: list[float]) -> tuple[float, float, float, float]:
            eq = 1.0
            peak = 1.0
            mdd = 0.0
            for r in rs:
                eq *= 1.0 + r
                peak = max(peak, eq)
                mdd = min(mdd, eq / peak - 1.0)
            g = sum(x for x in rs if x > 0)
            l = -sum(x for x in rs if x < 0)
            pf = g / l if l > 0 else 99.9
            return sum(rs) * 100.0, (eq - 1.0) * 100.0, mdd * 100.0, pf

        s0_sum, s0_cmp, s0_mdd, s0_pf = _stats(wk_rets_0)
        s4_sum, s4_cmp, s4_mdd, s4_pf = _stats(wk_rets_4)
        s8_sum, s8_cmp, s8_mdd, s8_pf = _stats(wk_rets_8)
        wr_full = full_win_cnt / len(wk_rets_0) * 100 if wk_rets_0 else 0.0
        wr_pos = sum(1 for x in wk_rets_4 if x > 0) / len(wk_rets_4) * 100 if wk_rets_4 else 0.0
        worst_w = min(wk_rets_4) * 100 if wk_rets_4 else 0.0
        reg_str = " | ".join(f"{k.split()[0]}:{sum(v)*100:+.1f}%" for k, v in wk_regimes.items())
        print(
            f"  {label:<28} | N={len(wk_rets_0):3d} 全收{wr_full:4.1f}% 胜{wr_pos:4.1f}% 穿腿{max_loss_cnt:2d}次 最差周{worst_w:+5.1f}%"
            f"\n      0%扣费: 2年单利{s0_sum:+6.1f}% 复利{s0_cmp:+6.1f}% MDD{s0_mdd:6.1f}% PF={s0_pf:.2f}"
            f"\n      4%扣费: 2年单利{s4_sum:+6.1f}% 复利{s4_cmp:+6.1f}% MDD{s4_mdd:6.1f}% PF={s4_pf:.2f}  [{reg_str}]"
            f"\n      8%扣费: 2年单利{s8_sum:+6.1f}% 复利{s8_cmp:+6.1f}% MDD{s8_mdd:6.1f}% PF={s8_pf:.2f}"
        )

    return ref_weekly_series


def analyze_route_c_dvol_factor(currency: str, bars: list[Bar]) -> None:
    print(f"\n==================== {currency}: 四、路线 C — DVOL 作为永续合约因子的前瞻统计 ====================")
    eval_bars = [b for b in bars if b.ts_ms >= START_EVAL_MS and b.dt.hour == 8]
    idx_by_ts = {b.ts_ms: i for i, b in enumerate(bars)}

    groups = [
        ("DVOL 极低 (<= 60d P15)", lambda b: b.dvol_pct_60d is not None and b.dvol_pct_60d <= 0.15),
        ("DVOL 中性 (P30~P70)", lambda b: b.dvol_pct_60d is not None and 0.30 <= b.dvol_pct_60d <= 0.70),
        ("DVOL 极高 (>= 60d P85)", lambda b: b.dvol_pct_60d is not None and b.dvol_pct_60d >= 0.85),
        ("DVOL 24h急飙 (>= +8 vol)", lambda b: b.dvol_chg_24h is not None and b.dvol_chg_24h >= 8.0),
        ("DVOL 24h急飙 (>= +12 vol)", lambda b: b.dvol_chg_24h is not None and b.dvol_chg_24h >= 12.0),
        ("IV 深度倒挂 (DVOL - RV7 < -10)", lambda b: b.rv_past_7d is not None and (b.dvol - b.rv_past_7d) < -10.0),
    ]

    for label, cond in groups:
        fwd_rets_7d: list[float] = []
        fwd_abs_7d: list[float] = []
        fwd_rv_7d: list[float] = []
        for b in eval_bars:
            if not cond(b):
                continue
            i = idx_by_ts[b.ts_ms]
            if i + 168 >= len(bars) or b.rv_fwd_7d is None:
                continue
            r7 = (bars[i + 168].close / b.close - 1.0) * 100.0
            fwd_rets_7d.append(r7)
            fwd_abs_7d.append(abs(r7))
            fwd_rv_7d.append(b.rv_fwd_7d)
        if not fwd_rets_7d:
            print(f"  {label:<32} | N=0")
            continue
        up_pct = sum(1 for x in fwd_rets_7d if x > 0) / len(fwd_rets_7d) * 100
        print(
            f"  {label:<32} | N={len(fwd_rets_7d):3d} | 未来7d均涨跌={mean(fwd_rets_7d):+6.2f}% (上涨占比{up_pct:4.1f}%) "
            f"| 均|波动|={mean(fwd_abs_7d):5.2f}% | 未来7d RV={mean(fwd_rv_7d):5.1f}"
        )


def main() -> None:
    for cur in ("BTC", "ETH"):
        bars = load_aligned_bars(cur)
        print(f"\n###########################################################################")
        print(f"# {cur} 对齐样本: {len(bars)} 小时 ({bars[0].dt.strftime('%Y-%m-%d')} ~ {bars[-1].dt.strftime('%Y-%m-%d')})")
        print(f"###########################################################################")
        analyze_vrp(cur, bars)
        analyze_route_a_long_straddle(cur, bars)
        analyze_route_b_iron_condor(cur, bars)
        analyze_route_c_dvol_factor(cur, bars)


if __name__ == "__main__":
    main()
