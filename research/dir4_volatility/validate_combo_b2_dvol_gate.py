"""Path-dependent validation of DVOL gating/sizing on mainline ETHUSDT COMBO_B2 + F2.

Tests true live-execution path dependency (blocking/scaling entries inside the
evaluate_hour loop), across:
  1. Full 2-year cycle (2024-12-01 ~ 2026-12-15)
  2. 4 Market Regimes + 106d chop period (2025-10 ~ 2026-01)
  3. Parameter plateau checks (P65/P70/P75/P80/P85, 30d/60d/90d lookback, DVOL-RV7)
  4. Control test: Pure local RV7 percentile (does Deribit DVOL truly add value over local RV?)
  5. Equal-MDD sizing multiplier (answering: if we size up to match baseline MDD, how much more do we make?)
"""

from __future__ import annotations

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
sys.path.insert(0, str(PROJECT_ROOT / "research" / "dir4_volatility"))

from analyze_volatility_landscape import START_EVAL_MS, load_aligned_bars
from eth_pulse_live.config import NORMAL_QUANTITY
from eth_pulse_live.strategy import ActivePosition, evaluate_hour
from zec_replay.data import Candle

FEE_RATE = 0.0005  # Taker 0.05% per side
DISASTER_STOP_PCT = 0.03
INIT_CAP = 1000.0  # 0.3 / 0.1 ETH baseline scale

REGIMES = [
    ("急跌熊", int(datetime(2024, 12, 1, tzinfo=UTC).timestamp() * 1000), int(datetime(2025, 4, 10, tzinfo=UTC).timestamp() * 1000)),
    ("暴涨牛", int(datetime(2025, 4, 10, tzinfo=UTC).timestamp() * 1000), int(datetime(2025, 8, 25, tzinfo=UTC).timestamp() * 1000)),
    ("阴跌前", int(datetime(2025, 8, 25, tzinfo=UTC).timestamp() * 1000), int(datetime(2026, 1, 1, tzinfo=UTC).timestamp() * 1000)),
    ("2026", int(datetime(2026, 1, 1, tzinfo=UTC).timestamp() * 1000), int(datetime(2027, 1, 1, tzinfo=UTC).timestamp() * 1000)),
]
CHOP_START_MS = int(datetime(2025, 10, 1, tzinfo=UTC).timestamp() * 1000)
CHOP_END_MS = int(datetime(2026, 1, 15, tzinfo=UTC).timestamp() * 1000)


def load_data():
    eth_bars = load_aligned_bars("ETH")
    # Compute 30d and 90d rolling percentiles for DVOL and 60d for RV7
    dvols = [b.dvol for b in eth_bars]
    rv7s = [b.rv_past_7d for b in eth_bars]
    feat_by_ts: dict[int, dict[str, float | None]] = {}
    for i, b in enumerate(eth_bars):
        p30 = None
        if i >= 30 * 24:
            w = dvols[i - 30 * 24 : i + 1 : 6]
            p30 = sum(1 for x in w if x <= dvols[i]) / len(w)
        feat_by_ts[b.ts_ms] = {
            "dvol": b.dvol,
            "rv7": b.rv_past_7d,
            "rv14": b.rv_past_14d,
            "p30": p30,
            "p60": b.dvol_pct_60d,
            "p90": b.dvol_pct_90d,
            "rv7_p60": b.rv7_pct_60d,
        }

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
    return h1_rows, m1_by_hour, candles, feat_by_ts


