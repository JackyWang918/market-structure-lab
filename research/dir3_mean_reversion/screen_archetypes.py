"""方向 3（带风控的均值回归 / 区间震荡）四大经典原型横向摸底回测脚本。

数据来源（严格只读）：
    - data/ETHUSDT_202412_2026_klines.sqlite3
    - data/BTCUSDT_202412_2026_klines.sqlite3
    - data/ZECUSDT_202412_2026_klines.sqlite3

回测口径：
    - 统计区间：2024-12-01 ~ 数据库末尾（2024-11 作为指标预热期）
    - 成交与风控：所有进场均基于已收盘 K 线（零未来函数）；持仓期间逐分钟（1m K 线）精确检查硬止损与止盈（同一分钟同时触及按先止损保守计）
    - 成本：默认双向 Taker 0.10%（单边 0.05%），固定名义仓位 1.0x（单利累计 % 收益，便于跨币种公平对比）
    - 拆分：全周期 / 2025段(24.12-25.12) / 2026段 / COMBO_B2 106天震荡回撤段(25.10.12-26.01.27)

用法：
    uv run python research/dir3_mean_reversion/screen_archetypes.py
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

FEE_RT = 0.0010  # 0.05% open + 0.05% close (Taker)

DBS = {
    "ETHUSDT": DATA_DIR / "ETHUSDT_202412_2026_klines.sqlite3",
    "BTCUSDT": DATA_DIR / "BTCUSDT_202412_2026_klines.sqlite3",
    "ZECUSDT": DATA_DIR / "ZECUSDT_202412_2026_klines.sqlite3",
}


@dataclass(slots=True)
class Trade:
    entry_ms: int
    exit_ms: int
    side: int  # +1 long, -1 short
    pnl: float  # net fractional return (after round-trip fee)
    reason: str


def load_coin(symbol: str) -> tuple[list[tuple], list[int], list[tuple]]:
    path = DBS[symbol]
    uri = f"{path.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=10)) as db:
        h1 = db.execute(
            "SELECT open_time_ms, close_time_ms, open, high, low, close, volume_usdt "
            "FROM klines_1h ORDER BY open_time_ms"
        ).fetchall()
        m1 = db.execute(
            "SELECT open_time_ms, open, high, low, close "
            "FROM klines_1m ORDER BY open_time_ms"
        ).fetchall()
    m1_ts = [r[0] for r in m1]
    return h1, m1_ts, m1


def compute_indicators_1h(h1: list[tuple]) -> dict[str, list[float]]:
    n = len(h1)
    closes = [r[5] for r in h1]
    highs = [r[3] for r in h1]
    lows = [r[4] for r in h1]

    # MA20 & STD20
    ma20 = [math.nan] * n
    std20 = [math.nan] * n
    s = 0.0
    s2 = 0.0
    for i, c in enumerate(closes):
        s += c
        s2 += c * c
        if i >= 20:
            old = closes[i - 20]
            s -= old
            s2 -= old * old
        if i >= 19:
            mean = s / 20.0
            var = max(0.0, s2 / 20.0 - mean * mean)
            ma20[i] = mean
            std20[i] = math.sqrt(var)

    # RSI(6) & RSI(14) (Wilder)
    def calc_rsi(period: int) -> list[float]:
        out = [math.nan] * n
        avg_g = 0.0
        avg_l = 0.0
        for i in range(1, n):
            diff = closes[i] - closes[i - 1]
            g = diff if diff > 0 else 0.0
            l = -diff if diff < 0 else 0.0
            if i <= period:
                avg_g += g
                avg_l += l
                if i == period:
                    avg_g /= period
                    avg_l /= period
                    rs = avg_g / avg_l if avg_l > 1e-12 else 999.0
                    out[i] = 100.0 - 100.0 / (1.0 + rs)
            else:
                avg_g = (avg_g * (period - 1) + g) / period
                avg_l = (avg_l * (period - 1) + l) / period
                rs = avg_g / avg_l if avg_l > 1e-12 else 999.0
                out[i] = 100.0 - 100.0 / (1.0 + rs)
        return out

    # ADX(14)
    adx14 = [math.nan] * n
    tr_s = 0.0
    pdm_s = 0.0
    mdm_s = 0.0
    dx_list: list[float] = []
    adx_val = math.nan
    for i in range(1, n):
        tr = max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
        up = highs[i] - highs[i - 1]
        dn = lows[i - 1] - lows[i]
        pdm = up if (up > dn and up > 0) else 0.0
        mdm = dn if (dn > up and dn > 0) else 0.0
        if i <= 14:
            tr_s += tr
            pdm_s += pdm
            mdm_s += mdm
            if i == 14:
                pdi = 100.0 * pdm_s / tr_s if tr_s > 1e-12 else 0.0
                mdi = 100.0 * mdm_s / tr_s if tr_s > 1e-12 else 0.0
                dx = 100.0 * abs(pdi - mdi) / (pdi + mdi) if (pdi + mdi) > 1e-12 else 0.0
                dx_list.append(dx)
        else:
            tr_s = tr_s - tr_s / 14.0 + tr
            pdm_s = pdm_s - pdm_s / 14.0 + pdm
            mdm_s = mdm_s - mdm_s / 14.0 + mdm
            pdi = 100.0 * pdm_s / tr_s if tr_s > 1e-12 else 0.0
            mdi = 100.0 * mdm_s / tr_s if tr_s > 1e-12 else 0.0
            dx = 100.0 * abs(pdi - mdi) / (pdi + mdi) if (pdi + mdi) > 1e-12 else 0.0
            if math.isnan(adx_val):
                dx_list.append(dx)
                if len(dx_list) == 14:
                    adx_val = sum(dx_list) / 14.0
                    adx14[i] = adx_val
            else:
                adx_val = (adx_val * 13.0 + dx) / 14.0
                adx14[i] = adx_val

    return {
        "ma20": ma20,
        "std20": std20,
        "rsi6": calc_rsi(6),
        "rsi14": calc_rsi(14),
        "adx14": adx14,
    }


def simulate_1m_exit(
    m1_ts: list[int],
    m1: list[tuple],
    entry_ms: int,
    entry_price: float,
    side: int,
    sl_price: float,
    tp_price: float,
    max_hold_min: int,
) -> Trade:
    """从 entry_ms 开始在 1m K 线上逐分钟检查硬止损、止盈与时间止损。"""
    idx = bisect_left(m1_ts, entry_ms)
    end_idx = min(len(m1), idx + max_hold_min)
    if idx >= len(m1):
        return Trade(entry_ms, entry_ms, side, -FEE_RT, "eof")

    for j in range(idx, end_idx):
        t_ms, _, hi, lo, cl = m1[j]
        if side == 1:
            hit_sl = lo <= sl_price
            hit_tp = hi >= tp_price
            if hit_sl:
                ret = (sl_price / entry_price - 1.0) - FEE_RT
                return Trade(entry_ms, t_ms, side, ret, "sl")
            if hit_tp:
                ret = (tp_price / entry_price - 1.0) - FEE_RT
                return Trade(entry_ms, t_ms, side, ret, "tp")
        else:
            hit_sl = hi >= sl_price
            hit_tp = lo <= tp_price
            if hit_sl:
                ret = (1.0 - sl_price / entry_price) - FEE_RT
                return Trade(entry_ms, t_ms, side, ret, "sl")
            if hit_tp:
                ret = (1.0 - tp_price / entry_price) - FEE_RT
                return Trade(entry_ms, t_ms, side, ret, "tp")

    last_bar = m1[end_idx - 1]
    exit_p = last_bar[4]
    raw = (exit_p / entry_price - 1.0) if side == 1 else (1.0 - exit_p / entry_price)
    return Trade(entry_ms, last_bar[0], side, raw - FEE_RT, "timeout")


def summarize(trades: list[Trade]) -> dict:
    if not trades:
        return {"n": 0, "wr": 0.0, "net": 0.0, "pf": 0.0, "dd": 0.0, "net25": 0.0, "net26": 0.0, "chop": 0.0}
    wins = sum(t.pnl for t in trades if t.pnl > 0)
    losses = -sum(t.pnl for t in trades if t.pnl < 0)
    win_cnt = sum(1 for t in trades if t.pnl > 0)
    net = sum(t.pnl for t in trades)
    pf = wins / losses if losses > 1e-12 else 9.99
    eq = 0.0
    peak = 0.0
    max_dd = 0.0
    for t in trades:
        eq += t.pnl
        if eq > peak:
            peak = eq
        dd = eq - peak
        if dd < max_dd:
            max_dd = dd
    net25 = sum(t.pnl for t in trades if t.entry_ms < Y2026_MS)
    net26 = sum(t.pnl for t in trades if t.entry_ms >= Y2026_MS)
    chop = sum(t.pnl for t in trades if CHOP_START_MS <= t.entry_ms <= CHOP_END_MS)
    return {
        "n": len(trades),
        "wr": win_cnt / len(trades),
        "net": net,
        "pf": pf,
        "dd": max_dd,
        "net25": net25,
        "net26": net26,
        "chop": chop,
    }


def run_bb_zscore(
    h1: list[tuple], ind: dict, m1_ts: list[int], m1: list[tuple],
    z_thr: float, sl_pct: float, tp_mode: str, adx_max: float | None, side_filter: int = 0
) -> list[Trade]:
    trades: list[Trade] = []
    next_free_ms = 0
    ma20, std20, adx14 = ind["ma20"], ind["std20"], ind["adx14"]
    for i in range(25, len(h1) - 1):
        open_ms, close_ms, _, _, _, close, _ = h1[i]
        entry_ms = h1[i + 1][0]
        if entry_ms < START_MS or entry_ms < next_free_ms:
            continue
        m, sd = ma20[i], std20[i]
        if math.isnan(m) or sd <= 1e-12:
            continue
        if adx_max is not None and (math.isnan(adx14[i]) or adx14[i] > adx_max):
            continue
        z = (close - m) / sd
        side = 0
        if z <= -z_thr and side_filter >= 0:
            side = 1
        elif z >= z_thr and side_filter <= 0:
            side = -1
        if side == 0:
            continue
        entry_p = close
        sl_p = entry_p * (1.0 - sl_pct) if side == 1 else entry_p * (1.0 + sl_pct)
        if tp_mode == "ma20":
            tp_p = m
        else:
            tp_pct = float(tp_mode)
            tp_p = entry_p * (1.0 + tp_pct) if side == 1 else entry_p * (1.0 - tp_pct)
        tr = simulate_1m_exit(m1_ts, m1, entry_ms, entry_p, side, sl_p, tp_p, max_hold_min=24 * 60)
        trades.append(tr)
        next_free_ms = tr.exit_ms + 60_000
    return trades


def run_rsi_mr(
    h1: list[tuple], ind: dict, m1_ts: list[int], m1: list[tuple],
    rsi_key: str, low_thr: float, high_thr: float, sl_pct: float, tp_pct: float, adx_max: float | None
) -> list[Trade]:
    trades: list[Trade] = []
    next_free_ms = 0
    rsi = ind[rsi_key]
    adx14 = ind["adx14"]
    for i in range(25, len(h1) - 1):
        entry_ms = h1[i + 1][0]
        if entry_ms < START_MS or entry_ms < next_free_ms:
            continue
        r = rsi[i]
        if math.isnan(r):
            continue
        if adx_max is not None and (math.isnan(adx14[i]) or adx14[i] > adx_max):
            continue
        side = 1 if r <= low_thr else (-1 if r >= high_thr else 0)
        if side == 0:
            continue
        entry_p = h1[i][5]
        sl_p = entry_p * (1.0 - sl_pct) if side == 1 else entry_p * (1.0 + sl_pct)
        tp_p = entry_p * (1.0 + tp_pct) if side == 1 else entry_p * (1.0 - tp_pct)
        tr = simulate_1m_exit(m1_ts, m1, entry_ms, entry_p, side, sl_p, tp_p, max_hold_min=24 * 60)
        trades.append(tr)
        next_free_ms = tr.exit_ms + 60_000
    return trades


def run_sfp_false_breakout(
    h1: list[tuple], ind: dict, m1_ts: list[int], m1: list[tuple],
    lookback: int, rr: float, max_sl_pct: float, adx_max: float | None
) -> list[Trade]:
    """1h 假突破（SFP）：盘中刺破前 N 根高低点但收盘收回区间内，反手回归，止损放针尖外侧。"""
    trades: list[Trade] = []
    next_free_ms = 0
    adx14 = ind["adx14"]
    for i in range(lookback + 1, len(h1) - 1):
        entry_ms = h1[i + 1][0]
        if entry_ms < START_MS or entry_ms < next_free_ms:
            continue
        if adx_max is not None and (math.isnan(adx14[i]) or adx14[i] > adx_max):
            continue
        prev_hi = max(h1[j][3] for j in range(i - lookback, i))
        prev_lo = min(h1[j][4] for j in range(i - lookback, i))
        _, _, _, hi, lo, cl, _ = h1[i]

        side = 0
        sl_p = 0.0
        if lo < prev_lo and cl > prev_lo:
            side = 1
            sl_p = max(lo * 0.9985, cl * (1.0 - max_sl_pct))
        elif hi > prev_hi and cl < prev_hi:
            side = -1
            sl_p = min(hi * 1.0015, cl * (1.0 + max_sl_pct))
        if side == 0:
            continue
        risk = abs(cl - sl_p) / cl
        if risk < 0.003 or risk > max_sl_pct:
            continue
        tp_p = cl * (1.0 + risk * rr) if side == 1 else cl * (1.0 - risk * rr)
        tr = simulate_1m_exit(m1_ts, m1, entry_ms, cl, side, sl_p, tp_p, max_hold_min=24 * 60)
        trades.append(tr)
        next_free_ms = tr.exit_ms + 60_000
    return trades


def run_15m_spike_reversion(
    m1_ts: list[int], m1: list[tuple],
    spike_pct: float, sl_mult: float, tp_mult: float, hold_min: int
) -> list[Trade]:
    """15m 极端急跌/急拉插针反抽：15m 单根涨跌幅 >= spike_pct 时反手吃回归。"""
    trades: list[Trade] = []
    next_free_ms = 0
    step_ms = 15 * 60_000
    n = len(m1)
    i = 0
    while i < n:
        t0 = m1[i][0]
        bucket = (t0 // step_ms) * step_ms
        j = i
        o = m1[i][1]
        hi = m1[i][2]
        lo = m1[i][3]
        cl = m1[i][4]
        while j < n and (m1[j][0] // step_ms) * step_ms == bucket:
            if m1[j][2] > hi:
                hi = m1[j][2]
            if m1[j][3] < lo:
                lo = m1[j][3]
            cl = m1[j][4]
            j += 1
        entry_ms = bucket + step_ms
        if entry_ms >= START_MS and entry_ms >= next_free_ms:
            chg = cl / o - 1.0
            if abs(chg) >= spike_pct:
                side = 1 if chg <= -spike_pct else -1
                amp = abs(chg)
                sl_p = cl * (1.0 - amp * sl_mult) if side == 1 else cl * (1.0 + amp * sl_mult)
                tp_p = cl * (1.0 + amp * tp_mult) if side == 1 else cl * (1.0 - amp * tp_mult)
                tr = simulate_1m_exit(m1_ts, m1, entry_ms, cl, side, sl_p, tp_p, max_hold_min=hold_min)
                trades.append(tr)
                next_free_ms = tr.exit_ms + 60_000
        i = j
    return trades


def main() -> None:
    hdr = f"{'原型与参数':<36} {'笔数':>5} {'胜率':>6} {'两年净利':>8} {'PF':>5} {'最大回撤':>8} {'2025段':>8} {'2026段':>8} {'106d震荡':>8}"
    for sym in ["ETHUSDT", "BTCUSDT", "ZECUSDT"]:
        print("\n" + "=" * len(hdr))
        print(f"标的：{sym}（双向 Taker 0.10%，1m 逐分钟精确止盈止损，单利 1.0x 名义仓位）")
        print("=" * len(hdr))
        print(hdr)
        print("-" * len(hdr))
        h1, m1_ts, m1 = load_coin(sym)
        ind = compute_indicators_1h(h1)

        # Adapt spike threshold for ZEC higher vol
        spike_thrs = [0.030, 0.045] if sym == "ZECUSDT" else ([0.012, 0.018] if sym == "BTCUSDT" else [0.018, 0.025])
        sl_base = 0.030 if sym == "ZECUSDT" else 0.020
        tp_base = 0.020 if sym == "ZECUSDT" else 0.012

        tests: list[tuple[str, list[Trade]]] = [
            # A: Bollinger / Z-Score
            ("A1. BB Z>=2.0 -> MA20 (SL=2%/3%)", run_bb_zscore(h1, ind, m1_ts, m1, 2.0, sl_base, "ma20", None)),
            ("A2. BB Z>=2.5 -> MA20 (SL=2%/3%)", run_bb_zscore(h1, ind, m1_ts, m1, 2.5, sl_base, "ma20", None)),
            ("A3. BB Z>=2.0 + ADX<25 -> MA20", run_bb_zscore(h1, ind, m1_ts, m1, 2.0, sl_base, "ma20", 25.0)),
            ("A4. BB Z>=2.5 + ADX<25 -> MA20", run_bb_zscore(h1, ind, m1_ts, m1, 2.5, sl_base, "ma20", 25.0)),
            ("A5. BB Z>=2.5 仅多 -> MA20", run_bb_zscore(h1, ind, m1_ts, m1, 2.5, sl_base, "ma20", None, side_filter=1)),
            ("A6. BB Z>=2.5 仅空 -> MA20", run_bb_zscore(h1, ind, m1_ts, m1, 2.5, sl_base, "ma20", None, side_filter=-1)),
            # B: RSI
            ("B1. RSI6 15/85 (TP/SL 固定)", run_rsi_mr(h1, ind, m1_ts, m1, "rsi6", 15, 85, sl_base, tp_base, None)),
            ("B2. RSI6 15/85 + ADX<25", run_rsi_mr(h1, ind, m1_ts, m1, "rsi6", 15, 85, sl_base, tp_base, 25.0)),
            ("B3. RSI14 25/75 (TP/SL 固定)", run_rsi_mr(h1, ind, m1_ts, m1, "rsi14", 25, 75, sl_base, tp_base, None)),
            ("B4. RSI14 25/75 + ADX<25", run_rsi_mr(h1, ind, m1_ts, m1, "rsi14", 25, 75, sl_base, tp_base, 25.0)),
            # C: 15m Spike Reversion
            (f"C1. 15m插针>={spike_thrs[0]*100:.1f}% (TP0.5/SL0.8)", run_15m_spike_reversion(m1_ts, m1, spike_thrs[0], 0.8, 0.5, 240)),
            (f"C2. 15m插针>={spike_thrs[1]*100:.1f}% (TP0.5/SL0.8)", run_15m_spike_reversion(m1_ts, m1, spike_thrs[1], 0.8, 0.5, 240)),
            (f"C3. 15m插针>={spike_thrs[1]*100:.1f}% (TP0.6/SL1.0)", run_15m_spike_reversion(m1_ts, m1, spike_thrs[1], 1.0, 0.6, 360)),
            # D: 1h SFP False Breakout
            ("D1. 1h假突破SFP(20, RR=1.0)", run_sfp_false_breakout(h1, ind, m1_ts, m1, 20, 1.0, sl_base * 1.5, None)),
            ("D2. 1h假突破SFP(20, RR=1.5)", run_sfp_false_breakout(h1, ind, m1_ts, m1, 20, 1.5, sl_base * 1.5, None)),
            ("D3. 1h假突破SFP(20, RR=1.5)+ADX<25", run_sfp_false_breakout(h1, ind, m1_ts, m1, 20, 1.5, sl_base * 1.5, 25.0)),
        ]

        for label, trs in tests:
            s = summarize(trs)
            print(
                f"{label:<36} {s['n']:>5d} {s['wr']*100:>5.1f}% {s['net']*100:>+7.1f}% "
                f"{s['pf']:>5.2f} {s['dd']*100:>7.1f}% {s['net25']*100:>+7.1f}% "
                f"{s['net26']*100:>+7.1f}% {s['chop']*100:>+7.1f}%"
            )


if __name__ == "__main__":
    main()
