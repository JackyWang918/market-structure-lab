"""资金费率 / 期现套利（Funding Rate & Basis Arbitrage）两年全周期回测与风控压测脚本。

数据来源：data/funding_basis_202412_2026.sqlite3
区间：2024-12-01 ~ 2026-12-21（含 2024-11 预热期）

用法：
    uv run python research/analyze_funding_arb.py
"""

from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from datetime import UTC, datetime
import math
from pathlib import Path
import sqlite3
import statistics

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DB_PATH = PROJECT_ROOT / "data" / "funding_basis_202412_2026.sqlite3"

SYMBOLS = [
    "BTCUSDT",
    "ETHUSDT",
    "SOLUSDT",
    "BNBUSDT",
    "DOGEUSDT",
    "XRPUSDT",
    "SUIUSDT",
    "AVAXUSDT",
    "LINKUSDT",
    "ZECUSDT",
]

START_MS = int(datetime(2024, 12, 1, 0, 0, tzinfo=UTC).timestamp() * 1000)

REGIMES = [
    ("全周期", datetime(2024, 12, 1, 0, 0, tzinfo=UTC), datetime(2026, 12, 22, 0, 0, tzinfo=UTC)),
    ("1.急跌熊(24.12-25.04)", datetime(2024, 12, 1, 0, 0, tzinfo=UTC), datetime(2025, 4, 10, 0, 0, tzinfo=UTC)),
    ("2.暴涨牛(25.04-25.08)", datetime(2025, 4, 10, 0, 0, tzinfo=UTC), datetime(2025, 8, 25, 0, 0, tzinfo=UTC)),
    ("3A.阴跌前(25.08-25.12)", datetime(2025, 8, 25, 0, 0, tzinfo=UTC), datetime(2026, 1, 1, 0, 0, tzinfo=UTC)),
    ("3B.2026全年", datetime(2026, 1, 1, 0, 0, tzinfo=UTC), datetime(2026, 12, 22, 0, 0, tzinfo=UTC)),
]