def simulate_combo_b2(h1_rows, m1_by_hour, candles, feat_by_ts, size_mult_fn):
    """True path-dependent simulation. size_mult_fn(feat) returns float >= 0 (0 = block entry)."""
    scale = 0.3 / float(NORMAL_QUANTITY)
    active: ActivePosition | None = None
    active_mult = 1.0
    trades: list[tuple[int, float]] = []  # (close_ms, pnl_u)
    daily_pnl: dict[int, float] = defaultdict(float)

    for i in range(60, len(h1_rows)):
        open_ms = h1_rows[i][0]
        if open_ms < START_EVAL_MS:
            continue
        cur_m1 = m1_by_hour.get(open_ms, [])
        day = open_ms // 86_400_000

        # 1. Intra-hour -3% disaster hard stop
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
                qty = float(active.quantity) * scale * active_mult
                ep = active.entry_price
                xp = active.disaster_stop_price
                gross = (xp - ep) * qty if active.side == "LONG" else (ep - xp) * qty
                fee = (ep + xp) * qty * FEE_RATE
                pnl = gross - fee
                trades.append((open_ms, pnl))
                daily_pnl[day] += pnl
                active = None
                active_mult = 1.0

        prev_m1 = m1_by_hour.get(h1_rows[i - 1][0], [])
        win_start = max(0, i - 350)
        decision = evaluate_hour(candles[win_start : i + 1], cur_m1, active, prev_m1)
        close_px = h1_rows[i][5]

        # 2. Close / Reverse exit
        if decision.action in ("CLOSE", "REVERSE_LONG", "REVERSE_SHORT") and active is not None:
            qty = float(active.quantity) * scale * active_mult
            ep = active.entry_price
            gross = (close_px - ep) * qty if active.side == "LONG" else (ep - close_px) * qty
            fee = (ep + close_px) * qty * FEE_RATE
            pnl = gross - fee
            trades.append((open_ms, pnl))
            daily_pnl[day] += pnl
            active = None
            active_mult = 1.0

        # 3. Open / Reverse entry (apply DVOL size_mult_fn)
        if decision.action in ("OPEN_LONG", "OPEN_SHORT", "REVERSE_LONG", "REVERSE_SHORT") and decision.filtered_signal is not None:
            feat = feat_by_ts.get(open_ms)
            mult = size_mult_fn(feat) if feat is not None else 1.0
            if mult > 0.0:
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
                active_mult = mult

    # Metrics
    ps = [p for _, p in trades]
    tot = sum(ps)
    wins = sum(1 for p in ps if p > 0)
    wr = wins / len(ps) * 100 if ps else 0.0
    g = sum(p for p in ps if p > 0)
    l = -sum(p for p in ps if p < 0)
    pf = g / l if l > 0 else 99.9

    # Daily equity curve (745 days) for MDD, Sharpe, Calmar
    d0 = START_EVAL_MS // 86_400_000
    d1 = h1_rows[-1][0] // 86_400_000
    eq = INIT_CAP
    peak = INIT_CAP
    mdd_u = 0.0
    mdd_pct = 0.0
    d_rets = []
    for d in range(d0, d1 + 1):
        p = daily_pnl.get(d, 0.0)
        d_rets.append(p / INIT_CAP)
        eq += p
        if eq > peak:
            peak = eq
        dd_u = eq - peak
        dd_pct = dd_u / peak
        if dd_u < mdd_u:
            mdd_u = dd_u
        if dd_pct < mdd_pct:
            mdd_pct = dd_pct

    years = (d1 - d0 + 1) / 365.0
    ann_ret = (tot / INIT_CAP) / years
    calmar = ann_ret / abs(mdd_pct) if mdd_pct < 0 else 99.9
    sd = statistics.stdev(d_rets) if len(d_rets) > 1 else 0.0
    sharpe = (statistics.mean(d_rets) / sd) * math.sqrt(365.0) if sd > 0 else 0.0

    reg_pnls = {}
    for name, t0, t1 in REGIMES:
        reg_pnls[name] = sum(p for ts, p in trades if t0 <= ts < t1)
    chop_pnl = sum(p for ts, p in trades if CHOP_START_MS <= ts < CHOP_END_MS)

    return {
        "n": len(ps),
        "wr": wr,
        "tot": tot,
        "pf": pf,
        "mdd_u": mdd_u,
        "mdd_pct": mdd_pct * 100.0,
        "sharpe": sharpe,
        "calmar": calmar,
        "regs": reg_pnls,
        "chop": chop_pnl,
    }


