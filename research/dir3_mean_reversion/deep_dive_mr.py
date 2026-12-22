"""方向 3 深度验证：检验 4 个核心改进假设能否让「带硬止损的均值回归」在两年全周期跑出稳定正期望。

四大假设：
    H1. 大周期顺势 + 小周期回归（日线 EMA50/200 过滤方向，只顺大势吃回调/反抽）
    H2. 止跌/滞涨确认后再进场（不裸接飞刀，等次根 1h 反向收线或长影线拒绝再进）
    H3. 拉大周期至 4h（稀释手续费、扩大目标至 2.5%~5%，对比 Maker 0.04% vs Taker 0.10%）
    H4. 被动挂限价单吃插针（Maker 0.04%：在 1h 均线下方/上方 k*ATR 挂限价单，接住恐慌盘后吃反弹）

用法：
    uv run python research/dir3_mean_reversion/deep_dive_mr.py
"""

from __future__ import annotations

from bisect import bisect_left
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
import math
from pathlib import Path
import sqlite3

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "data"

START_MS = int(datetime(2024, 12, 1, 0, 0, tzinfo=UTC).timestamp() * 1000)
Y2026_MS = int(datetime(2026, 1, 1, 0, 0, tzinfo=UTC).timestamp() * 1000)
CHOP_START_MS = int(datetime(2025, 10, 12, 0, 0, tzinfo=UTC).timestamp() * 1000)
CHOP_END_MS = int(datetime(2026, 1, 27, 23, 59, tzinfo=UTC).timestamp() * 1000)

DBS = {
    "ETHUSDT": DATA_DIR / "ETHUSDT_202412_2026_klines.sqlite3",
    "BTCUSDT": DATA_DIR / "BTCUSDT_202412_2026_klines.sqlite3",
    "ZECUSDT": DATA_DIR / "ZECUSDT_202412_2026_klines.sqlite3",
}


@dataclass(slots=True)
class Trade:
    entry_ms: int
    exit_ms: int
    side: int
    pnl: float
    reason: str


def load_coin(symbol: str) -> tuple[list[tuple], list[int], list[tuple]]:
    uri = f"{DBS[symbol].resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=10)) as db:
        h1 = db.execute(
            "SELECT open_time_ms, close_time_ms, open, high, low, close, volume_usdt "
            "FROM klines_1h ORDER BY open_time_ms"
        ).fetchall()
        m1 = db.execute(
            "SELECT open_time_ms, open, high, low, close "
            "FROM klines_1m ORDER BY open_time_ms"
        ).fetchall()
    return h1, [r[0] for r in m1], m1


