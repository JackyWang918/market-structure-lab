"""测算方向 3 胜出模型 H3b（4h 顺势回调均值回归）与主线策略 ETHUSDT COMBO_B2 + F2 的相关性与组合平滑效果。

用法：
    uv run python research/dir3_mean_reversion/check_portfolio_synergy.py
"""

from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal
import math
from pathlib import Path
import sqlite3
import statistics
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from eth_pulse_live.strategy import ActivePosition, evaluate_hour
from zec_replay.data import Candle

from deep_dive_mr import CHOP_END_MS, CHOP_START_MS, START_MS, agg_bars, load_coin
from validate_h3b import run_h3b

FEE_RATE = 0.0005  # Taker 0.05% per side
DISASTER_STOP_PCT = 0.03


def replay_combo_b2_daily() -> dict[int, float]:
    """按 0.3/0.1 ETH 口径（初始 1,000 U，与研究报告同口径）回放 COMBO_B2 + F2，返回每日净盈亏比例（相对 1,000 U）。"""
    uri = f"{(PROJECT_ROOT / 'data' / 'ETHUSDT_202412_2026_klines.sqlite3').resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=10)) as db:
        h1_rows = db.execute(
            "SELECT open_time_ms, close_time_ms, open, high, low, close, volume_eth "
            "FROM klines_1h ORDER BY open_time_ms"
        ).fetchall()
        m1_rows = db.execute(
            "SELECT open_time_ms, open, high, low, close "
            "FROM klines_1m ORDER BY open_time_ms"
        ).fetchall()

    # Group 1m by hour bucket
    m1_by_hour: dict[int, list[dict]] = defaultdict(list)
    for r in m1_rows:
        hr = (r[0] // 3_600_000) * 3_600_000
        m1_by_hour[hr].append({"open": r[1], "high": r[2], "low": r[3], "close": r[4], "ts": r[0]})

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

    daily_pnl: dict[int, float] = defaultdict(float)
    active: ActivePosition | None = None
    # Note: config NORMAL_QUANTITY may be 0.6/0.2 in live; scale pnl by (0.3 / normal_qty) to normalize to 1,000 U account (~0.3/0.1 ETH)
    from eth_pulse_live.config import NORMAL_QUANTITY
    scale = 0.3 / float(NORMAL_QUANTITY)
    init_cap = 1000.0

    for i in range(60, len(h1_rows)):
        open_ms = h1_rows[i][0]
        if open_ms < START_MS:
            continue
        cur_m1 = m1_by_hour.get(open_ms, [])

        # Check intra-hour -3% disaster hard stop first
        if active is not None and active.disaster_stop_price is not None:
            hit_stop = False
            for bar in cur_m1:
                if active.side == "LONG" and bar["low"] <= active.disaster_stop_price:
                    hit_stop = True
                    break
                if active.side == "SHORT" and bar["high"] >= active.disaster_stop_price:
                    hit_stop = True
                    break
            if hit_stop:
                qty = float(active.quantity) * scale
                ep = active.entry_price
                xp = active.disaster_stop_price
                gross = (xp - ep) * qty if active.side == "LONG" else (ep - xp) * qty
                fee = (ep + xp) * qty * FEE_RATE
                day = open_ms // 86_400_000
                daily_pnl[day] += (gross - fee) / init_cap
                active = None

        prev_m1 = m1_by_hour.get(h1_rows[i - 1][0], [])
        win_start = max(0, i - 350)
        decision = evaluate_hour(candles[win_start : i + 1], cur_m1, active, prev_m1)
        close_px = h1_rows[i][5]
        day = open_ms // 86_400_000

        if decision.action in ("CLOSE", "REVERSE_LONG", "REVERSE_SHORT") and active is not None:
            qty = float(active.quantity) * scale
            ep = active.entry_price
            gross = (close_px - ep) * qty if active.side == "LONG" else (ep - close_px) * qty
            fee = (ep + close_px) * qty * FEE_RATE
            daily_pnl[day] += (gross - fee) / init_cap
            active = None

        if decision.action in ("OPEN_LONG", "OPEN_SHORT", "REVERSE_LONG", "REVERSE_SHORT") and decision.filtered_signal is not None:
            side = "LONG" if decision.action.endswith("LONG") else "SHORT"
            open_qty = decision.open_quantity if decision.open_quantity is not None else Decimal(str(decision.filtered_signal.quantity))
            stop_px = close_px * (1.0 - DISASTER_STOP_PCT) if side == "LONG" else close_px * (1.0 + DISASTER_STOP_PCT)
            active = ActivePosition(
                side=side,
                quantity=open_qty,
                entry_price=close_px,
                opened_at=candles[i].open_time,
                reason=decision.filtered_signal.reason,
                invalidation=decision.filtered_signal.invalidation,
                disaster_stop_price=stop_px,
            )

    return daily_pnl


def pearson(xs: list[float], ys: list[float]) -> float:
    mx, my = statistics.mean(xs), statistics.mean(ys)
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    return num / (dx * dy) if dx * dy > 1e-12 else 0.0


def stats_from_daily(days: list[int], daily_ret: list[float]) -> dict:
    eq = 0.0
    peak = 0.0
    max_dd = 0.0
    chop_ret = 0.0
    c0, c1 = CHOP_START_MS // 86_400_000, CHOP_END_MS // 86_400_000
    for d, r in zip(days, daily_ret):
        eq += r
        if eq > peak:
            peak = eq
        if eq - peak < max_dd:
            max_dd = eq - peak
        if c0 <= d <= c1:
            chop_ret += r
    mu = statistics.mean(daily_ret)
    sd = statistics.stdev(daily_ret) if len(daily_ret) > 1 else 0.0
    sharpe = (mu / sd * math.sqrt(365)) if sd > 1e-12 else 0.0
    years = len(days) / 365.0
    calmar = (eq / years) / abs(max_dd) if abs(max_dd) > 1e-9 else 0.0
    return {"net": eq, "dd": max_dd, "sharpe": sharpe, "calmar": calmar, "chop": chop_ret}


def main() -> None:
    print("正在回放主线 ETHUSDT COMBO_B2 + F2...", flush=True)
    b2_daily = replay_combo_b2_daily()

    # Run H3b Z>=1.8 on ETH, BTC, ZEC
    h3b_eth_daily: dict[int, float] = defaultdict(float)
    h3b_port_daily: dict[int, float] = defaultdict(float)
    for sym in ["ETHUSDT", "BTCUSDT", "ZECUSDT"]:
        h1, m1_ts, m1 = load_coin(sym)
        h4 = agg_bars(h1, 4)
        sl = 0.050 if sym == "ZECUSDT" else 0.030
        trs = run_h3b(h4, m1_ts, m1, ema_span=60, z_thr=1.8, sl_pct=sl)
        for t in trs:
            d = t.exit_ms // 86_400_000
            h3b_port_daily[d] += t.pnl / 3.0
            if sym == "ETHUSDT":
                h3b_eth_daily[d] += t.pnl

    d0 = START_MS // 86_400_000
    d1 = max(b2_daily.keys())
    days = list(range(d0, d1 + 1))

    s_b2 = [b2_daily.get(d, 0.0) for d in days]
    s_h3_eth = [h3b_eth_daily.get(d, 0.0) for d in days]
    s_h3_port = [h3b_port_daily.get(d, 0.0) for d in days]

    corr_eth = pearson(s_b2, s_h3_eth)
    corr_port = pearson(s_b2, s_h3_port)

    print(f"\n日收益相关性 (Pearson r, {len(days)} 天):")
    print(f"  COMBO_B2 vs H3b(仅ETH)       : r = {corr_eth:+.4f}")
    print(f"  COMBO_B2 vs H3b(ETH+BTC+ZEC) : r = {corr_port:+.4f}")

    combos = [
        ("主线 COMBO_B2 (100%)", s_b2),
        ("方向3 H3b 三币等权 (100%)", s_h3_port),
        ("组合 70% COMBO_B2 + 30% H3b三币", [0.7 * a + 0.3 * b for a, b in zip(s_b2, s_h3_port)]),
        ("组合 50% COMBO_B2 + 50% H3b三币", [0.5 * a + 0.5 * b for a, b in zip(s_b2, s_h3_port)]),
        ("叠加 100% COMBO_B2 + 50% H3b三币", [1.0 * a + 0.5 * b for a, b in zip(s_b2, s_h3_port)]),
    ]
    print("\n" + "=" * 86)
    print(f"{'方案':<34} {'两年净利':>8} {'最大回撤':>8} {'夏普':>6} {'卡玛':>6} {'106d震荡段':>10}")
    print("-" * 86)
    for name, series in combos:
        st = stats_from_daily(days, series)
        print(
            f"{name:<34} {st['net']*100:>+7.1f}% {st['dd']*100:>7.1f}% "
            f"{st['sharpe']:>6.2f} {st['calmar']:>6.2f} {st['chop']*100:>+9.1f}%"
        )


if __name__ == "__main__":
    main()
