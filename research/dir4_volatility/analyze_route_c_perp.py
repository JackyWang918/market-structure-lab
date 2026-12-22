"""Direction 4 Route C: Using Deribit DVOL to trade Binance Perpetuals (Zero Option Spreads).

Tests two concrete hypotheses on 2-year data (2024-12 ~ 2026-12):
  C1. Standalone Perp Strategy: Low-DVOL Compression -> Donchian Breakout (with vs without DVOL filter)
  C2. Factor Gating / Sizing for Live Strategies:
      - C2-a: Mainline ETHUSDT COMBO_B2 + F2 sliced by entry DVOL regime
      - C2-b: Direction 3 H3b (BTC & ETH) sliced by entry DVOL regime

Zero future leakage; harsh round-trip cost (0.14% Taker+slippage) for C1, standard 0.10% for C2 replay.
"""

from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal
import math
from pathlib import Path
import sqlite3
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "research" / "dir3_mean_reversion"))
sys.path.insert(0, str(PROJECT_ROOT / "research" / "dir4_volatility"))

from analyze_volatility_landscape import Bar, START_EVAL_MS, load_aligned_bars, mean
from eth_pulse_live.strategy import ActivePosition, evaluate_hour
from zec_replay.data import Candle


def pf_of(rs: list[float]) -> float:
    g = sum(x for x in rs if x > 0)
    l = -sum(x for x in rs if x < 0)
    return g / l if l > 0 else (99.9 if g > 0 else 0.0)


def mdd_of(rs: list[float]) -> float:
    eq = 1.0
    peak = 1.0
    mdd = 0.0
    for r in rs:
        eq += r
        peak = max(peak, eq)
        mdd = min(mdd, eq - peak)
    return mdd


# ==============================================================================
# C1: Standalone Perp Low-DVOL Compression Breakout
# ==============================================================================
def run_c1_breakout(currency: str, bars: list[Bar]) -> None:
    sym = f"{currency}USDT"
    con = sqlite3.connect(PROJECT_ROOT / "data" / f"{sym}_202412_2026_klines.sqlite3")
    ohlc = {
        int(r[0]): (float(r[1]), float(r[2]), float(r[3]), float(r[4]))
        for r in con.execute("SELECT open_time_ms, open, high, low, close FROM klines_1h").fetchall()
    }
    con.close()

    highs = [ohlc[b.ts_ms][1] for b in bars]
    lows = [ohlc[b.ts_ms][2] for b in bars]
    closes = [b.close for b in bars]
    n = len(bars)

    print(f"\n==================== {currency}: C1 — 独立永续「低 DVOL 压缩突破」回测 (1x, 严苛 0.14% 双边成本) ====================")

    # Compare baseline (no DVOL filter) vs Low-DVOL gated breakout
    configs = [
        # (name, lookback_h, hold_max_h, sl_pct, trail_pct, dvol_filter)
        ("基准(无DVOL) | 3d突破 SL3% 移损6% 14d", 72, 336, 0.03, 0.06, lambda b: True),
        ("DVOL<=P25    | 3d突破 SL3% 移损6% 14d", 72, 336, 0.03, 0.06, lambda b: b.dvol_pct_60d is not None and b.dvol_pct_60d <= 0.25),
        ("DVOL<=P20    | 3d突破 SL3% 移损6% 14d", 72, 336, 0.03, 0.06, lambda b: b.dvol_pct_60d is not None and b.dvol_pct_60d <= 0.20),
        ("双压缩<=P25  | 3d突破 SL3% 移损6% 14d", 72, 336, 0.03, 0.06, lambda b: b.dvol_pct_60d is not None and b.rv7_pct_60d is not None and b.dvol_pct_60d <= 0.25 and b.rv7_pct_60d <= 0.25),
        ("基准(无DVOL) | 5d突破 SL4% 移损8% 14d", 120, 336, 0.04, 0.08, lambda b: True),
        ("DVOL<=P25    | 5d突破 SL4% 移损8% 14d", 120, 336, 0.04, 0.08, lambda b: b.dvol_pct_60d is not None and b.dvol_pct_60d <= 0.25),
        ("DVOL<=P20    | 5d突破 SL4% 移损8% 14d", 120, 336, 0.04, 0.08, lambda b: b.dvol_pct_60d is not None and b.dvol_pct_60d <= 0.20),
        ("双压缩<=P25  | 5d突破 SL4% 移损8% 14d", 120, 336, 0.04, 0.08, lambda b: b.dvol_pct_60d is not None and b.rv7_pct_60d is not None and b.dvol_pct_60d <= 0.25 and b.rv7_pct_60d <= 0.25),
        ("基准(无DVOL) | 7d突破 SL4% 拿满14d", 168, 336, 0.04, 0.99, lambda b: True),
        ("DVOL<=P25    | 7d突破 SL4% 拿满14d", 168, 336, 0.04, 0.99, lambda b: b.dvol_pct_60d is not None and b.dvol_pct_60d <= 0.25),
        ("双压缩<=P25  | 7d突破 SL4% 拿满14d", 168, 336, 0.04, 0.99, lambda b: b.dvol_pct_60d is not None and b.rv7_pct_60d is not None and b.dvol_pct_60d <= 0.25 and b.rv7_pct_60d <= 0.25),
    ]

    rt_cost = 0.0014  # 0.14% harsh round-trip (Taker + slippage)

    for label, lb_h, max_h, sl_pct, trail_pct, cond in configs:
        rets_all: list[float] = []
        rets_25: list[float] = []
        rets_26: list[float] = []
        i = lb_h
        while i < n - 1:
            b = bars[i]
            if b.ts_ms < START_EVAL_MS:
                i += 1
                continue
            if not cond(b):
                i += 1
                continue

            prev_hi = max(highs[i - lb_h : i])
            prev_lo = min(lows[i - lb_h : i])
            side = 0
            if closes[i] > prev_hi:
                side = 1
            elif closes[i] < prev_lo:
                side = -1
            if side == 0:
                i += 1
                continue

            # Enter at close[i], simulate bar-by-bar using high/low
            ep = closes[i]
            best_px = ep
            exit_px = closes[min(n - 1, i + max_h)]
            exit_j = min(n - 1, i + max_h)

            for j in range(i + 1, min(n, i + max_h + 1)):
                hi_j, lo_j, cl_j = highs[j], lows[j], closes[j]
                if side == 1:
                    stop_px = max(ep * (1.0 - sl_pct), best_px * (1.0 - trail_pct))
                    if lo_j <= stop_px:
                        exit_px = stop_px
                        exit_j = j
                        break
                    best_px = max(best_px, hi_j)
                else:
                    stop_px = min(ep * (1.0 + sl_pct), best_px * (1.0 + trail_pct))
                    if hi_j >= stop_px:
                        exit_px = stop_px
                        exit_j = j
                        break
                    best_px = min(best_px, lo_j)

            gross = (exit_px / ep - 1.0) if side == 1 else (1.0 - exit_px / ep)
            net = gross - rt_cost
            rets_all.append(net)
            if b.dt.year <= 2025:
                rets_25.append(net)
            else:
                rets_26.append(net)
            i = exit_j + 1

        wr = sum(1 for x in rets_all if x > 0) / len(rets_all) * 100 if rets_all else 0.0
        print(
            f"  {label:<38} | N={len(rets_all):3d} 胜{wr:4.1f}% 净{sum(rets_all)*100:+6.1f}% MDD{mdd_of(rets_all)*100:5.1f}% PF={pf_of(rets_all):.2f} "
            f"| 2025:{sum(rets_25)*100:+5.1f}%(PF{pf_of(rets_25):.2f}) | 2026:{sum(rets_26)*100:+5.1f}%(PF{pf_of(rets_26):.2f})"
        )


