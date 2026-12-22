"""400 U 实盘级真实美元账本回测：
- 策略 H3b（剔除 ETH，仅跑 BTC / SOL / ZEC / BNB，优先级 BTC > SOL > ZEC > BNB）
- 4h EMA60 + Z >= 1.8，止盈锁定开仓 MA20，硬止损 2.0 * ATR14（[2%, 8%]），72h 超时平仓
- 真实 Binance Futures 步长（stepSize）与最小名义下单额（minNotional）约束
- 同时输出与主线 ETHUSDT COMBO_B2 + F2（0.3/0.1 ETH）在同一 400 U 账户同跑的合并美元账本！

用法：
    uv run python research/dir3_mean_reversion/backtest_400u_4coins.py
"""

from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
import math
from pathlib import Path
import sqlite3
import statistics
import sys

import requests

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from eth_pulse_live.strategy import ActivePosition, evaluate_hour
from zec_replay.data import Candle

from deep_dive_mr import START_MS, Y2026_MS, agg_bars
from validate_5coins_pool import RichTrade, load_coin_any, run_h3b_coin

PRIORITY_SYMBOLS = ["BTCUSDT", "SOLUSDT", "ZECUSDT", "BNBUSDT"]
PRIORITY_RANK = {s: idx for idx, s in enumerate(PRIORITY_SYMBOLS)}
INIT_CAPITAL = 400.0
LEVERAGE = 10.0

# Fallback Binance Futures filters if network hiccups
DEFAULT_FILTERS = {
    "BTCUSDT": (0.001, 100.0),
    "SOLUSDT": (0.01, 5.0),
    "ZECUSDT": (0.001, 5.0),
    "BNBUSDT": (0.01, 5.0),
}


def fetch_binance_filters(symbols: list[str]) -> dict[str, tuple[float, float]]:
    out = dict(DEFAULT_FILTERS)
    try:
        resp = requests.get("https://fapi.binance.com/fapi/v1/exchangeInfo", timeout=10)
        resp.raise_for_status()
        info = resp.json()
        for item in info.get("symbols", []):
            sym = item.get("symbol")
            if sym not in out:
                continue
            step = out[sym][0]
            min_notional = out[sym][1]
            for f in item.get("filters", []):
                if f.get("filterType") == "LOT_SIZE":
                    step = float(f["stepSize"])
                elif f.get("filterType") == "MIN_NOTIONAL":
                    min_notional = float(f["notional"])
            out[sym] = (step, min_notional)
    except Exception as exc:
        print(f"[WARN] 拉取 exchangeInfo 失败，使用内置规则: {exc}", flush=True)
    return out


@dataclass(slots=True)
class UsdTrade:
    symbol: str
    entry_ms: int
    exit_ms: int
    side: int
    notional: float
    qty: float
    sl_pct: float
    pnl_usd: float
    reason: str


def run_h3b_with_entry_px(
    symbol: str,
    h4: list[tuple],
    f_ts: list[int],
    f_bars: list[tuple],
    step_min: int,
) -> list[tuple[RichTrade, float]]:
    """返回 (RichTrade, entry_price) 列表，以便按交易所 stepSize 精确折算张数与美元盈亏。"""
    trs = run_h3b_coin(
        symbol, h4, f_ts, f_bars, step_min,
        ema_span=60, z_thr=1.8, sl_mode="atr", sl_param=2.0,
    )
    # Map entry_ms -> entry_price (close of previous 4h bar)
    px_map = {h4[i + 1][0]: h4[i][5] for i in range(len(h4) - 1)}
    return [(t, px_map[t.entry_ms]) for t in trs]


