"""Test (1) market breadth / BTC regime filter for long breakouts, and (2) short-fading false breakouts.

Uses the cached 556 perpetuals 1d klines from data/daily_mover_1d_cache.sqlite3.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from pathlib import Path
import sqlite3
from statistics import mean, median


PROJECT_ROOT = Path(__file__).resolve().parent.parent
CACHE_DB = PROJECT_ROOT / "data" / "daily_mover_1d_cache.sqlite3"
FEE_SLIP_ONE_WAY = 0.0015  # 0.05% fee + 0.10% slippage
SHORT_DAILY_FUNDING_COST = 0.0004  # conservative extra funding drag per day for shorts (4 bps/day)


@dataclass(frozen=True)
class Bar:
    day: date
    open: float
    high: float
    low: float
    close: float
    qvol: float


def load_cache() -> dict[str, list[Bar]]:
    con = sqlite3.connect(CACHE_DB)
    series: dict[str, list[Bar]] = {}
    for sym, d_str, o, h, l, c, qv in con.execute(
        "SELECT symbol, open_date, open, high, low, close, quote_volume FROM klines_1d ORDER BY symbol, open_date"
    ):
        series.setdefault(sym, []).append(Bar(date.fromisoformat(d_str), o, h, l, c, qv))
    con.close()
    return series


def _is_contiguous(bars: list[Bar]) -> bool:
    for i in range(1, len(bars)):
        if (bars[i].day - bars[i - 1].day).days != 1:
            return False
    return True


def _detect_daily_mover(window11: list[Bar]) -> tuple[str, float, float] | None:
    if len(window11) != 11 or window11[0].close <= 0 or not _is_contiguous(window11):
        return None
    change_10d = (window11[-1].close - window11[0].close) / window11[0].close * 100.0
    if change_10d < 20.0:
        return None

    def _win(days: int, min_rise: float):
        rows = window11[-days:]
        low_idx = min(range(days), key=lambda idx: rows[idx].low)
        high_idx = max(range(days), key=lambda idx: rows[idx].high)
        lo, hi = rows[low_idx].low, rows[high_idx].high
        if lo <= 0 or low_idx >= high_idx:
            return None
        rise = (hi - lo) / lo * 100.0
        if rise < min_rise:
            return None
        peak = max(r.high for r in rows[low_idx:])
        dd = (peak - rows[-1].close) / peak * 100.0
        return rise, dd

    five = _win(5, 50.0)
    seven = _win(7, 80.0)
    if five and seven:
        return "5D+7D", five[0], five[1]
    if five:
        return "5D", five[0], five[1]
    if seven:
        return "7D", seven[0], seven[1]
    return None


def _trend_candidate_reason(bars: list[Bar]) -> bool:
    if len(bars) < 21 or not _is_contiguous(bars[-21:]):
        return False
    recent = bars[-1]
    if recent.close <= 0 or median(b.qvol for b in bars[-5:]) < 100_000.0:
        return False
    prior_high = max(b.close for b in bars[-21:-1])
    return recent.close > prior_high * 1.01 and recent.close >= bars[-5].close * 1.08


def _trend_analyze(bars: list[Bar], prior_stage: str | None) -> dict | None:
    if len(bars) < 21 or not _is_contiguous(bars[-min(30, len(bars)):]):
        return None
    close = bars[-1].close
    prev14 = max(b.close for b in bars[-15:-1])
    prev30 = max(b.close for b in bars[-31:-1]) if len(bars) >= 31 else None
    new14 = close > prev14
    new30 = (close > prev30) if prev30 is not None else False
    center10 = median(b.close for b in bars[-10:])
    prior_center10 = median(b.close for b in bars[-20:-10])
    pivots = [
        bars[i].low
        for i in range(2, len(bars) - 2)
        if all(bars[i].low < bars[j].low for j in (i - 2, i - 1, i + 1, i + 2))
    ]
    prior_peak = max(b.close for b in bars[-30:-1])
    drawdown = (prior_peak - close) / prior_peak * 100.0 if prior_peak > close else 0.0
    lows_falling = len(pivots) >= 2 and pivots[-1] < pivots[-2]

    if new30:
        stage = "再次扩张" if prior_stage and prior_stage not in ("初次扩张", "再次扩张") else (prior_stage or "初次扩张")
    elif prior_stage in ("走弱", "回升观察") and close > max(b.close for b in bars[-6:-1]) and center10 >= prior_center10:
        stage = "回升观察"
    elif drawdown >= 25.0 or (lows_falling and center10 < prior_center10 * 0.95):
        stage = "走弱"
    elif new14:
        stage = "再次扩张" if prior_stage and prior_stage not in ("初次扩张", "再次扩张") else (prior_stage or "初次扩张")
    elif close >= prior_peak * 0.85 and center10 >= prior_center10 * 0.98:
        stage = "高位整理"
    else:
        stage = "回撤观察"
    return {"stage": stage, "stage_changed": bool(prior_stage and prior_stage != stage), "new30": new30}


def sim_long(entry: float, fut: list[Bar], sl: float = 0.15, act: float = 0.25, tdd: float = 0.15, max_d: int = 45) -> float:
    sl_p = entry * (1.0 - sl)
    peak = entry
    trailing = False
    n = min(len(fut), max_d)
    for i in range(n):
        b = fut[i]
        if b.low <= sl_p:
            exit_p = min(b.open, sl_p) if b.open <= sl_p else sl_p
            return (exit_p * (1.0 - FEE_SLIP_ONE_WAY)) / (entry * (1.0 + FEE_SLIP_ONE_WAY)) - 1.0
        if b.high > peak:
            peak = b.high
        if not trailing and peak >= entry * (1.0 + act):
            trailing = True
        if trailing:
            sl_p = max(sl_p, peak * (1.0 - tdd))
            if b.low <= sl_p:
                return (sl_p * (1.0 - FEE_SLIP_ONE_WAY)) / (entry * (1.0 + FEE_SLIP_ONE_WAY)) - 1.0
    return (fut[n - 1].close * (1.0 - FEE_SLIP_ONE_WAY)) / (entry * (1.0 + FEE_SLIP_ONE_WAY)) - 1.0


def sim_short(entry: float, fut: list[Bar], sl: float = 0.20, tp: float = 0.30, max_d: int = 30) -> float:
    """Conservative short simulation: SL checked before TP on same bar, plus daily funding drag."""
    sl_p = entry * (1.0 + sl)
    tp_p = entry * (1.0 - tp)
    n = min(len(fut), max_d)
    for i in range(n):
        b = fut[i]
        days = i + 1
        if b.high >= sl_p:
            exit_p = max(b.open, sl_p) if b.open >= sl_p else sl_p
            gross = (entry * (1.0 - FEE_SLIP_ONE_WAY) - exit_p * (1.0 + FEE_SLIP_ONE_WAY)) / entry
            return gross - days * SHORT_DAILY_FUNDING_COST
        if b.low <= tp_p:
            exit_p = min(b.open, tp_p) if b.open <= tp_p else tp_p
            gross = (entry * (1.0 - FEE_SLIP_ONE_WAY) - exit_p * (1.0 + FEE_SLIP_ONE_WAY)) / entry
            return gross - days * SHORT_DAILY_FUNDING_COST
    exit_p = fut[n - 1].close
    gross = (entry * (1.0 - FEE_SLIP_ONE_WAY) - exit_p * (1.0 + FEE_SLIP_ONE_WAY)) / entry
    return gross - n * SHORT_DAILY_FUNDING_COST


def fmt_stats(name: str, rets: list[float], extra: str = "") -> str:
    if not rets:
        return f"{name:<36} N=   0"
    wins = [x for x in rets if x > 0]
    losses = [x for x in rets if x <= 0]
    wr = len(wins) / len(rets) * 100
    ev = mean(rets) * 100
    med = median(rets) * 100
    avg_w = mean(wins) * 100 if wins else 0.0
    avg_l = mean(losses) * 100 if losses else 0.0
    pf = (sum(wins) / abs(sum(losses))) if losses and sum(losses) != 0 else 9.99
    return f"{name:<36} N={len(rets):4d} | WR={wr:4.1f}% EV={ev:+6.2f}% Med={med:+6.2f}% PF={pf:4.2f} (+{avg_w:4.1f}%/{avg_l:5.1f}%) {extra}"


def main() -> None:
    series = load_cache()

    # Compute daily market breadth (% of symbols with close > MA20) and BTC > MA20
    day_above: dict[date, list[int]] = defaultdict(list)
    btc_above: dict[date, bool] = {}
    for sym, bars in series.items():
        for i in range(19, len(bars)):
            ma20 = sum(b.close for b in bars[i - 19: i + 1]) / 20.0
            above = 1 if bars[i].close > ma20 else 0
            day_above[bars[i].day].append(above)
            if sym == "BTCUSDT":
                btc_above[bars[i].day] = bool(above)

    breadth = {d: sum(v) / len(v) for d, v in day_above.items() if len(v) >= 100}

    # Collect events with regime tags
    events: list[tuple[str, date, str, float, list[Bar], float, bool, float]] = []
    # (kind, day, sym, entry, fut, br, btc_up, extra_dd)

    for sym, bars in series.items():
        if len(bars) < 55:
            continue
        last_mover_day: date | None = None
        watch_active = False
        last_high_day: date | None = None
        prior_stage: str | None = None
        last_reexp_day: date | None = None

        for i in range(20, len(bars) - 30):
            b = bars[i]
            entry = bars[i + 1].open
            if entry <= 0:
                continue
            fut = bars[i + 1:]
            br = breadth.get(b.day, 0.5)
            b_up = btc_above.get(b.day, False)

            dm = _detect_daily_mover(bars[i - 10: i + 1])
            if dm is not None and (last_mover_day is None or (b.day - last_mover_day).days >= 15):
                last_mover_day = b.day
                events.append(("mover", b.day, sym, entry, fut, br, b_up, dm[2]))

            hist = bars[max(0, i - 89): i + 1]
            if not watch_active and _trend_candidate_reason(hist):
                watch_active = True
                last_high_day = b.day
                prior_stage = None
                events.append(("trend_init", b.day, sym, entry, fut, br, b_up, 0.0))

            if watch_active:
                res = _trend_analyze(hist, prior_stage)
                if res is not None:
                    if res["new30"]:
                        last_high_day = b.day
                    if res["stage_changed"] and res["stage"] == "再次扩张":
                        if last_reexp_day is None or (b.day - last_reexp_day).days >= 10:
                            last_reexp_day = b.day
                            events.append(("reexpand", b.day, sym, entry, fut, br, b_up, 0.0))
                    prior_stage = res["stage"]
                    if last_high_day and (b.day - last_high_day).days >= 120:
                        watch_active = False
                        prior_stage = None

    print("=== PART 1: 单边做多 + 大盘/山寨广度择时 (R2: -15%止损 / +25%启动回撤15%移动止盈 / 45d) ===")
    for kind, label in [("mover", "异动榜"), ("trend_init", "趋势首次入池"), ("reexpand", "转入再次扩张")]:
        sub = [e for e in events if e[0] == kind]
        print(fmt_stats(f"{label} [全部]", [sim_long(e[3], e[4]) for e in sub]))
        print(fmt_stats(f"  └ 强势广度(breadth>=50% & BTC>MA20)", [sim_long(e[3], e[4]) for e in sub if e[5] >= 0.50 and e[6]]))
        print(fmt_stats(f"  └ 中性广度(30%<=breadth<50%)", [sim_long(e[3], e[4]) for e in sub if 0.30 <= e[5] < 0.50]))
        print(fmt_stats(f"  └ 弱势广度(breadth<30%)", [sim_long(e[3], e[4]) for e in sub if e[5] < 0.30]))

    print("\n=== PART 2: 反手做空假突破/暴涨衰竭 (SL=+20%, TP=-30%, 30d, 含双边0.30%+日均0.04%资费) ===")
    short_sets = [
        ("空 趋势首次入池 [全部]", [e for e in events if e[0] == "trend_init"]),
        ("  └ 弱势市场(breadth<40%)", [e for e in events if e[0] == "trend_init" and e[5] < 0.40]),
        ("  └ 强势市场(breadth>=50%)", [e for e in events if e[0] == "trend_init" and e[5] >= 0.50]),
        ("空 异动榜 [全部]", [e for e in events if e[0] == "mover"]),
        ("  └ 高回撤入榜(dd>15%)", [e for e in events if e[0] == "mover" and e[7] > 15.0]),
        ("  └ 弱势市场(breadth<40%)", [e for e in events if e[0] == "mover" and e[5] < 0.40]),
        ("空 转入再次扩张 [全部]", [e for e in events if e[0] == "reexpand"]),
    ]
    for name, sub in short_sets:
        rets = [sim_short(e[3], e[4], 0.20, 0.30, 30) for e in sub]
        print(fmt_stats(name, rets))

    print("\n=== PART 3: 分季度稳定性 — 空「趋势首次入池」[全部] (SL=+20%, TP=-30%, 30d) ===")
    by_q: dict[str, list[float]] = defaultdict(list)
    for e in events:
        if e[0] == "trend_init":
            q = f"{e[1].year}-Q{(e[1].month - 1) // 3 + 1}"
            by_q[q].append(sim_short(e[3], e[4], 0.20, 0.30, 30))
    for q in sorted(by_q.keys()):
        print(fmt_stats(f"  {q}", by_q[q]))

    print("\n=== PART 4: 分季度稳定性 — 做多「异动榜」(breadth>=50% & BTC>MA20) ===")
    by_q_l: dict[str, list[float]] = defaultdict(list)
    for e in events:
        if e[0] == "mover" and e[5] >= 0.50 and e[6]:
            q = f"{e[1].year}-Q{(e[1].month - 1) // 3 + 1}"
            by_q_l[q].append(sim_long(e[3], e[4]))
    for q in sorted(by_q_l.keys()):
        print(fmt_stats(f"  {q}", by_q_l[q]))


if __name__ == "__main__":
    main()
