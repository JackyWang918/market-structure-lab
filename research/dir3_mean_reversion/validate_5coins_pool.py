"""5 币种（ETH / BTC / SOL / BNB / ZEC）样本外复验 + ATR 自适应硬止损 + 共享资金池回测。

其中 SOLUSDT、BNBUSDT 为纯样本外新增币种（未参与 H3b 发现）。

用法：
    uv run python research/dir3_mean_reversion/validate_5coins_pool.py
"""

from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
import math
from pathlib import Path
import sqlite3
import statistics
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "data"
sys.path.insert(0, str(Path(__file__).resolve().parent))

from deep_dive_mr import (
    CHOP_END_MS,
    CHOP_START_MS,
    START_MS,
    Y2026_MS,
    Trade,
    agg_bars,
    calc_atr,
    calc_ema,
    calc_ma_std,
    sim_1m_exit,
    summarize,
)

SYMBOLS = ["ETHUSDT", "BTCUSDT", "SOLUSDT", "BNBUSDT", "ZECUSDT"]


def load_coin_any(symbol: str) -> tuple[list[tuple], list[int], list[tuple], int]:
    """返回 (h1, fine_ts, fine_bars, fine_step_min)，自动兼容 klines_1m 与 klines_5m。"""
    path = DATA_DIR / f"{symbol}_202412_2026_klines.sqlite3"
    uri = f"{path.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=10)) as db:
        h1 = db.execute(
            "SELECT open_time_ms, close_time_ms, open, high, low, close, volume_usdt "
            "FROM klines_1h ORDER BY open_time_ms"
        ).fetchall()
        tbls = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        has_1m = False
        if "klines_1m" in tbls:
            has_1m = db.execute("SELECT COUNT(*) FROM klines_1m").fetchone()[0] > 0
        if has_1m:
            fine = db.execute(
                "SELECT open_time_ms, open, high, low, close FROM klines_1m ORDER BY open_time_ms"
            ).fetchall()
            step_min = 1
        else:
            fine = db.execute(
                "SELECT open_time_ms, open, high, low, close FROM klines_5m ORDER BY open_time_ms"
            ).fetchall()
            step_min = 5
    return h1, [r[0] for r in fine], fine, step_min


@dataclass(slots=True)
class RichTrade:
    symbol: str
    entry_ms: int
    exit_ms: int
    side: int
    pnl: float
    sl_pct: float
    reason: str


def run_h3b_coin(
    symbol: str,
    h4: list[tuple],
    fine_ts: list[int],
    fine_bars: list[tuple],
    fine_step_min: int,
    *,
    ema_span: int = 60,
    z_thr: float = 1.8,
    sl_mode: str = "fixed",  # "fixed" or "atr"
    sl_param: float = 0.03,  # fixed % or ATR multiplier
    max_hold_h: int = 72,
    fee_open: float = 0.0005,
    fee_tp: float = 0.0002,
    fee_sl: float = 0.0005,
) -> list[RichTrade]:
    closes = [r[5] for r in h4]
    ma20, sd20 = calc_ma_std(closes, 20)
    ema = calc_ema(closes, ema_span)
    atr14 = calc_atr(h4, 14)

    trades: list[RichTrade] = []
    next_free = 0
    max_hold_bars = (max_hold_h * 60) // fine_step_min
    for i in range(max(ema_span, 25), len(h4) - 1):
        entry_ms = h4[i + 1][0]
        if entry_ms < START_MS or entry_ms < next_free:
            continue
        if math.isnan(ma20[i]) or sd20[i] <= 1e-12 or math.isnan(atr14[i]):
            continue
        c = closes[i]
        z = (c - ma20[i]) / sd20[i]
        side = 0
        if c > ema[i] and z <= -z_thr:
            side = 1
        elif c < ema[i] and z >= z_thr:
            side = -1
        if side == 0:
            continue

        if sl_mode == "fixed":
            sl_pct = sl_param
        else:
            sl_pct = max(0.02, min(0.08, (atr14[i] * sl_param) / c))

        sl_p = c * (1.0 - sl_pct) if side == 1 else c * (1.0 + sl_pct)
        tp_p = ma20[i]
        tr = sim_1m_exit(fine_ts, fine_bars, entry_ms, c, side, sl_p, tp_p, max_hold_bars, fee_open, fee_tp, fee_sl)
        trades.append(RichTrade(symbol, tr.entry_ms, tr.exit_ms, tr.side, tr.pnl, sl_pct, tr.reason))
        next_free = tr.exit_ms + fine_step_min * 60_000
    return trades


def to_base(trs: list[RichTrade]) -> list[Trade]:
    return [Trade(t.entry_ms, t.exit_ms, t.side, t.pnl, t.reason) for t in trs]