def simulate_usd_ledger(
    candidates: list[tuple[RichTrade, float]],
    filters: dict[str, tuple[float, float]],
    *,
    risk_usd: float,
    max_slots: int,
    max_notional: float,
) -> tuple[list[UsdTrade], dict]:
    ordered = sorted(candidates, key=lambda x: (x[0].entry_ms, PRIORITY_RANK[x[0].symbol]))
    active: list[UsdTrade] = []
    taken: list[UsdTrade] = []
    skip_full = 0
    skip_min = 0
    max_concurrent_margin = 0.0

    for t, entry_px in ordered:
        active = [a for a in active if a.exit_ms > t.entry_ms]
        if any(a.symbol == t.symbol for a in active) or len(active) >= max_slots:
            skip_full += 1
            continue

        raw_notional = min(max_notional, risk_usd / max(t.sl_pct, 0.015))
        step, min_notional = filters[t.symbol]
        qty = math.floor((raw_notional / entry_px) / step) * step
        actual_notional = qty * entry_px
        if qty <= 0 or actual_notional < min_notional:
            skip_min += 1
            continue

        pnl_usd = actual_notional * t.pnl
        ut = UsdTrade(t.symbol, t.entry_ms, t.exit_ms, t.side, actual_notional, qty, t.sl_pct, pnl_usd, t.reason)
        active.append(ut)
        taken.append(ut)
        cur_margin = sum(a.notional for a in active) / LEVERAGE
        if cur_margin > max_concurrent_margin:
            max_concurrent_margin = cur_margin

    taken.sort(key=lambda x: x.exit_ms)
    eq = INIT_CAPITAL
    peak = INIT_CAPITAL
    min_eq = INIT_CAPITAL
    max_dd_usd = 0.0
    max_dd_pct = 0.0
    wins_usd = 0.0
    loss_usd = 0.0
    win_cnt = 0
    worst_tr = 0.0
    cur_loss_streak = 0
    max_loss_streak = 0
    pnl25 = 0.0
    pnl26 = 0.0
    by_sym_cnt: dict[str, int] = defaultdict(int)
    by_sym_pnl: dict[str, float] = defaultdict(float)

    for tr in taken:
        eq += tr.pnl_usd
        if eq > peak:
            peak = eq
        if eq < min_eq:
            min_eq = eq
        dd_u = eq - peak
        dd_p = dd_u / peak
        if dd_u < max_dd_usd:
            max_dd_usd = dd_u
        if dd_p < max_dd_pct:
            max_dd_pct = dd_p
        if tr.pnl_usd > 0:
            wins_usd += tr.pnl_usd
            win_cnt += 1
            cur_loss_streak = 0
        else:
            loss_usd += -tr.pnl_usd
            cur_loss_streak += 1
            if cur_loss_streak > max_loss_streak:
                max_loss_streak = cur_loss_streak
        if tr.pnl_usd < worst_tr:
            worst_tr = tr.pnl_usd
        if tr.entry_ms < Y2026_MS:
            pnl25 += tr.pnl_usd
        else:
            pnl26 += tr.pnl_usd
        by_sym_cnt[tr.symbol] += 1
        by_sym_pnl[tr.symbol] += tr.pnl_usd

    pf = wins_usd / loss_usd if loss_usd > 1e-9 else 9.99
    stats = {
        "n": len(taken),
        "skip_full": skip_full,
        "skip_min": skip_min,
        "wr": win_cnt / len(taken) if taken else 0.0,
        "net_usd": eq - INIT_CAPITAL,
        "end_eq": eq,
        "min_eq": min_eq,
        "pf": pf,
        "max_dd_usd": max_dd_usd,
        "max_dd_pct": max_dd_pct,
        "worst_tr": worst_tr,
        "max_loss_streak": max_loss_streak,
        "max_margin": max_concurrent_margin,
        "pnl25": pnl25,
        "pnl26": pnl26,
        "by_sym_cnt": dict(by_sym_cnt),
        "by_sym_pnl": dict(by_sym_pnl),
    }
    return taken, stats