# ==============================================================================
# C2-a: Mainline ETHUSDT COMBO_B2 + F2 sliced by Entry DVOL
# ==============================================================================
def run_c2_combo_b2(eth_bars: list[Bar]) -> None:
    print("\n==================== ETH: C2-a — 主线 COMBO_B2 + F2 按入场 DVOL 状态切片 ====================")
    bar_by_ts = {b.ts_ms: b for b in eth_bars}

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

    from eth_pulse_live.config import NORMAL_QUANTITY
    scale = 0.3 / float(NORMAL_QUANTITY)
    fee_rate = 0.0005
    stop_pct = 0.03

    trades: list[tuple[int, float, Bar | None]] = []  # (entry_ms, pnl_u, entry_bar)
    active: ActivePosition | None = None
    active_entry_ms = 0

    for i in range(60, len(h1_rows)):
        open_ms = h1_rows[i][0]
        if open_ms < START_EVAL_MS:
            continue
        cur_m1 = m1_by_hour.get(open_ms, [])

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
                fee = (ep + xp) * qty * fee_rate
                trades.append((active_entry_ms, gross - fee, bar_by_ts.get(active_entry_ms)))
                active = None

        prev_m1 = m1_by_hour.get(h1_rows[i - 1][0], [])
        win_start = max(0, i - 350)
        decision = evaluate_hour(candles[win_start : i + 1], cur_m1, active, prev_m1)
        close_px = h1_rows[i][5]

        if decision.action in ("CLOSE", "REVERSE_LONG", "REVERSE_SHORT") and active is not None:
            qty = float(active.quantity) * scale
            ep = active.entry_price
            gross = (close_px - ep) * qty if active.side == "LONG" else (ep - close_px) * qty
            fee = (ep + close_px) * qty * fee_rate
            trades.append((active_entry_ms, gross - fee, bar_by_ts.get(active_entry_ms)))
            active = None

        if decision.action in ("OPEN_LONG", "OPEN_SHORT", "REVERSE_LONG", "REVERSE_SHORT") and decision.filtered_signal is not None:
            side = "LONG" if decision.action.endswith("LONG") else "SHORT"
            open_qty = decision.open_quantity if decision.open_quantity is not None else Decimal(str(decision.filtered_signal.quantity))
            stop_px = close_px * (1.0 - stop_pct) if side == "LONG" else close_px * (1.0 + stop_pct)
            active = ActivePosition(
                side=side,
                quantity=open_qty,
                entry_price=close_px,
                opened_at=candles[i].open_time,
                reason=decision.filtered_signal.reason,
                invalidation=decision.filtered_signal.invalidation,
                disaster_stop_price=stop_px,
            )
            active_entry_ms = open_ms

    buckets = [
        ("全部交易 (基准)", lambda b: True),
        ("DVOL 低分位 (<= 60d P25)", lambda b: b is not None and b.dvol_pct_60d is not None and b.dvol_pct_60d <= 0.25),
        ("DVOL 中性 (P25 ~ P75)", lambda b: b is not None and b.dvol_pct_60d is not None and 0.25 < b.dvol_pct_60d < 0.75),
        ("DVOL 高分位 (>= 60d P75)", lambda b: b is not None and b.dvol_pct_60d is not None and b.dvol_pct_60d >= 0.75),
        ("IV 正常 (DVOL >= RV7)", lambda b: b is not None and b.rv_past_7d is not None and b.dvol >= b.rv_past_7d),
        ("IV 倒挂 (DVOL < RV7)", lambda b: b is not None and b.rv_past_7d is not None and b.dvol < b.rv_past_7d),
    ]

    for label, cond in buckets:
        sub = [(ts, p) for ts, p, b in trades if cond(b)]
        ps = [p for _, p in sub]
        p25 = [p for ts, p in sub if datetime.fromtimestamp(ts / 1000, tz=UTC).year <= 2025]
        p26 = [p for ts, p in sub if datetime.fromtimestamp(ts / 1000, tz=UTC).year >= 2026]
        wr = sum(1 for x in ps if x > 0) / len(ps) * 100 if ps else 0.0
        print(
            f"  {label:<28} | N={len(ps):3d} 胜{wr:4.1f}% 净{sum(ps):+7.1f}U 均{mean(ps):+5.2f}U PF={pf_of(ps):.2f} "
            f"| 2025:{sum(p25):+6.1f}U(PF{pf_of(p25):.2f}) | 2026:{sum(p26):+6.1f}U(PF{pf_of(p26):.2f})"
        )