def main() -> None:
    print("Loading 2-year ETH 1h/1m klines + Deribit DVOL...")
    h1_rows, m1_by_hour, candles, feat_by_ts = load_data()

    schemes = [
        # Baseline
        ("0. 现行主线 COMBO_B2 (无过滤)", lambda f: 1.0),
        # Hard filter: DVOL percentile plateau (60d)
        ("1a. 屏蔽 DVOL >= 60d P85", lambda f: 0.0 if (f["p60"] is not None and f["p60"] >= 0.85) else 1.0),
        ("1b. 屏蔽 DVOL >= 60d P80", lambda f: 0.0 if (f["p60"] is not None and f["p60"] >= 0.80) else 1.0),
        ("1c. 屏蔽 DVOL >= 60d P75", lambda f: 0.0 if (f["p60"] is not None and f["p60"] >= 0.75) else 1.0),
        ("1d. 屏蔽 DVOL >= 60d P70", lambda f: 0.0 if (f["p60"] is not None and f["p60"] >= 0.70) else 1.0),
        ("1e. 屏蔽 DVOL >= 60d P65", lambda f: 0.0 if (f["p60"] is not None and f["p60"] >= 0.65) else 1.0),
        # Lookback window plateau (30d / 90d)
        ("1f. 屏蔽 DVOL >= 30d P75", lambda f: 0.0 if (f["p30"] is not None and f["p30"] >= 0.75) else 1.0),
        ("1g. 屏蔽 DVOL >= 90d P75", lambda f: 0.0 if (f["p90"] is not None and f["p90"] >= 0.75) else 1.0),
        # Hard filter: IV inversion plateau (DVOL - RV7)
        ("2a. 屏蔽倒挂 (DVOL - RV7 < -5)", lambda f: 0.0 if (f["rv7"] is not None and f["dvol"] - f["rv7"] < -5.0) else 1.0),
        ("2b. 屏蔽倒挂 (DVOL < RV7)", lambda f: 0.0 if (f["rv7"] is not None and f["dvol"] < f["rv7"]) else 1.0),
        ("2c. 屏蔽倒挂 (DVOL - RV7 < +3)", lambda f: 0.0 if (f["rv7"] is not None and f["dvol"] - f["rv7"] < 3.0) else 1.0),
        ("2d. 屏蔽倒挂 (DVOL < RV14)", lambda f: 0.0 if (f["rv14"] is not None and f["dvol"] < f["rv14"]) else 1.0),
        # Soft sizing (half size in bad regime)
        ("3a. 高波降半 (P75+ 0.5x)", lambda f: 0.5 if (f["p60"] is not None and f["p60"] >= 0.75) else 1.0),
        ("3b. 倒挂降半 (DVOL<RV7 0.5x)", lambda f: 0.5 if (f["rv7"] is not None and f["dvol"] < f["rv7"]) else 1.0),
        # Tiered sizing (low vol boost + high vol filter)
        ("4a. 分级: <=P25 1.5x | P25-75 1x | >=P75 0", lambda f: 0.0 if (f["p60"] is not None and f["p60"] >= 0.75) else (1.5 if (f["p60"] is not None and f["p60"] <= 0.25) else 1.0)),
        ("4b. 分级: <=P25 1.5x | P25-75 0.5x | >=P75 0", lambda f: 0.0 if (f["p60"] is not None and f["p60"] >= 0.75) else (1.5 if (f["p60"] is not None and f["p60"] <= 0.25) else 0.5)),
        ("4c. 双排雷: DVOL<P75 且 DVOL>=RV7", lambda f: 0.0 if ((f["p60"] is not None and f["p60"] >= 0.75) or (f["rv7"] is not None and f["dvol"] < f["rv7"])) else 1.0),
        # Control: Pure local RV7 (NO Deribit API needed!)
        ("5a. [对照] 纯本地屏蔽 RV7 >= 60d P75", lambda f: 0.0 if (f["rv7_p60"] is not None and f["rv7_p60"] >= 0.75) else 1.0),
        ("5b. [对照] 纯本地屏蔽 RV7 >= 60d P70", lambda f: 0.0 if (f["rv7_p60"] is not None and f["rv7_p60"] >= 0.70) else 1.0),
        ("5c. [对照] 纯本地屏蔽 RV7 >= 60d P80", lambda f: 0.0 if (f["rv7_p60"] is not None and f["rv7_p60"] >= 0.80) else 1.0),
    ]

    print("\n=== 真实路径依赖回测对照（0.3/0.1 ETH 口径，初始 1,000 U，扣双边 0.10% Taker）===")
    base_mdd = None
    for name, fn in schemes:
        res = simulate_combo_b2(h1_rows, m1_by_hour, candles, feat_by_ts, fn)
        if base_mdd is None:
            base_mdd = abs(res["mdd_u"])
        eq_mdd_mult = base_mdd / abs(res["mdd_u"]) if res["mdd_u"] < 0 else 1.0
        eq_mdd_profit = res["tot"] * eq_mdd_mult
        regs = res["regs"]
        print(
            f"{name:<42} | N={res['n']:3d} 胜{res['wr']:4.1f}% 净{res['tot']:+6.1f}U PF={res['pf']:.2f} "
            f"MDD={res['mdd_u']:+6.1f}U({res['mdd_pct']:5.1f}%) Sh={res['sharpe']:.2f} Cal={res['calmar']:.2f} "
            f"| 等回撤加仓:{eq_mdd_mult:.2f}x→{eq_mdd_profit:+6.1f}U "
            f"| 熊{regs['急跌熊']:+5.0f} 牛{regs['暴涨牛']:+5.0f} 阴{regs['阴跌前']:+5.0f} 26年{regs['2026']:+5.0f} 震荡{res['chop']:+5.0f}"
        )


if __name__ == "__main__":
    main()