def replay_eth_mainline_usd() -> tuple[dict[int, float], float]:
    """回放主线 ETHUSDT COMBO_B2 + F2（实盘 0.3 / 0.1 ETH 口径），返回每日美元盈亏及最大单笔保证金(10x)。"""
    uri = f"{(PROJECT_ROOT / 'data' / 'ETHUSDT_202412_2026_klines.sqlite3').resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=10)) as db:
        h1_rows = db.execute(
            "SELECT open_time_ms, close_time_ms, open, high, low, close, volume_eth "
            "FROM klines_1h ORDER BY open_time_ms"
        ).fetchall()
        m1_rows = db.execute(
            "SELECT open_time_ms, open, high, low, close FROM klines_1m ORDER BY open_time_ms"
        ).fetchall()

    m1_by_hour: dict[int, list[dict]] = defaultdict(list)
    for r in m1_rows:
        hr = (r[0] // 3_600_000) * 3_600_000
        m1_by_hour[hr].append({"open": r[1], "high": r[2], "low": r[3], "close": r[4], "ts": r[0]})

    candles = tuple(
        Candle(
            open_time=datetime.fromtimestamp(r[0] / 1000, tz=UTC),
            close_time=datetime.fromtimestamp(r[1] / 1000, tz=UTC),
            open=r[2], high=r[3], low=r[4], close=r[5], volume=r[6],
        )
        for r in h1_rows
    )

    from eth_pulse_live.config import NORMAL_QUANTITY
    scale = 0.3 / float(NORMAL_QUANTITY)
    daily_usd: dict[int, float] = defaultdict(float)
    active: ActivePosition | None = None
    max_margin = 0.0

    for i in range(60, len(h1_rows)):
        open_ms = h1_rows[i][0]
        if open_ms < START_MS:
            continue
        cur_m1 = m1_by_hour.get(open_ms, [])
        day = open_ms // 86_400_000

        if active is not None and active.disaster_stop_price is not None:
            hit = any(
                (active.side == "LONG" and b["low"] <= active.disaster_stop_price)
                or (active.side == "SHORT" and b["high"] >= active.disaster_stop_price)
                for b in cur_m1
            )
            if hit:
                qty = float(active.quantity) * scale
                ep, xp = active.entry_price, active.disaster_stop_price
                gross = (xp - ep) * qty if active.side == "LONG" else (ep - xp) * qty
                daily_usd[day] += gross - (ep + xp) * qty * 0.0005
                active = None

        prev_m1 = m1_by_hour.get(h1_rows[i - 1][0], [])
        decision = evaluate_hour(candles[max(0, i - 350) : i + 1], cur_m1, active, prev_m1)
        close_px = h1_rows[i][5]

        if decision.action in ("CLOSE", "REVERSE_LONG", "REVERSE_SHORT") and active is not None:
            qty = float(active.quantity) * scale
            ep = active.entry_price
            gross = (close_px - ep) * qty if active.side == "LONG" else (ep - close_px) * qty
            daily_usd[day] += gross - (ep + close_px) * qty * 0.0005
            active = None

        if decision.action in ("OPEN_LONG", "OPEN_SHORT", "REVERSE_LONG", "REVERSE_SHORT") and decision.filtered_signal is not None:
            side = "LONG" if decision.action.endswith("LONG") else "SHORT"
            open_qty = decision.open_quantity if decision.open_quantity is not None else Decimal(str(decision.filtered_signal.quantity))
            stop_px = close_px * 0.97 if side == "LONG" else close_px * 1.03
            active = ActivePosition(
                side=side, quantity=open_qty, entry_price=close_px,
                opened_at=candles[i].open_time, reason=decision.filtered_signal.reason,
                invalidation=decision.filtered_signal.invalidation, disaster_stop_price=stop_px,
            )
            m = float(open_qty) * scale * close_px / LEVERAGE
            if m > max_margin:
                max_margin = m

    return daily_usd, max_margin


def daily_usd_stats(days: list[int], daily_series: list[float]) -> dict:
    eq = INIT_CAPITAL
    peak = INIT_CAPITAL
    min_eq = INIT_CAPITAL
    max_dd_u = 0.0
    max_dd_p = 0.0
    pnl25 = 0.0
    pnl26 = 0.0
    d26 = Y2026_MS // 86_400_000
    for d, pnl in zip(days, daily_series):
        eq += pnl
        if eq > peak:
            peak = eq
        if eq < min_eq:
            min_eq = eq
        if eq - peak < max_dd_u:
            max_dd_u = eq - peak
        if (eq - peak) / peak < max_dd_p:
            max_dd_p = (eq - peak) / peak
        if d < d26:
            pnl25 += pnl
        else:
            pnl26 += pnl
    rets = [p / INIT_CAPITAL for p in daily_series]
    mu = statistics.mean(rets)
    sd = statistics.stdev(rets) if len(rets) > 1 else 0.0
    sharpe = (mu / sd * math.sqrt(365)) if sd > 1e-12 else 0.0
    years = len(days) / 365.0
    calmar = ((eq - INIT_CAPITAL) / years) / abs(max_dd_u) if abs(max_dd_u) > 1e-9 else 0.0
    return {
        "net_u": eq - INIT_CAPITAL,
        "end_eq": eq,
        "min_eq": min_eq,
        "dd_u": max_dd_u,
        "dd_p": max_dd_p,
        "sharpe": sharpe,
        "calmar": calmar,
        "pnl25": pnl25,
        "pnl26": pnl26,
    }


def main() -> None:
    filters = fetch_binance_filters(PRIORITY_SYMBOLS)
    print("Binance Futures 真实合约规格:")
    for s in PRIORITY_SYMBOLS:
        step, mn = filters[s]
        print(f"  {s:<8} stepSize={step:<6} minNotional={mn:.1f} USDT")

    candidates: list[tuple[RichTrade, float]] = []
    for sym in PRIORITY_SYMBOLS:
        h1, f_ts, f_bars, step_min = load_coin_any(sym)
        h4 = agg_bars(h1, 4)
        candidates.extend(run_h3b_with_entry_px(sym, h4, f_ts, f_bars, step_min))

    print("\n" + "=" * 112)
    print("一、H3b 独立 4 币（BTC > SOL > ZEC > BNB，剔除 ETH）400 U 真实美元账本（10x 杠杆，含步长/最小额）")
    print("=" * 112)
    hdr = f"{'配置 (R / 上限 / max)':<26} {'成交':>4} {'满跳':>4} {'额跳':>4} {'胜率':>6} {'两年净利':>9} {'期末净值':>9} {'最低净值':>8} {'最大回撤':>14} {'PF':>5} {'最差单':>8} {'连亏':>4} {'峰值押金':>8} {'25年':>8} {'26年':>8}"
    print(hdr)
    print("-" * len(hdr))

    r10_trades: list[UsdTrade] = []
    r6_trades: list[UsdTrade] = []
    for label, r_u, cap_u, ms in [
        ("R=6U  上限300U max2", 6.0, 300.0, 2),
        ("R=8U  上限400U max2", 8.0, 400.0, 2),
        ("R=10U 上限400U max2", 10.0, 400.0, 2),
        ("R=10U 上限500U max2", 10.0, 500.0, 2),
        ("R=10U 上限500U max3", 10.0, 500.0, 3),
    ]:
        trs, st = simulate_usd_ledger(candidates, filters, risk_usd=r_u, max_slots=ms, max_notional=cap_u)
        if label == "R=10U 上限400U max2":
            r10_trades = trs
        if label == "R=6U  上限300U max2":
            r6_trades = trs
        print(
            f"{label:<26} {st['n']:>4d} {st['skip_full']:>4d} {st['skip_min']:>4d} {st['wr']*100:>5.1f}% "
            f"{st['net_usd']:>+8.1f}U {st['end_eq']:>8.1f}U {st['min_eq']:>7.1f}U "
            f"{st['max_dd_usd']:>+6.1f}U({st['max_dd_pct']*100:>5.1f}%) {st['pf']:>5.2f} "
            f"{st['worst_tr']:>+7.1f}U {st['max_loss_streak']:>4d} {st['max_margin']:>7.1f}U "
            f"{st['pnl25']:>+7.1f}U {st['pnl26']:>+7.1f}U"
        )

    # Breakdown of R=10U 上限400U max2 by coin
    _, st10 = simulate_usd_ledger(candidates, filters, risk_usd=10.0, max_slots=2, max_notional=400.0)
    print("\n【R=10U / 上限400U / max2 各币种美元贡献拆解】")
    for s in PRIORITY_SYMBOLS:
        c = st10["by_sym_cnt"].get(s, 0)
        p = st10["by_sym_pnl"].get(s, 0.0)
        print(f"  {s:<8}: {c:2d} 笔 | 净利 {p:+7.1f} U")

    print("\n正在回放主线 ETHUSDT COMBO_B2 + F2（0.3/0.1 ETH）以计算同账户合并账本...", flush=True)
    eth_daily, eth_max_margin = replay_eth_mainline_usd()

    def trades_to_daily(trs: list[UsdTrade]) -> dict[int, float]:
        dmap: dict[int, float] = defaultdict(float)
        for tr in trs:
            dmap[tr.exit_ms // 86_400_000] += tr.pnl_usd
        return dmap

    d0 = START_MS // 86_400_000
    d1 = max(eth_daily.keys())
    days = list(range(d0, d1 + 1))

    s_eth = [eth_daily.get(d, 0.0) for d in days]
    d_r6 = trades_to_daily(r6_trades)
    d_r10 = trades_to_daily(r10_trades)
    s_r6 = [d_r6.get(d, 0.0) for d in days]
    s_r10 = [d_r10.get(d, 0.0) for d in days]

    print("\n" + "=" * 106)
    print(f"二、同一个 400 U 账户合并账本（主线 ETH 0.3/0.1 峰值押金 {eth_max_margin:.1f}U @10x）")
    print("=" * 106)
    hdr2 = f"{'账户实盘组合':<34} {'两年净利':>9} {'期末净值':>9} {'最低净值':>8} {'最大回撤':>15} {'夏普':>6} {'卡玛':>6} {'2025':>8} {'2026':>8}"
    print(hdr2)
    print("-" * len(hdr2))
    for name, ser in [
        ("仅主线 ETH (0.3/0.1 ETH)", s_eth),
        ("仅 H3b 4币 (R=6U, 上限300U, max2)", s_r6),
        ("仅 H3b 4币 (R=10U, 上限400U, max2)", s_r10),
        ("合并：主线 ETH + H3b 4币 (R=6U)", [a + b for a, b in zip(s_eth, s_r6)]),
        ("合并：主线 ETH + H3b 4币 (R=10U)", [a + b for a, b in zip(s_eth, s_r10)]),
    ]:
        st = daily_usd_stats(days, ser)
        print(
            f"{name:<34} {st['net_u']:>+8.1f}U {st['end_eq']:>8.1f}U {st['min_eq']:>7.1f}U "
            f"{st['dd_u']:>+6.1f}U({st['dd_p']*100:>5.1f}%) {st['sharpe']:>6.2f} {st['calmar']:>6.2f} "
            f"{st['pnl25']:>+7.1f}U {st['pnl26']:>+7.1f}U"
        )


if __name__ == "__main__":
    main()