def simulate_shared_pool(
    all_trades: list[RichTrade],
    *,
    max_slots: int,
    slot_notional: float,
    risk_budget: float | None = None,
    max_notional_per_trade: float = 1.0,
) -> dict:
    """按时间顺序模拟共享资金池（超出 max_slots 的并发信号跳过）。"""
    ordered = sorted(all_trades, key=lambda t: (t.entry_ms, t.symbol))
    active: list[RichTrade] = []
    taken: list[Trade] = []
    skipped = 0

    for t in ordered:
        # Remove already closed trades before t.entry_ms
        active = [a for a in active if a.exit_ms > t.entry_ms]
        # Skip if already holding same symbol or pool full
        if any(a.symbol == t.symbol for a in active) or len(active) >= max_slots:
            skipped += 1
            continue
        active.append(t)
        if risk_budget is not None:
            notional = min(max_notional_per_trade, risk_budget / max(t.sl_pct, 0.015))
        else:
            notional = slot_notional
        taken.append(Trade(t.entry_ms, t.exit_ms, t.side, t.pnl * notional, t.reason))

    taken.sort(key=lambda x: x.exit_ms)
    s = summarize(taken)
    daily: dict[int, float] = defaultdict(float)
    for x in taken:
        daily[x.exit_ms // 86_400_000] += x.pnl
    d0 = START_MS // 86_400_000
    days = [daily.get(d, 0.0) for d in range(d0, d0 + 745)]
    mu = statistics.mean(days)
    sd = statistics.stdev(days) if len(days) > 1 else 0.0
    sharpe = (mu / sd * math.sqrt(365)) if sd > 1e-12 else 0.0
    calmar = (s["net"] / 2.04) / abs(s["dd"]) if abs(s["dd"]) > 1e-9 else 0.0
    s.update({"skipped": skipped, "sharpe": sharpe, "calmar": calmar})
    return s


def main() -> None:
    cache = {}
    for sym in SYMBOLS:
        h1, f_ts, f_bars, step_min = load_coin_any(sym)
        cache[sym] = (agg_bars(h1, 4), f_ts, f_bars, step_min)

    print("=" * 108)
    print("一、5 币种 H3b 复验（SOL / BNB 为纯样本外新币！4h EMA60 + Z>=1.8，原固定止损 3%/ZEC 5%）")
    print("=" * 108)
    hdr = f"{'币种':<10} {'样本属性':<8} {'笔数':>4} {'胜率':>6} {'两年净利':>8} {'PF':>5} {'最大回撤':>8} {'2025':>7} {'2026':>7} {'多PF':>6} {'空PF':>6} {'0.14%PF':>7}"
    print(hdr)
    print("-" * len(hdr))
    fixed_all: list[RichTrade] = []
    for sym in SYMBOLS:
        h4, f_ts, f_bars, step_min = cache[sym]
        sl = 0.05 if sym == "ZECUSDT" else 0.03
        trs = run_h3b_coin(sym, h4, f_ts, f_bars, step_min, z_thr=1.8, sl_mode="fixed", sl_param=sl)
        trs_strict = run_h3b_coin(
            sym, h4, f_ts, f_bars, step_min, z_thr=1.8, sl_mode="fixed", sl_param=sl,
            fee_open=0.0007, fee_tp=0.0007, fee_sl=0.0007
        )
        fixed_all.extend(trs)
        s = summarize(to_base(trs))
        s_l = summarize(to_base([t for t in trs if t.side == 1]))
        s_s = summarize(to_base([t for t in trs if t.side == -1]))
        s_st = summarize(to_base(trs_strict))
        tag = "样本外★" if sym in ("SOLUSDT", "BNBUSDT") else "原样本"
        print(
            f"{sym:<10} {tag:<8} {s['n']:>4d} {s['wr']*100:>5.1f}% {s['net']*100:>+7.1f}% {s['pf']:>5.2f} "
            f"{s['dd']*100:>7.1f}% {s['net25']*100:>+6.1f}% {s['net26']*100:>+6.1f}% "
            f"{s_l['pf']:>6.2f} {s_s['pf']:>6.2f} {s_st['pf']:>7.2f}"
        )

    print("\n" + "=" * 108)
    print("二、ATR 自适应硬止损统一规则对比（无需人工区分 3% vs 5%，全 5 币统一一套公式）")
    print("=" * 108)
    hdr2 = f"{'止损规则':<22} {'总笔数':>5} {'总胜率':>6} {'5币总净利':>9} {'总PF':>5} {'ETH':>6} {'BTC':>6} {'SOL★':>6} {'BNB★':>6} {'ZEC':>6} {'25年':>7} {'26年':>7}"
    print(hdr2)
    print("-" * len(hdr2))
    atr_best_trades: list[RichTrade] = []
    for label, mode, param in [
        ("固定 3% (ZEC 5%)", "fixed", 0.03),
        ("统一 1.5 * ATR14", "atr", 1.5),
        ("统一 2.0 * ATR14", "atr", 2.0),
        ("统一 2.5 * ATR14", "atr", 2.5),
        ("统一 3.0 * ATR14", "atr", 3.0),
    ]:
        grp: list[RichTrade] = []
        pfs = {}
        for sym in SYMBOLS:
            h4, f_ts, f_bars, step_min = cache[sym]
            p = (0.05 if sym == "ZECUSDT" else 0.03) if mode == "fixed" else param
            trs = run_h3b_coin(sym, h4, f_ts, f_bars, step_min, z_thr=1.8, sl_mode=mode, sl_param=p)
            grp.extend(trs)
            pfs[sym] = summarize(to_base(trs))["pf"]
        if label == "统一 2.0 * ATR14":
            atr_best_trades = grp
        grp_sorted = sorted(grp, key=lambda t: t.entry_ms)
        s = summarize(to_base(grp_sorted))
        print(
            f"{label:<22} {s['n']:>5d} {s['wr']*100:>5.1f}% {s['net']*100:>+8.1f}% {s['pf']:>5.2f} "
            f"{pfs['ETHUSDT']:>6.2f} {pfs['BTCUSDT']:>6.2f} {pfs['SOLUSDT']:>6.2f} {pfs['BNBUSDT']:>6.2f} {pfs['ZECUSDT']:>6.2f} "
            f"{s['net25']*100:>+6.1f}% {s['net26']*100:>+6.1f}%"
        )

    print("\n" + "=" * 108)
    print("三、5 币持仓重叠分布（统一 2.0*ATR14 硬止损，按小时精确统计）")
    print("=" * 108)
    by_sym: dict[str, list[RichTrade]] = defaultdict(list)
    for t in atr_best_trades:
        by_sym[t.symbol].append(t)
    end_ms = max(t.exit_ms for t in atr_best_trades)
    STEP = 3_600_000
    n_hrs = (end_ms - START_MS) // STEP + 1
    cnt = Counter()
    for k in range(n_hrs):
        ts = START_MS + k * STEP
        c = sum(1 for sym in SYMBOLS if any(tr.entry_ms <= ts <= tr.exit_ms for tr in by_sym[sym]))
        cnt[c] += 1
    for c in range(6):
        print(f"  同时持仓 {c} 个币: {cnt[c]:5d} 小时 ({cnt[c]/n_hrs*100:5.2f}%)")

    print("\n" + "=" * 108)
    print("四、5 币共享资金池实盘方案对比（统一 2.0*ATR14 硬止损，Z>=1.8）")
    print("=" * 108)
    hdr4 = f"{'资金池方案':<36} {'成交笔':>5} {'跳过':>4} {'胜率':>6} {'两年净利':>8} {'最大回撤':>8} {'PF':>5} {'夏普':>6} {'卡玛':>6} {'25年':>7} {'26年':>7}"
    print(hdr4)
    print("-" * len(hdr4))
    pool_configs = [
        ("A. 死拆 5 份（每币 0.20x，全接）", 5, 0.20, None, 1.0),
        ("B. 共享池 max2（单笔 0.50x，满仓1.0x）", 2, 0.50, None, 1.0),
        ("C. 共享池 max3（单笔 0.50x，满仓1.5x）", 3, 0.50, None, 1.0),
        ("D. 共享池 max2 + 固定风险1.5%/笔", 2, 0.0, 0.015, 0.75),
        ("E. 共享池 max3 + 固定风险1.5%/笔", 3, 0.0, 0.015, 0.75),
        ("F. 共享池 max3 + 固定风险2.0%/笔", 3, 0.0, 0.020, 1.00),
    ]
    for label, ms, sn, rb, mn in pool_configs:
        s = simulate_shared_pool(
            atr_best_trades, max_slots=ms, slot_notional=sn, risk_budget=rb, max_notional_per_trade=mn
        )
        print(
            f"{label:<36} {s['n']:>5d} {s['skipped']:>4d} {s['wr']*100:>5.1f}% {s['net']*100:>+7.1f}% "
            f"{s['dd']*100:>7.1f}% {s['pf']:>5.2f} {s['sharpe']:>6.2f} {s['calmar']:>6.2f} "
            f"{s['net25']*100:>+6.1f}% {s['net26']*100:>+6.1f}%"
        )


if __name__ == "__main__":
    main()