# ==============================================================================
# C2-b: Direction 3 H3b (BTC & ETH) sliced by Entry DVOL
# ==============================================================================
def run_c2_h3b(currency: str, bars: list[Bar]) -> None:
    from deep_dive_mr import agg_bars, load_coin
    from validate_h3b import run_h3b

    print(f"\n==================== {currency}: C2-b — 方向 3 H3b 按入场 DVOL 状态切片 ====================")
    bar_by_ts = {b.ts_ms: b for b in bars}
    h1, m1_ts, m1 = load_coin(f"{currency}USDT")
    h4 = agg_bars(h1, 4)
    trades = run_h3b(h4, m1_ts, m1, ema_span=60, z_thr=1.8, sl_pct=0.03)

    buckets = [
        ("全部交易 (基准)", lambda b: True),
        ("DVOL 低分位 (<= 60d P25)", lambda b: b is not None and b.dvol_pct_60d is not None and b.dvol_pct_60d <= 0.25),
        ("DVOL 中性 (P25 ~ P75)", lambda b: b is not None and b.dvol_pct_60d is not None and 0.25 < b.dvol_pct_60d < 0.75),
        ("DVOL 高分位 (>= 60d P75)", lambda b: b is not None and b.dvol_pct_60d is not None and b.dvol_pct_60d >= 0.75),
        ("IV 正常 (DVOL >= RV7)", lambda b: b is not None and b.rv_past_7d is not None and b.dvol >= b.rv_past_7d),
        ("IV 倒挂 (DVOL < RV7)", lambda b: b is not None and b.rv_past_7d is not None and b.dvol < b.rv_past_7d),
    ]

    for label, cond in buckets:
        sub = [t for t in trades if cond(bar_by_ts.get((t.entry_ms // 3_600_000) * 3_600_000))]
        ps = [t.pnl * 100.0 for t in sub]
        p25 = [t.pnl * 100.0 for t in sub if datetime.fromtimestamp(t.entry_ms / 1000, tz=UTC).year <= 2025]
        p26 = [t.pnl * 100.0 for t in sub if datetime.fromtimestamp(t.entry_ms / 1000, tz=UTC).year >= 2026]
        wr = sum(1 for x in ps if x > 0) / len(ps) * 100 if ps else 0.0
        print(
            f"  {label:<28} | N={len(ps):3d} 胜{wr:4.1f}% 净{sum(ps):+6.1f}% 均{mean(ps):+5.2f}% PF={pf_of(ps):.2f} "
            f"| 2025:{sum(p25):+5.1f}%(PF{pf_of(p25):.2f}) | 2026:{sum(p26):+5.1f}%(PF{pf_of(p26):.2f})"
        )


def main() -> None:
    btc_bars = load_aligned_bars("BTC")
    eth_bars = load_aligned_bars("ETH")

    run_c1_breakout("ETH", eth_bars)
    run_c1_breakout("BTC", btc_bars)
    run_c2_combo_b2(eth_bars)
    run_c2_h3b("ETH", eth_bars)
    run_c2_h3b("BTC", btc_bars)


if __name__ == "__main__":
    main()