def load_data() -> tuple[list[int], dict[str, dict[int, dict]]]:
    """将 funding_rates 与 8h perp/spot K 线对齐到统一 8h 时间轴。"""
    with closing(sqlite3.connect(DB_PATH)) as db:
        db.row_factory = sqlite3.Row
        fr_rows = db.execute(
            "SELECT symbol, funding_time_ms, funding_rate, mark_price FROM funding_rates ORDER BY funding_time_ms"
        ).fetchall()
        perp_rows = db.execute(
            "SELECT symbol, open_time_ms, open, high, low, close, volume_usdt FROM perp_klines_8h ORDER BY open_time_ms"
        ).fetchall()
        spot_rows = db.execute(
            "SELECT symbol, open_time_ms, open, high, low, close, volume_usdt FROM spot_klines_8h ORDER BY open_time_ms"
        ).fetchall()

    # Binance funding_time_ms sometimes has small ms jitter (e.g. +1..+50ms); round to nearest 8h (28_800_000 ms)
    STEP = 8 * 3_600_000

    def snap_8h(ms: int) -> int:
        return ((ms + STEP // 2) // STEP) * STEP

    # Sum funding rates falling into each 8h settlement slot (handles 4h intervals cleanly too!)
    fr_map: dict[str, dict[int, float]] = defaultdict(lambda: defaultdict(float))
    fr_count: dict[str, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    for r in fr_rows:
        sym = r["symbol"]
        t = snap_8h(r["funding_time_ms"])
        fr_map[sym][t] += float(r["funding_rate"])
        fr_count[sym][t] += 1

    perp_map: dict[str, dict[int, dict]] = defaultdict(dict)
    for r in perp_rows:
        perp_map[r["symbol"]][r["open_time_ms"]] = {
            "open": float(r["open"]),
            "high": float(r["high"]),
            "low": float(r["low"]),
            "close": float(r["close"]),
            "vol": float(r["volume_usdt"]),
        }

    spot_map: dict[str, dict[int, dict]] = defaultdict(dict)
    for r in spot_rows:
        spot_map[r["symbol"]][r["open_time_ms"]] = {
            "open": float(r["open"]),
            "high": float(r["high"]),
            "low": float(r["low"]),
            "close": float(r["close"]),
            "vol": float(r["volume_usdt"]),
        }

    # Build unified 8h grid from BTCUSDT perp_klines_8h
    times = sorted(perp_map["BTCUSDT"].keys())
    data: dict[str, dict[int, dict]] = defaultdict(dict)
    for sym in SYMBOLS:
        for t in times:
            p = perp_map[sym].get(t)
            s = spot_map[sym].get(t)
            if p is None or s is None:
                continue
            # Funding settled at t + STEP corresponds to holding during [t, t+STEP]
            fr = fr_map[sym].get(t + STEP, 0.0)
            basis_open = (p["open"] - s["open"]) / s["open"]
            basis_close = (p["close"] - s["close"]) / s["close"]
            data[sym][t] = {
                "fr": fr,
                "fr_cnt": fr_count[sym].get(t + STEP, 0),
                "p_open": p["open"],
                "p_high": p["high"],
                "p_low": p["low"],
                "p_close": p["close"],
                "s_open": s["open"],
                "s_high": s["high"],
                "s_low": s["low"],
                "s_close": s["close"],
                "basis_open": basis_open,
                "basis_close": basis_close,
            }
    return times, data


def part1_raw_profile(times: list[int], data: dict[str, dict[int, dict]]) -> None:
    print("=" * 100)
    print("一、裸资金费率与基差画像（2024-12-01 ~ 2026-12-21，100% 名义本金，未扣手续费与资金占用）")
    print("=" * 100)

    eval_times = [t for t in times if t >= START_MS]
    total_days = len(eval_times) / 3.0
    print(f"样本总长度：{len(eval_times)} 个 8h 周期 ≈ {total_days:.1f} 天（{total_days/365:.2f} 年）\n")

    header = (
        f"{'币种':<8} {'全周期累计':>8} {'全周期年化':>9} "
        f"{'急跌熊年化':>9} {'暴涨牛年化':>9} {'阴跌前年化':>9} {'2026年化':>9} "
        f"{'正费率%':>7} {'负费率%':>7} {'均基差bps':>9} {'P95基差bps':>10}"
    )
    print(header)
    print("-" * len(header))

    for sym in SYMBOLS:
        regime_aprs = []
        full_cum = 0.0
        pos_cnt = 0
        neg_cnt = 0
        full_n = 0
        bases = []
        for idx, (_, t0, t1) in enumerate(REGIMES):
            ms0 = int(t0.timestamp() * 1000)
            ms1 = int(t1.timestamp() * 1000)
            frs = [data[sym][t]["fr"] for t in times if ms0 <= t < ms1 and t in data[sym]]
            if not frs:
                regime_aprs.append(0.0)
                continue
            cum = sum(frs)
            days = len(frs) / 3.0
            apr = (cum / days) * 365.0
            regime_aprs.append(apr)
            if idx == 0:
                full_cum = cum
                full_n = len(frs)
                pos_cnt = sum(1 for x in frs if x > 0)
                neg_cnt = sum(1 for x in frs if x < 0)
                bases = [data[sym][t]["basis_close"] * 10000 for t in times if ms0 <= t < ms1 and t in data[sym]]

        mean_b = statistics.mean(bases)
        p95_b = sorted(bases)[int(0.95 * len(bases))]
        print(
            f"{sym:<8} {full_cum*100:>7.2f}% {regime_aprs[0]*100:>8.2f}% "
            f"{regime_aprs[1]*100:>8.2f}% {regime_aprs[2]*100:>8.2f}% {regime_aprs[3]*100:>8.2f}% {regime_aprs[4]*100:>8.2f}% "
            f"{pos_cnt/full_n*100:>6.1f}% {neg_cnt/full_n*100:>6.1f}% {mean_b:>8.2f} {p95_b:>9.2f}"
        )


def compute_metrics(equity_curve: list[float], days: float) -> dict:
    total_ret = equity_curve[-1] / equity_curve[0] - 1.0
    apr = (1.0 + total_ret) ** (365.0 / days) - 1.0
    peak = equity_curve[0]
    max_dd = 0.0
    for eq in equity_curve:
        if eq > peak:
            peak = eq
        dd = eq / peak - 1.0
        if dd < max_dd:
            max_dd = dd
    # Daily returns (every 3 bars)
    daily_eq = equity_curve[::3]
    daily_rets = [daily_eq[i] / daily_eq[i - 1] - 1.0 for i in range(1, len(daily_eq))]
    std = statistics.stdev(daily_rets) if len(daily_rets) > 1 else 0.0
    mean = statistics.mean(daily_rets) if daily_rets else 0.0
    sharpe = (mean / std * math.sqrt(365)) if std > 1e-12 else 0.0
    calmar = (apr / abs(max_dd)) if abs(max_dd) > 1e-9 else 0.0
    return {
        "total_ret": total_ret,
        "apr": apr,
        "max_dd": max_dd,
        "sharpe": sharpe,
        "calmar": calmar,
    }


def simulate_single_coin(
    times: list[int],
    sym_data: dict[int, dict],
    *,
    util: float,
    round_trip_fee: float,
    idle_apr: float,
    lookback_bars: int | None = None,
    enter_apr: float = -999.0,
    exit_apr: float = -999.0,
) -> dict:
    """单币种期现套利（支持静态持有或阈值开关），精确计入资金费率 + 基差变动 + 双边手续费 + 空仓活期。"""
    eval_start_idx = next(i for i, t in enumerate(times) if t >= START_MS)
    eq = 1.0
    curve = [eq]
    in_pos = False
    trades = 0
    bars_in_pos = 0
    total_fee_drag = 0.0
    total_fr_pnl = 0.0
    total_basis_pnl = 0.0
    total_idle_pnl = 0.0
    idle_bar_rate = idle_apr / (365.0 * 3.0)

    for i in range(eval_start_idx, len(times)):
        t = times[i]
        row = sym_data[t]
        # Decide target position at bar open using trailing funding rates strictly before t
        if lookback_bars is None:
            target = True
        else:
            prev_frs = [sym_data[times[j]]["fr"] for j in range(max(0, i - lookback_bars), i)]
            trail_apr = (sum(prev_frs) / len(prev_frs)) * 3.0 * 365.0 if prev_frs else 0.0
            if not in_pos and trail_apr >= enter_apr:
                target = True
            elif in_pos and trail_apr <= exit_apr:
                target = False
            else:
                target = in_pos

        notional = eq * util
        # Execution at bar open
        if target and not in_pos:
            fee = notional * (round_trip_fee / 2.0)
            eq -= fee
            total_fee_drag += fee
            in_pos = True
            trades += 1
        elif not target and in_pos:
            fee = notional * (round_trip_fee / 2.0)
            eq -= fee
            total_fee_drag += fee
            in_pos = False

        # Holding PnL during bar [t, t+8h]
        if in_pos:
            bars_in_pos += 1
            # Funding received at bar close
            fr_pnl = notional * row["fr"]
            # Basis MTM change during bar: long spot + short perp -> gain when (perp - spot) narrows
            basis_chg = row["basis_open"] - row["basis_close"]
            basis_pnl = notional * basis_chg
            # Remaining idle margin/cash does not earn extra idle yield (used as perp margin)
            eq += fr_pnl + basis_pnl
            total_fr_pnl += fr_pnl
            total_basis_pnl += basis_pnl
        else:
            idle_pnl = eq * idle_bar_rate
            eq += idle_pnl
            total_idle_pnl += idle_pnl

        curve.append(eq)

    # Close at end if still open
    if in_pos:
        fee = eq * util * (round_trip_fee / 2.0)
        eq -= fee
        total_fee_drag += fee
        curve[-1] = eq

    days = (len(times) - eval_start_idx) / 3.0
    m = compute_metrics(curve, days)
    m.update(
        {
            "trades": trades,
            "exposure": bars_in_pos / (len(times) - eval_start_idx),
            "fee_drag": total_fee_drag,
            "fr_pnl": total_fr_pnl,
            "basis_pnl": total_basis_pnl,
            "idle_pnl": total_idle_pnl,
        }
    )
    return m


def simulate_rotation(
    times: list[int],
    data: dict[str, dict[int, dict]],
    *,
    symbols: list[str],
    top_k: int,
    rebal_days: int,
    lookback_days: int,
    min_apr: float,
    util: float,
    round_trip_fee: float,
    idle_apr: float,
) -> dict:
    """跨币种 Top-K 资金费率轮动策略。"""
    eval_start_idx = next(i for i, t in enumerate(times) if t >= START_MS)
    rebal_bars = rebal_days * 3
    lb_bars = lookback_days * 3
    idle_bar_rate = idle_apr / (365.0 * 3.0)

    eq = 1.0
    curve = [eq]
    held: set[str] = set()
    trades = 0
    total_fee_drag = 0.0
    slot_used_bars = 0

    for step, i in enumerate(range(eval_start_idx, len(times))):
        t = times[i]
        if step % rebal_bars == 0:
            scores = []
            for sym in symbols:
                prev_frs = [data[sym][times[j]]["fr"] for j in range(max(0, i - lb_bars), i)]
                trail_apr = (sum(prev_frs) / len(prev_frs)) * 3.0 * 365.0 if prev_frs else 0.0
                if trail_apr >= min_apr:
                    scores.append((trail_apr, sym))
            scores.sort(reverse=True)
            target = {sym for _, sym in scores[:top_k]}

            # Pay half round-trip fee on exited and entered legs
            exits = held - target
            entries = target - held
            slot_notional = (eq * util) / top_k
            fee = (len(exits) + len(entries)) * slot_notional * (round_trip_fee / 2.0)
            eq -= fee
            total_fee_drag += fee
            trades += len(entries)
            held = target

        slot_notional = (eq * util) / top_k
        bar_pnl = 0.0
        for sym in held:
            row = data[sym][t]
            bar_pnl += slot_notional * row["fr"]
            bar_pnl += slot_notional * (row["basis_open"] - row["basis_close"])
        idle_slots = top_k - len(held)
        if idle_slots > 0:
            bar_pnl += (eq * (idle_slots / top_k)) * idle_bar_rate
        slot_used_bars += len(held)
        eq += bar_pnl
        curve.append(eq)

    if held:
        slot_notional = (eq * util) / top_k
        fee = len(held) * slot_notional * (round_trip_fee / 2.0)
        eq -= fee
        total_fee_drag += fee
        curve[-1] = eq

    n_bars = len(times) - eval_start_idx
    m = compute_metrics(curve, n_bars / 3.0)
    m.update(
        {
            "trades": trades,
            "exposure": slot_used_bars / (n_bars * top_k),
            "fee_drag": total_fee_drag,
        }
    )
    return m


def part2_strategies(times: list[int], data: dict[str, dict[int, dict]]) -> None:
    print("\n" + "=" * 100)
    print("二、策略 A（静态持有）vs 策略 B（阈值开关）对照（标准 3x 资金利用率=75%，Maker 来回成本=0.20%）")
    print("=" * 100)

    util = 0.75
    fee_maker = 0.0020
    fee_taker = 0.0034

    print("\n【策略 A：静态死拿单币 & 组合（仅开平 1 次，不同账户资金利用率对比）】")
    hdr = f"{'标的':<12} {'账户模式':<16} {'总收益':>8} {'年化APR':>8} {'最大回撤':>8} {'夏普':>6} {'卡玛':>6}"
    print(hdr)
    print("-" * len(hdr))
    for sym in ["BTCUSDT", "ETHUSDT", "SOLUSDT", "DOGEUSDT", "XRPUSDT", "SUIUSDT"]:
        for label, u in [("标准3x(75%)", 0.75), ("统一账户(95%)", 0.95)]:
            m = simulate_single_coin(times, data[sym], util=u, round_trip_fee=fee_maker, idle_apr=0.0)
            print(
                f"{sym:<12} {label:<16} {m['total_ret']*100:>7.2f}% {m['apr']*100:>7.2f}% "
                f"{m['max_dd']*100:>7.2f}% {m['sharpe']:>6.2f} {m['calmar']:>6.2f}"
            )

    print("\n【策略 B：单币阈值开关（空仓退回 USDT 活期 4% vs 0%，75% 利用率，Maker 0.20% 成本）】")
    hdr2 = f"{'标的':<8} {'规则(窗口/进/出)':<20} {'活期':>4} {'年化APR':>8} {'最大回撤':>8} {'夏普':>6} {'开仓次':>6} {'持仓%':>6} {'费用拖累':>8}"
    print(hdr2)
    print("-" * len(hdr2))
    configs = [
        ("静态死拿", None, -999.0, -999.0),
        ("7d / >6% / <0%", 21, 0.06, 0.00),
        ("7d / >8% / <2%", 21, 0.08, 0.02),
        ("14d / >5% / <0%", 42, 0.05, 0.00),
        ("14d / >8% / <2%", 42, 0.08, 0.02),
    ]
    for sym in ["BTCUSDT", "ETHUSDT", "SOLUSDT", "DOGEUSDT"]:
        for name, lb, ent, ext in configs:
            for idle in (0.0, 0.04):
                if lb is None and idle > 0:
                    continue
                m = simulate_single_coin(
                    times,
                    data[sym],
                    util=util,
                    round_trip_fee=fee_maker,
                    idle_apr=idle,
                    lookback_bars=lb,
                    enter_apr=ent,
                    exit_apr=ext,
                )
                print(
                    f"{sym:<8} {name:<20} {idle*100:>3.0f}% {m['apr']*100:>7.2f}% {m['max_dd']*100:>7.2f}% "
                    f"{m['sharpe']:>6.2f} {m['trades']:>6d} {m['exposure']*100:>5.1f}% {m['fee_drag']*100:>7.2f}%"
                )

    print("\n" + "=" * 100)
    print("三、策略 C：10 币种 Top-K 高费率轮动（75% 利用率，对比 Maker 0.20% vs Taker 0.34% 成本）")
    print("=" * 100)
    hdr3 = (
        f"{'TopK':>4} {'调仓':>5} {'回看':>5} {'门槛':>5} {'成本':>6} {'活期':>4} "
        f"{'总收益':>8} {'年化APR':>8} {'最大回撤':>8} {'夏普':>6} {'换手次':>6} {'仓位%':>6} {'费用拖累':>8}"
    )
    print(hdr3)
    print("-" * len(hdr3))
    for top_k in (2, 3):
        for rebal in (7, 14, 30):
            for min_apr in (0.05, 0.08):
                for fee_label, fee in [("0.20%", fee_maker), ("0.34%", fee_taker)]:
                    for idle in (0.0, 0.04):
                        if fee_label == "0.34%" and idle == 0.0:
                            continue
                        m = simulate_rotation(
                            times,
                            data,
                            symbols=SYMBOLS,
                            top_k=top_k,
                            rebal_days=rebal,
                            lookback_days=7,
                            min_apr=min_apr,
                            util=util,
                            round_trip_fee=fee,
                            idle_apr=idle,
                        )
                        print(
                            f"{top_k:>4d} {rebal:>4d}d {7:>4d}d {min_apr*100:>4.0f}% {fee_label:>6} {idle*100:>3.0f}% "
                            f"{m['total_ret']*100:>7.2f}% {m['apr']*100:>7.2f}% {m['max_dd']*100:>7.2f}% "
                            f"{m['sharpe']:>6.2f} {m['trades']:>6d} {m['exposure']*100:>5.1f}% {m['fee_drag']*100:>7.2f}%"
                        )


def part3_stress_test(times: list[int], data: dict[str, dict[int, dict]]) -> None:
    print("\n" + "=" * 100)
    print("四、极端插针与永续空单强平风险压测（2024-12-01 ~ 2026-12-21）")
    print("=" * 100)
    eval_times = [t for t in times if t >= START_MS]

    hdr = (
        f"{'币种':<8} {'最大8h涨幅':>9} {'最大24h涨幅':>10} {'最大7d涨幅':>9} "
        f"{'最大连涨波段':>11} {'最坏单次负费率':>13} {'最大正基差':>9} {'最大负基差':>9}"
    )
    print(hdr)
    print("-" * len(hdr))

    for sym in SYMBOLS:
        rows = [data[sym][t] for t in eval_times]
        max_8h = max((r["p_high"] / r["p_open"] - 1.0) for r in rows)
        max_24h = max(
            (max(rows[j]["p_high"] for j in range(i, min(i + 3, len(rows)))) / rows[i]["p_open"] - 1.0)
            for i in range(len(rows))
        )
        max_7d = max(
            (max(rows[j]["p_high"] for j in range(i, min(i + 21, len(rows)))) / rows[i]["p_open"] - 1.0)
            for i in range(len(rows))
        )
        # Max trough-to-peak run-up over any window (shows cumulative short margin needed if never rebalanced)
        min_p = rows[0]["p_low"]
        max_runup = 0.0
        for r in rows:
            if r["p_low"] < min_p:
                min_p = r["p_low"]
            runup = r["p_high"] / min_p - 1.0
            if runup > max_runup:
                max_runup = runup

        worst_fr = min(r["fr"] for r in rows)
        max_pos_basis = max(r["basis_close"] for r in rows)
        min_neg_basis = min(r["basis_close"] for r in rows)
        print(
            f"{sym:<8} {max_8h*100:>8.1f}% {max_24h*100:>9.1f}% {max_7d*100:>8.1f}% "
            f"{max_runup*100:>10.1f}% {worst_fr*100:>12.4f}% {max_pos_basis*100:>8.2f}% {min_neg_basis*100:>8.2f}%"
        )

    print("\n注：永续空单孤立保证金强平阈值参考：")
    print("  - 5x 杠杆：上涨约 +19% 即爆仓（连 BTC/ETH 24h~7d 波动都扛不住）")
    print("  - 3x 杠杆：上涨约 +32% 爆仓（主流币 24h 基本安全，但 7d 单边牛市或山寨币 24h 仍有爆仓风险，需自动补仓）")
    print("  - 2x 杠杆：上涨约 +48% 爆仓（主流币 7d 极难触发，山寨币仍需关注极端暴拉）")
    print("  - 1x 币本位 / 统一账户（现货做保证金）：Delta=0 理论上永不因价格上涨爆仓（仅需防极端正基差/ADL）")


def main() -> None:
    times, data = load_data()
    part1_raw_profile(times, data)
    part2_strategies(times, data)
    part3_stress_test(times, data)


if __name__ == "__main__":
    main()