def agg_bars(h1: list[tuple], hours: int) -> list[tuple]:
    step_ms = hours * 3_600_000
    out: list[tuple] = []
    i = 0
    n = len(h1)
    while i < n:
        b = (h1[i][0] // step_ms) * step_ms
        o = h1[i][2]
        hi = h1[i][3]
        lo = h1[i][4]
        cl = h1[i][5]
        vol = 0.0
        j = i
        while j < n and (h1[j][0] // step_ms) * step_ms == b:
            if h1[j][3] > hi:
                hi = h1[j][3]
            if h1[j][4] < lo:
                lo = h1[j][4]
            cl = h1[j][5]
            vol += h1[j][6]
            j += 1
        out.append((b, h1[j - 1][1], o, hi, lo, cl, vol))
        i = j
    return out


def calc_ema(vals: list[float], span: int) -> list[float]:
    k = 2.0 / (span + 1.0)
    out = [vals[0]]
    for x in vals[1:]:
        out.append(x * k + out[-1] * (1.0 - k))
    return out


def calc_atr(bars: list[tuple], period: int = 14) -> list[float]:
    n = len(bars)
    out = [math.nan] * n
    tr_s = 0.0
    for i in range(1, n):
        hi, lo, pc = bars[i][3], bars[i][4], bars[i - 1][5]
        tr = max(hi - lo, abs(hi - pc), abs(lo - pc))
        if i <= period:
            tr_s += tr
            if i == period:
                out[i] = tr_s / period
        else:
            out[i] = (out[i - 1] * (period - 1) + tr) / period
    return out


def calc_ma_std(closes: list[float], period: int = 20) -> tuple[list[float], list[float]]:
    n = len(closes)
    ma = [math.nan] * n
    sd = [math.nan] * n
    s = 0.0
    s2 = 0.0
    for i, c in enumerate(closes):
        s += c
        s2 += c * c
        if i >= period:
            old = closes[i - period]
            s -= old
            s2 -= old * old
        if i >= period - 1:
            m = s / period
            ma[i] = m
            sd[i] = math.sqrt(max(0.0, s2 / period - m * m))
    return ma, sd


def calc_rsi(closes: list[float], period: int) -> list[float]:
    n = len(closes)
    out = [math.nan] * n
    ag = 0.0
    al = 0.0
    for i in range(1, n):
        d = closes[i] - closes[i - 1]
        g = d if d > 0 else 0.0
        l = -d if d < 0 else 0.0
        if i <= period:
            ag += g
            al += l
            if i == period:
                ag /= period
                al /= period
                rs = ag / al if al > 1e-12 else 999.0
                out[i] = 100.0 - 100.0 / (1.0 + rs)
        else:
            ag = (ag * (period - 1) + g) / period
            al = (al * (period - 1) + l) / period
            rs = ag / al if al > 1e-12 else 999.0
            out[i] = 100.0 - 100.0 / (1.0 + rs)
    return out


def sim_1m_exit(
    m1_ts: list[int],
    m1: list[tuple],
    entry_ms: int,
    entry_price: float,
    side: int,
    sl_price: float,
    tp_price: float,
    max_hold_min: int,
    fee_open: float,
    fee_tp: float,
    fee_sl: float,
) -> Trade:
    idx = bisect_left(m1_ts, entry_ms)
    end_idx = min(len(m1), idx + max_hold_min)
    if idx >= len(m1):
        return Trade(entry_ms, entry_ms, side, -(fee_open + fee_sl), "eof")
    for j in range(idx, end_idx):
        t_ms, _, hi, lo, _ = m1[j]
        if side == 1:
            if lo <= sl_price:
                return Trade(entry_ms, t_ms, side, (sl_price / entry_price - 1.0) - fee_open - fee_sl, "sl")
            if hi >= tp_price:
                return Trade(entry_ms, t_ms, side, (tp_price / entry_price - 1.0) - fee_open - fee_tp, "tp")
        else:
            if hi >= sl_price:
                return Trade(entry_ms, t_ms, side, (1.0 - sl_price / entry_price) - fee_open - fee_sl, "sl")
            if lo <= tp_price:
                return Trade(entry_ms, t_ms, side, (1.0 - tp_price / entry_price) - fee_open - fee_tp, "tp")
    last = m1[end_idx - 1]
    raw = (last[4] / entry_price - 1.0) if side == 1 else (1.0 - last[4] / entry_price)
    return Trade(entry_ms, last[0], side, raw - fee_open - fee_sl, "timeout")


def summarize(trades: list[Trade]) -> dict:
    if not trades:
        return {"n": 0, "wr": 0.0, "net": 0.0, "pf": 0.0, "dd": 0.0, "net25": 0.0, "net26": 0.0, "chop": 0.0}
    wins = sum(t.pnl for t in trades if t.pnl > 0)
    losses = -sum(t.pnl for t in trades if t.pnl < 0)
    wc = sum(1 for t in trades if t.pnl > 0)
    net = sum(t.pnl for t in trades)
    pf = wins / losses if losses > 1e-12 else 9.99
    eq = peak = dd_min = 0.0
    for t in trades:
        eq += t.pnl
        if eq > peak:
            peak = eq
        if eq - peak < dd_min:
            dd_min = eq - peak
    return {
        "n": len(trades),
        "wr": wc / len(trades),
        "net": net,
        "pf": pf,
        "dd": dd_min,
        "net25": sum(t.pnl for t in trades if t.entry_ms < Y2026_MS),
        "net26": sum(t.pnl for t in trades if t.entry_ms >= Y2026_MS),
        "chop": sum(t.pnl for t in trades if CHOP_START_MS <= t.entry_ms <= CHOP_END_MS),
    }


def h1_trend_aligned_mr(h1: list[tuple], m1_ts: list[int], m1: list[tuple], sl_pct: float, z_thr: float) -> list[Trade]:
    """H1: 大周期顺势（1h EMA240 = 10日均线）+ 小周期 1h BB 回调回归（只顺大势接回调）。"""
    closes = [r[5] for r in h1]
    ma20, sd20 = calc_ma_std(closes, 20)
    ema240 = calc_ema(closes, 240)
    trades: list[Trade] = []
    next_free = 0
    for i in range(250, len(h1) - 1):
        entry_ms = h1[i + 1][0]
        if entry_ms < START_MS or entry_ms < next_free:
            continue
        if math.isnan(ma20[i]) or sd20[i] <= 1e-12:
            continue
        c = closes[i]
        z = (c - ma20[i]) / sd20[i]
        side = 0
        if c > ema240[i] and z <= -z_thr:
            side = 1
        elif c < ema240[i] and z >= z_thr:
            side = -1
        if side == 0:
            continue
        sl_p = c * (1.0 - sl_pct) if side == 1 else c * (1.0 + sl_pct)
        tp_p = ma20[i]
        tr = sim_1m_exit(m1_ts, m1, entry_ms, c, side, sl_p, tp_p, 24 * 60, 0.0005, 0.0002, 0.0005)
        trades.append(tr)
        next_free = tr.exit_ms + 60_000
    return trades


def h2_confirmed_reversal(h1: list[tuple], m1_ts: list[int], m1: list[tuple], z_thr: float, sl_buf: float, rr: float) -> list[Trade]:
    """H2: 先出现 Z >= z_thr 极端偏离，等下一根 1h 反向收线（确认止跌/滞涨）再进场，止损放前两根极值外。"""
    closes = [r[5] for r in h1]
    ma20, sd20 = calc_ma_std(closes, 20)
    trades: list[Trade] = []
    next_free = 0
    for i in range(25, len(h1) - 1):
        entry_ms = h1[i + 1][0]
        if entry_ms < START_MS or entry_ms < next_free:
            continue
        if math.isnan(ma20[i - 1]) or sd20[i - 1] <= 1e-12:
            continue
        prev_z = (closes[i - 1] - ma20[i - 1]) / sd20[i - 1]
        _, _, o, hi, lo, cl, _ = h1[i]
        side = 0
        if prev_z <= -z_thr and cl > o and cl > closes[i - 1]:
            side = 1
            sl_p = min(lo, h1[i - 1][4]) * (1.0 - sl_buf)
        elif prev_z >= z_thr and cl < o and cl < closes[i - 1]:
            side = -1
            sl_p = max(hi, h1[i - 1][3]) * (1.0 + sl_buf)
        if side == 0:
            continue
        risk = abs(cl - sl_p) / cl
        if risk < 0.004 or risk > 0.04:
            continue
        tp_p = cl * (1.0 + risk * rr) if side == 1 else cl * (1.0 - risk * rr)
        tr = sim_1m_exit(m1_ts, m1, entry_ms, cl, side, sl_p, tp_p, 24 * 60, 0.0005, 0.0002, 0.0005)
        trades.append(tr)
        next_free = tr.exit_ms + 60_000
    return trades


def h3_4h_swing_mr(
    h4: list[tuple], m1_ts: list[int], m1: list[tuple],
    mode: str, sl_pct: float, tp_pct: float, fee_open: float
) -> list[Trade]:
    """H3: 4h 大周期均值回归（Z-Score / RSI6 / 连续4根同向大K线回归），稀释手续费。"""
    closes = [r[5] for r in h4]
    ma20, sd20 = calc_ma_std(closes, 20)
    rsi6 = calc_rsi(closes, 6)
    ema60 = calc_ema(closes, 60)  # 10-day EMA on 4h
    trades: list[Trade] = []
    next_free = 0
    for i in range(65, len(h4) - 1):
        entry_ms = h4[i + 1][0]
        if entry_ms < START_MS or entry_ms < next_free:
            continue
        c = closes[i]
        side = 0
        tp_p = 0.0
        if mode == "bb2.2":
            if sd20[i] <= 1e-12:
                continue
            z = (c - ma20[i]) / sd20[i]
            if z <= -2.2:
                side = 1
                tp_p = ma20[i]
            elif z >= 2.2:
                side = -1
                tp_p = ma20[i]
        elif mode == "bb2.0_trend":
            if sd20[i] <= 1e-12:
                continue
            z = (c - ma20[i]) / sd20[i]
            if c > ema60[i] and z <= -1.8:
                side = 1
                tp_p = ma20[i]
            elif c < ema60[i] and z >= 1.8:
                side = -1
                tp_p = ma20[i]
        elif mode == "rsi6":
            r = rsi6[i]
            if r <= 15:
                side = 1
                tp_p = c * (1.0 + tp_pct)
            elif r >= 85:
                side = -1
                tp_p = c * (1.0 - tp_pct)
        elif mode == "3bar_exhaust":
            # 3 consecutive 4h bars in same direction with total move >= 1.5 * tp_pct
            o3 = h4[i - 2][2]
            move = c / o3 - 1.0
            all_dn = all(h4[k][5] < h4[k][2] for k in (i - 2, i - 1, i))
            all_up = all(h4[k][5] > h4[k][2] for k in (i - 2, i - 1, i))
            if all_dn and move <= -tp_pct * 1.5:
                side = 1
                tp_p = c * (1.0 + tp_pct)
            elif all_up and move >= tp_pct * 1.5:
                side = -1
                tp_p = c * (1.0 - tp_pct)
        if side == 0:
            continue
        sl_p = c * (1.0 - sl_pct) if side == 1 else c * (1.0 + sl_pct)
        tr = sim_1m_exit(m1_ts, m1, entry_ms, c, side, sl_p, tp_p, 72 * 60, fee_open, 0.0002, 0.0005)
        trades.append(tr)
        next_free = tr.exit_ms + 60_000
    return trades


def h4_passive_limit_catcher(
    h1: list[tuple], m1_ts: list[int], m1: list[tuple],
    atr_k: float, tp_atr: float, sl_atr: float, only_side: int = 0
) -> list[Trade]:
    """H4: 被动挂 Maker 限价单接插针！
    每整点基于已收盘的 1h MA20 与 ATR14，在下一小时内挂限价买单 `MA20 - atr_k * ATR` 与限价卖单 `MA20 + atr_k * ATR`；
    用 1m K 线精确判断是否成交（Maker 0.02% 进场 + Maker 0.02% 限价止盈，硬止损按 Taker 0.05% 计）。
    """
    closes = [r[5] for r in h1]
    ma20, _ = calc_ma_std(closes, 20)
    atr14 = calc_atr(h1, 14)
    trades: list[Trade] = []
    next_free = 0

    for i in range(25, len(h1) - 1):
        bar_start = h1[i + 1][0]
        bar_end = bar_start + 3_600_000
        if bar_start < START_MS or bar_start < next_free:
            continue
        m, a = ma20[i], atr14[i]
        if math.isnan(m) or math.isnan(a) or a <= 0:
            continue
        buy_lim = m - atr_k * a
        sell_lim = m + atr_k * a

        # Quick check using 1h bar high/low before scanning 1m
        _, _, _, h1_hi, h1_lo, _, _ = h1[i + 1]
        can_buy = (only_side >= 0) and (h1_lo <= buy_lim)
        can_sell = (only_side <= 0) and (h1_hi >= sell_lim)
        if not can_buy and not can_sell:
            continue

        idx = bisect_left(m1_ts, bar_start)
        fill_ms = -1
        side = 0
        entry_p = 0.0
        while idx < len(m1) and m1[idx][0] < bar_end:
            t_ms, _, hi, lo, _ = m1[idx]
            if t_ms < next_free:
                idx += 1
                continue
            if can_buy and lo <= buy_lim:
                fill_ms = t_ms + 60_000  # conservative: exit checked from next 1m bar
                side = 1
                entry_p = buy_lim
                break
            if can_sell and hi >= sell_lim:
                fill_ms = t_ms + 60_000
                side = -1
                entry_p = sell_lim
                break
            idx += 1

        if side == 0:
            continue
        sl_p = entry_p - sl_atr * a if side == 1 else entry_p + sl_atr * a
        tp_p = entry_p + tp_atr * a if side == 1 else entry_p - tp_atr * a
        tr = sim_1m_exit(m1_ts, m1, fill_ms, entry_p, side, sl_p, tp_p, 12 * 60, 0.0002, 0.0002, 0.0005)
        trades.append(tr)
        next_free = tr.exit_ms + 60_000
    return trades


def main() -> None:
    hdr = f"{'假设与配置':<38} {'笔数':>5} {'胜率':>6} {'两年净利':>8} {'PF':>5} {'最大回撤':>8} {'2025段':>8} {'2026段':>8} {'106d震荡':>8}"
    for sym in ["ETHUSDT", "BTCUSDT", "ZECUSDT"]:
        print("\n" + "=" * len(hdr))
        print(f"标的：{sym}（1m 逐分钟精确成交与止盈止损，单利 1.0x 名义仓位）")
        print("=" * len(hdr))
        print(hdr)
        print("-" * len(hdr))
        h1, m1_ts, m1 = load_coin(sym)
        h4 = agg_bars(h1, 4)

        sl1h = 0.030 if sym == "ZECUSDT" else 0.020
        sl4h = 0.050 if sym == "ZECUSDT" else 0.030
        tp4h = 0.040 if sym == "ZECUSDT" else 0.025

        tests: list[tuple[str, list[Trade]]] = [
            # H1: Higher TF trend aligned
            ("H1a. 1h顺EMA240回调 BB Z>=2.0", h1_trend_aligned_mr(h1, m1_ts, m1, sl1h, 2.0)),
            ("H1b. 1h顺EMA240回调 BB Z>=2.5", h1_trend_aligned_mr(h1, m1_ts, m1, sl1h, 2.5)),
            # H2: Confirmed reversal
            ("H2a. 1h Z>=2.2+次根反向确认(RR1.2)", h2_confirmed_reversal(h1, m1_ts, m1, 2.2, 0.002, 1.2)),
            ("H2b. 1h Z>=2.5+次根反向确认(RR1.5)", h2_confirmed_reversal(h1, m1_ts, m1, 2.5, 0.002, 1.5)),
            # H3: 4h swing MR
            ("H3a. 4h BB Z>=2.2->MA20(Taker)", h3_4h_swing_mr(h4, m1_ts, m1, "bb2.2", sl4h, tp4h, 0.0005)),
            ("H3b. 4h顺EMA60回调 BB Z>=1.8", h3_4h_swing_mr(h4, m1_ts, m1, "bb2.0_trend", sl4h, tp4h, 0.0005)),
            ("H3c. 4h RSI6 15/85(Taker)", h3_4h_swing_mr(h4, m1_ts, m1, "rsi6", sl4h, tp4h, 0.0005)),
            ("H3d. 4h三连大K衰竭反手(Taker)", h3_4h_swing_mr(h4, m1_ts, m1, "3bar_exhaust", sl4h, tp4h, 0.0005)),
            # H4: Passive Maker limit catcher
            ("H4a. 挂Maker接针 2.5ATR(TP1.5/SL2.0)", h4_passive_limit_catcher(h1, m1_ts, m1, 2.5, 1.5, 2.0)),
            ("H4b. 挂Maker接针 3.0ATR(TP1.5/SL2.5)", h4_passive_limit_catcher(h1, m1_ts, m1, 3.0, 1.5, 2.5)),
            ("H4c. 挂Maker接针 3.5ATR(TP2.0/SL3.0)", h4_passive_limit_catcher(h1, m1_ts, m1, 3.5, 2.0, 3.0)),
            ("H4d. 挂Maker接针 3.5ATR(仅多)", h4_passive_limit_catcher(h1, m1_ts, m1, 3.5, 2.0, 3.0, only_side=1)),
            ("H4e. 挂Maker接针 3.5ATR(仅空)", h4_passive_limit_catcher(h1, m1_ts, m1, 3.5, 2.0, 3.0, only_side=-1)),
        ]

        for label, trs in tests:
            s = summarize(trs)
            print(
                f"{label:<38} {s['n']:>5d} {s['wr']*100:>5.1f}% {s['net']*100:>+7.1f}% "
                f"{s['pf']:>5.2f} {s['dd']*100:>7.1f}% {s['net25']*100:>+7.1f}% "
                f"{s['net26']*100:>+7.1f}% {s['chop']*100:>+7.1f}%"
            )


if __name__ == "__main__":
    main()
