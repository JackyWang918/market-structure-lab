"""Binance 全市场极端资金费率事件驱动策略回测（2026-04-01 ~ 2026-12-21）。

数据来源：data/extreme_funding_2026.sqlite3（由 research/scan_extreme_funding.py 生成）
严格零未来函数：所有过滤特征仅使用结算前 1m K 线与历史费率。

用法：
    uv run python research/backtest_extreme_funding.py
"""

from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
from datetime import UTC, datetime
import math
from pathlib import Path
import sqlite3
import statistics

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DB_PATH = PROJECT_ROOT / "data" / "extreme_funding_2026.sqlite3"


def load_dataset() -> tuple[list[dict], dict[str, dict[int, dict]]]:
    with closing(sqlite3.connect(DB_PATH)) as db:
        db.row_factory = sqlite3.Row
        ev_rows = db.execute(
            """
            SELECT symbol, funding_time_ms, funding_rate, mark_price, interval_h, prev_funding_rate
            FROM extreme_events
            WHERE ABS(funding_rate) >= 0.005
            ORDER BY funding_time_ms, symbol
            """
        ).fetchall()
        k_rows = db.execute(
            "SELECT symbol, open_time_ms, open, high, low, close, volume_usdt FROM klines_1m"
        ).fetchall()

    klines: dict[str, dict[int, dict]] = defaultdict(dict)
    for r in k_rows:
        klines[r["symbol"]][int(r["open_time_ms"])] = {
            "o": float(r["open"]),
            "h": float(r["high"]),
            "l": float(r["low"]),
            "c": float(r["close"]),
            "v": float(r["volume_usdt"]),
        }

    events = []
    for r in ev_rows:
        sym = r["symbol"]
        t_ms = int(r["funding_time_ms"])
        t_min = ((t_ms + 30_000) // 60_000) * 60_000
        ks = klines.get(sym, {})
        b_m1 = ks.get(t_min - 60_000)
        b_0 = ks.get(t_min)
        if not (b_m1 and b_0):
            continue

        # Pre-settlement features (strictly before t_min!)
        vol_30m = sum(ks[t_min - m * 60_000]["v"] for m in range(1, 31) if (t_min - m * 60_000) in ks)
        b_m15 = ks.get(t_min - 15 * 60_000)
        b_m30 = ks.get(t_min - 30 * 60_000)
        pre_15m = (b_m1["c"] / b_m15["c"] - 1.0) if b_m15 else None
        pre_30m = (b_m1["c"] / b_m30["c"] - 1.0) if b_m30 else None

        events.append(
            {
                "sym": sym,
                "t_min": t_min,
                "dt": datetime.fromtimestamp(t_min / 1000, tz=UTC),
                "ym": datetime.fromtimestamp(t_min / 1000, tz=UTC).strftime("%Y-%m"),
                "fr": float(r["funding_rate"]),
                "interval_h": float(r["interval_h"]) if r["interval_h"] is not None else 4.0,
                "prev_fr": float(r["prev_funding_rate"]) if r["prev_funding_rate"] is not None else 0.0,
                "vol_30m": vol_30m,
                "pre_15m": pre_15m,
                "pre_30m": pre_30m,
            }
        )
    return events, klines


def sim_trade_short_pre1m(
    ev: dict,
    ks: dict[int, dict],
    hold_mins: int,
    cost_rt: float,
    sl_pct: float | None = None,
) -> float | None:
    """结前 1m 收盘市价开空（主动付负资费），结后 hold_mins 分钟收盘平空；可选盘中 1m high 硬止损。"""
    t = ev["t_min"]
    b_ent = ks.get(t - 60_000)
    b_ext = ks.get(t + (hold_mins - 1) * 60_000)
    if not (b_ent and b_ext):
        return None
    p_ent = b_ent["c"]
    fr_pnl = ev["fr"]  # negative fr => short pays |fr|

    if sl_pct is not None:
        sl_price = p_ent * (1.0 + sl_pct)
        for m in range(hold_mins):
            b = ks.get(t + m * 60_000)
            if b and b["h"] >= sl_price:
                return -sl_pct + fr_pnl - cost_rt

    p_ext = b_ext["c"]
    px_pnl = (p_ent - p_ext) / p_ent
    return px_pnl + fr_pnl - cost_rt


def sim_trade_long_pre1m(
    ev: dict,
    ks: dict[int, dict],
    hold_mins: int,
    cost_rt: float,
) -> float | None:
    """结前 1m 收盘开多（吃负资费），结后 hold_mins 分钟收盘平多。"""
    t = ev["t_min"]
    b_ent = ks.get(t - 60_000)
    b_ext = ks.get(t + (hold_mins - 1) * 60_000)
    if not (b_ent and b_ext):
        return None
    p_ent = b_ent["c"]
    p_ext = b_ext["c"]
    return (p_ext / p_ent - 1.0) + (-ev["fr"]) - cost_rt


def sim_trade_short_post0m(
    ev: dict,
    ks: dict[int, dict],
    hold_mins: int,
    cost_rt: float,
) -> float | None:
    """结后 0m 开盘空（不付资费，理论上限参考）→ 结后 hold_mins 收盘平。"""
    t = ev["t_min"]
    b_ent = ks.get(t)
    b_ext = ks.get(t + (hold_mins - 1) * 60_000)
    if not (b_ent and b_ext):
        return None
    return (b_ent["o"] - b_ext["c"]) / b_ent["o"] - cost_rt


def summarize_rets(rets: list[float]) -> dict:
    if not rets:
        return {"n": 0, "wr": 0.0, "mean": 0.0, "med": 0.0, "pf": 0.0, "sum": 0.0, "worst": 0.0, "best": 0.0}
    wins = [x for x in rets if x > 0]
    losses = [-x for x in rets if x < 0]
    pf = (sum(wins) / sum(losses)) if losses else 99.0
    return {
        "n": len(rets),
        "wr": len(wins) / len(rets),
        "mean": statistics.mean(rets),
        "med": statistics.median(rets),
        "pf": pf,
        "sum": sum(rets),
        "worst": min(rets),
        "best": max(rets),
    }


def print_row(label: str, s: dict) -> None:
    print(
        f"{label:<36} n={s['n']:>4d}  胜率={s['wr']*100:>5.1f}%  均={s['mean']*100:>+6.3f}%  "
        f"中位={s['med']*100:>+6.3f}%  PF={s['pf']:>5.2f}  累计={s['sum']*100:>+7.1f}%  最差={s['worst']*100:>+6.2f}%"
    )


def part1_overview(events: list[dict]) -> None:
    neg = [e for e in events if e["fr"] <= -0.005]
    pos = [e for e in events if e["fr"] >= 0.005]
    print("=" * 105)
    print("一、全市场极端资金费率生态画像（2026-04-01 ~ 2026-12-21，|fr| >= 0.50%）")
    print("=" * 105)
    print(
        f"有效样本总计: {len(events)} 次 | 极端负费率(<= -0.5%): {len(neg)} 次 ({len({e['sym'] for e in neg})} 币种) | "
        f"极端正费率(>= +0.5%): {len(pos)} 次 ({len({e['sym'] for e in pos})} 币种)"
    )
    print(f"  其中 <= -0.75%: {sum(1 for e in neg if e['fr'] <= -0.0075)} 次")
    print(f"  其中 <= -1.00%: {sum(1 for e in neg if e['fr'] <= -0.010)} 次")
    print(f"  其中 <= -1.50%: {sum(1 for e in neg if e['fr'] <= -0.015)} 次")

    ym_cnt = Counter(e["ym"] for e in neg)
    print("\n极端负费率(<= -0.50%) 按月分布：")
    print("  " + "  ".join(f"{ym}:{ym_cnt[ym]}" for ym in sorted(ym_cnt)))

    iv_cnt = Counter(round(e["interval_h"]) for e in neg)
    print("按结算周期分布（小时）：", dict(sorted(iv_cnt.items())))

    sym_cnt = Counter(e["sym"] for e in neg).most_common(12)
    print("出现次数最多的 Top 12 币种：", ", ".join(f"{s}({c})" for s, c in sym_cnt))


def part2_baseline(events: list[dict], klines: dict[str, dict[int, dict]]) -> None:
    neg = [e for e in events if e["fr"] <= -0.005]
    pos = [e for e in events if e["fr"] >= 0.005]

    print("\n" + "=" * 105)
    print("二、全市场基准对照：抢多吃资费 vs 付费空砸盘（成本口径：常规 0.20% vs 严苛 0.40%）")
    print("=" * 105)

    for thresh_label, thresh in [("<= -0.50%", -0.005), ("<= -0.75%", -0.0075), ("<= -1.00%", -0.010), ("<= -1.50%", -0.015)]:
        sub = [e for e in neg if e["fr"] <= thresh]
        if not sub:
            continue
        print(f"\n--- 极端负费率 {thresh_label} (n={len(sub)}, {len({e['sym'] for e in sub})} 币种) ---")
        for hm in (1, 5):
            r = [x for e in sub if (x := sim_trade_long_pre1m(e, klines[e["sym"]], hm, 0.0020)) is not None]
            print_row(f"[抢多吃资费] 结前1m->结后{hm}m (0.20%)", summarize_rets(r))
        for hm in (1, 3, 5, 10, 15):
            r = [x for e in sub if (x := sim_trade_short_pre1m(e, klines[e["sym"]], hm, 0.0020)) is not None]
            print_row(f"[付费空砸盘] 结前1m->结后{hm}m (0.20%)", summarize_rets(r))
        r_strict = [x for e in sub if (x := sim_trade_short_pre1m(e, klines[e["sym"]], 5, 0.0040)) is not None]
        print_row("[付费空砸盘] 结前1m->结后5m (严苛0.40%)", summarize_rets(r_strict))
        r_sl5 = [x for e in sub if (x := sim_trade_short_pre1m(e, klines[e["sym"]], 5, 0.0020, sl_pct=0.05)) is not None]
        print_row("[付费空+5%止损] 结前1m->结后5m (0.20%)", summarize_rets(r_sl5))
        r_post = [x for e in sub if (x := sim_trade_short_post0m(e, klines[e["sym"]], 5, 0.0020)) is not None]
        print_row("[理论上限] 结后0m开盘空->结后5m (0.20%)", summarize_rets(r_post))

    if pos:
        print(f"\n--- 对照：极端正费率 >= +0.50% (n={len(pos)}, {len({e['sym'] for e in pos})} 币种) ---")
        # Mirror: shorting to collect positive funding vs longing post-settlement squeeze
        r_short_fr = [x for e in pos if (x := sim_trade_short_pre1m(e, klines[e["sym"]], 5, 0.0020)) is not None]
        r_long_sqz = [x for e in pos if (x := sim_trade_long_pre1m(e, klines[e["sym"]], 5, 0.0020)) is not None]
        print_row("[抢空吃正资费] 结前1m->结后5m (0.20%)", summarize_rets(r_short_fr))
        print_row("[付费多逼空] 结前1m->结后5m (0.20%)", summarize_rets(r_long_sqz))


def part3_filters(events: list[dict], klines: dict[str, dict[int, dict]]) -> None:
    neg = [e for e in events if e["fr"] <= -0.005]
    print("\n" + "=" * 105)
    print("三、单维度条件拆解（目标：结前1m付费做空 -> 结后5m平，成本0.20%，严格零未来函数）")
    print("=" * 105)

    def eval_group(name: str, grp: list[dict]) -> None:
        r = [x for e in grp if (x := sim_trade_short_pre1m(e, klines[e["sym"]], 5, 0.0020, sl_pct=0.05)) is not None]
        print_row(name, summarize_rets(r))

    print("\n1) 按结算周期（interval_h）：")
    eval_group("  1h 结算周期", [e for e in neg if e["interval_h"] <= 1.5])
    eval_group("  2h 结算周期", [e for e in neg if 1.5 < e["interval_h"] <= 2.5])
    eval_group("  4h 结算周期", [e for e in neg if 2.5 < e["interval_h"] <= 5.0])
    eval_group("  8h 结算周期", [e for e in neg if e["interval_h"] > 5.0])

    print("\n2) 按结前 30m 成交额流动性（vol_30m）：")
    eval_group("  vol_30m < 1M U（极薄盘口）", [e for e in neg if e["vol_30m"] < 1_000_000])
    eval_group("  1M <= vol_30m < 5M U", [e for e in neg if 1_000_000 <= e["vol_30m"] < 5_000_000])
    eval_group("  vol_30m >= 5M U（高流动性）", [e for e in neg if e["vol_30m"] >= 5_000_000])
    eval_group("  vol_30m >= 10M U（超高流动性）", [e for e in neg if e["vol_30m"] >= 10_000_000])

    print("\n3) 按历史费率连续性（上期 prev_fr）：")
    eval_group("  首次爆发（上期 > -0.30%）", [e for e in neg if e["prev_fr"] > -0.003])
    eval_group("  连续极端（上期 <= -0.30%）", [e for e in neg if e["prev_fr"] <= -0.003])
    eval_group("  深度连续（上期 <= -0.50%）", [e for e in neg if e["prev_fr"] <= -0.005])

    print("\n4) 按结前 15m 价格走势（pre_15m）：")
    eval_group("  结前15m 上涨 (> +0.5%)", [e for e in neg if e["pre_15m"] is not None and e["pre_15m"] > 0.005])
    eval_group("  结前15m 横盘 (-0.5% ~ +0.5%)", [e for e in neg if e["pre_15m"] is not None and -0.005 <= e["pre_15m"] <= 0.005])
    eval_group("  结前15m 下跌 (< -0.5%)", [e for e in neg if e["pre_15m"] is not None and e["pre_15m"] < -0.005])


def part4_portfolio(events: list[dict], klines: dict[str, dict[int, dict]]) -> None:
    print("\n" + "=" * 105)
    print("四、组合级实盘模拟（等权单笔固定名义仓位 1x，同整点最多取最极端 3 币，样本内外拆分）")
    print("=" * 105)

    def run_port(name: str, pred, hold_mins: int, cost_rt: float, sl_pct: float | None) -> None:
        # Group by settlement timestamp so simultaneous events share slots cleanly
        by_t: dict[int, list[dict]] = defaultdict(list)
        for e in events:
            if pred(e):
                by_t[e["t_min"]].append(e)

        eq = 1.0
        peak = 1.0
        max_dd = 0.0
        rets_all: list[float] = []
        rets_h1: list[float] = []  # 2026-04 ~ 2026-08
        rets_h2: list[float] = []  # 2026-09 ~ 2026-12
        by_ym: dict[str, list[float]] = defaultdict(list)

        for t in sorted(by_t):
            # Pick up to 3 most negative funding events at this timestamp
            picked = sorted(by_t[t], key=lambda x: x["fr"])[:3]
            slot_w = 1.0 / len(picked) if len(picked) > 1 else 1.0
            bar_r = 0.0
            for e in picked:
                r = sim_trade_short_pre1m(e, klines[e["sym"]], hold_mins, cost_rt, sl_pct=sl_pct)
                if r is None:
                    continue
                rets_all.append(r)
                if e["ym"] <= "2026-08":
                    rets_h1.append(r)
                else:
                    rets_h2.append(r)
                by_ym[e["ym"]].append(r)
                bar_r += slot_w * r
            eq *= 1.0 + bar_r
            if eq > peak:
                peak = eq
            dd = eq / peak - 1.0
            if dd < max_dd:
                max_dd = dd

        s_all = summarize_rets(rets_all)
        s_h1 = summarize_rets(rets_h1)
        s_h2 = summarize_rets(rets_h2)
        print(f"\n【{name}】")
        print(
            f"  全程: n={s_all['n']} 胜率={s_all['wr']*100:.1f}% 均={s_all['mean']*100:+.3f}% PF={s_all['pf']:.2f} "
            f"复利净值={eq:.3f} ({(eq-1)*100:+.1f}%) 最大回撤={max_dd*100:.1f}%"
        )
        print(
            f"  前半(04-08): n={s_h1['n']} 胜率={s_h1['wr']*100:.1f}% 均={s_h1['mean']*100:+.3f}% PF={s_h1['pf']:.2f} | "
            f"后半(09-12): n={s_h2['n']} 胜率={s_h2['wr']*100:.1f}% 均={s_h2['mean']*100:+.3f}% PF={s_h2['pf']:.2f}"
        )
        ym_str = "  ".join(f"{ym}:{sum(by_ym[ym])*100:+.1f}%({len(by_ym[ym])})" for ym in sorted(by_ym))
        print(f"  月度累计(单利): {ym_str}")

    run_port(
        "方案1：全部 <= -0.50% | 结前1m空->5m | 5%止损 | 成本0.20%",
        lambda e: e["fr"] <= -0.005,
        5,
        0.0020,
        0.05,
    )
    run_port(
        "方案2：<= -0.50% 且 高流动性(vol30m>=2M) | 结前1m空->5m | 5%止损 | 成本0.20%",
        lambda e: e["fr"] <= -0.005 and e["vol_30m"] >= 2_000_000,
        5,
        0.0020,
        0.05,
    )
    run_port(
        "方案3：<= -0.75% 且 vol30m>=2M | 结前1m空->5m | 5%止损 | 成本0.20%",
        lambda e: e["fr"] <= -0.0075 and e["vol_30m"] >= 2_000_000,
        5,
        0.0020,
        0.05,
    )
    run_port(
        "方案4：<= -1.00% 且 vol30m>=2M | 结前1m空->5m | 5%止损 | 成本0.20%",
        lambda e: e["fr"] <= -0.010 and e["vol_30m"] >= 2_000_000,
        5,
        0.0020,
        0.05,
    )
    run_port(
        "方案5（严苛压力测试）：<= -0.75% 且 vol30m>=2M | 结前1m空->5m | 5%止损 | 严苛成本0.40%",
        lambda e: e["fr"] <= -0.0075 and e["vol_30m"] >= 2_000_000,
        5,
        0.0040,
        0.05,
    )
    run_port(
        "方案6：<= -1.25% 全部 | 结前1m空->5m | 5%止损 | 成本0.20%",
        lambda e: e["fr"] <= -0.0125,
        5,
        0.0020,
        0.05,
    )
    run_port(
        "方案7：<= -1.50% 全部 | 结前1m空->5m | 5%止损 | 成本0.20%",
        lambda e: e["fr"] <= -0.0150,
        5,
        0.0020,
        0.05,
    )
    run_port(
        "方案8：<= -1.50% 全部 | 结前1m空->5m | 5%止损 | 严苛成本0.40%",
        lambda e: e["fr"] <= -0.0150,
        5,
        0.0040,
        0.05,
    )
    run_port(
        "方案9：<= -1.50% 且 vol30m>=2M | 结前1m空->5m | 5%止损 | 成本0.20%",
        lambda e: e["fr"] <= -0.0150 and e["vol_30m"] >= 2_000_000,
        5,
        0.0020,
        0.05,
    )
    run_port(
        "方案10：<= -1.50% 且 vol30m>=2M | 结前1m空->5m | 5%止损 | 严苛成本0.40%",
        lambda e: e["fr"] <= -0.0150 and e["vol_30m"] >= 2_000_000,
        5,
        0.0040,
        0.05,
    )
    run_port(
        "方案11：<= -1.50% 且 vol30m>=5M | 结前1m空->5m | 5%止损 | 严苛成本0.40%",
        lambda e: e["fr"] <= -0.0150 and e["vol_30m"] >= 5_000_000,
        5,
        0.0040,
        0.05,
    )


def main() -> None:
    events, klines = load_dataset()
    part1_overview(events)
    part2_baseline(events, klines)
    part3_filters(events, klines)
    part4_portfolio(events, klines)


if __name__ == "__main__":
    main()
