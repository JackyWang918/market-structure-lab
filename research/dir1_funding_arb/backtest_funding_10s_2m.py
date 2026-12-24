"""极端资金费率秒级精确回测：结前 10s 开仓 → 结后 2m 平仓（|fr| >= 0.5% / 1.0% / 1.5%）。

数据来源：data/extreme_funding_2026.sqlite3
- extreme_events: 2026-04 ~ 2026-11 全市场（含已下架）|fr| >= 0.50% 事件
- klines_1s: 由 fetch_extreme_funding_1s.py 从 Binance 官方 aggTrades 聚合的 1 秒级 OHLCV
- klines_1m: 用于计算结算前 30m 成交额 vol_30m（严格零未来函数）

执行口径说明：
- 开仓时点 T - pre_sec：取 sec_ms == t_ent 的 open（即 T - pre_sec 之后第一笔成交价）；
  若该秒无成交，向后寻最近一秒（最晚到 T - 1s，确保必在结算前成交）；若仍无成交，回退取 T - pre_sec 前最近一笔 close。
- 平仓时点 T + post_sec：取 sec_ms == t_ext 的 open；若该秒无成交，向后寻最多 10 秒的 open，否则取之前最近一笔 close。
- 盘中秒级硬止损（可选，如 5%）：逐秒检查 (t_ent, t_ext) 内每一秒的 high（做空）或 low（做多）；
  若在结算前（sec_ms < t_min）即触发止损，则未经历资费结算，资费支出 = 0。

用法：
    uv run python research/dir1_funding_arb/backtest_funding_10s_2m.py
"""

from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
import sqlite3
import statistics

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DB_PATH = PROJECT_ROOT / "data" / "extreme_funding_2026.sqlite3"


def load_data() -> tuple[list[dict], dict[str, dict[int, tuple[float, float, float, float]]]]:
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

        k1m_rows = db.execute(
            "SELECT symbol, open_time_ms, volume_usdt FROM klines_1m"
        ).fetchall()

        k1s_rows = db.execute(
            "SELECT symbol, sec_ms, open, high, low, close FROM klines_1s"
        ).fetchall()

    vol1m: dict[str, dict[int, float]] = defaultdict(dict)
    for r in k1m_rows:
        vol1m[r["symbol"]][int(r["open_time_ms"])] = float(r["volume_usdt"])

    k1s: dict[str, dict[int, tuple[float, float, float, float]]] = defaultdict(dict)
    for r in k1s_rows:
        k1s[r["symbol"]][int(r["sec_ms"])] = (
            float(r["open"]),
            float(r["high"]),
            float(r["low"]),
            float(r["close"]),
        )

    events = []
    for r in ev_rows:
        sym = r["symbol"]
        t_ms = int(r["funding_time_ms"])
        t_min = ((t_ms + 30_000) // 60_000) * 60_000
        vmap = vol1m.get(sym, {})
        vol_30m = sum(vmap.get(t_min - m * 60_000, 0.0) for m in range(1, 31))
        dt = datetime.fromtimestamp(t_min / 1000, tz=UTC)
        events.append(
            {
                "sym": sym,
                "t_min": t_min,
                "dt": dt,
                "ym": dt.strftime("%Y-%m"),
                "fr": float(r["funding_rate"]),
                "interval_h": float(r["interval_h"]) if r["interval_h"] is not None else 4.0,
                "vol_30m": vol_30m,
            }
        )
    return events, k1s


def _get_entry_price(
    smap: dict[int, tuple[float, float, float, float]],
    t_ent: int,
    t_min: int,
) -> tuple[float | None, int | None]:
    # 1) t_ent ~ t_min - 1000: first trade at or after t_ent, strictly before settlement
    for sec in range(t_ent, t_min, 1000):
        b = smap.get(sec)
        if b is not None:
            return b[0], sec  # open price
    # 2) fallback: last trade before t_ent (up to 30s back)
    for sec in range(t_ent - 1000, t_ent - 31_000, -1000):
        b = smap.get(sec)
        if b is not None:
            return b[3], sec  # close price
    return None, None


def _get_exit_price(
    smap: dict[int, tuple[float, float, float, float]],
    t_ext: int,
) -> tuple[float | None, int | None]:
    # 1) first trade at or after t_ext (up to 15s)
    for sec in range(t_ext, t_ext + 16_000, 1000):
        b = smap.get(sec)
        if b is not None:
            return b[0], sec
    # 2) fallback: last trade before t_ext (up to 30s)
    for sec in range(t_ext - 1000, t_ext - 31_000, -1000):
        b = smap.get(sec)
        if b is not None:
            return b[3], sec
    return None, None


def sim_trade_1s(
    ev: dict,
    smap: dict[int, tuple[float, float, float, float]],
    *,
    side: str,  # "SHORT" or "LONG"
    pre_sec: int = 10,
    post_sec: int = 120,
    cost_rt: float = 0.0020,
    sl_pct: float | None = None,
) -> dict | None:
    """精确秒级模拟单笔交易。"""
    t_min = ev["t_min"]
    t_ent_target = t_min - pre_sec * 1000
    t_ext_target = t_min + post_sec * 1000

    p_ent, ent_sec = _get_entry_price(smap, t_ent_target, t_min)
    p_ext, ext_sec = _get_exit_price(smap, t_ext_target)
    if p_ent is None or p_ext is None or p_ent <= 0:
        return None
    assert ent_sec is not None and ext_sec is not None

    fr = ev["fr"]
    # SHORT pays negative fr (fr < 0 => fr_pnl = fr < 0) and receives positive fr (fr > 0 => fr_pnl = fr > 0)
    # LONG receives negative fr (-fr > 0) and pays positive fr (-fr < 0)
    fr_pnl_full = fr if side == "SHORT" else -fr

    stopped = False
    if sl_pct is not None:
        sl_price = p_ent * (1.0 + sl_pct) if side == "SHORT" else p_ent * (1.0 - sl_pct)
        for sec in range(ent_sec + 1000, ext_sec, 1000):
            b = smap.get(sec)
            if b is None:
                continue
            hit = (b[1] >= sl_price) if side == "SHORT" else (b[2] <= sl_price)
            if hit:
                stopped = True
                fr_pnl = 0.0 if sec < t_min else fr_pnl_full
                net_ret = -sl_pct + fr_pnl - cost_rt
                return {
                    "ret": net_ret,
                    "px_ret": -sl_pct,
                    "fr_ret": fr_pnl,
                    "stopped": True,
                    "ev": ev,
                }

    px_ret = ((p_ent - p_ext) / p_ent) if side == "SHORT" else ((p_ext - p_ent) / p_ent)
    net_ret = px_ret + fr_pnl_full - cost_rt
    return {
        "ret": net_ret,
        "px_ret": px_ret,
        "fr_ret": fr_pnl_full,
        "stopped": stopped,
        "ev": ev,
    }


def summarize(trades: list[dict], max_per_hour: int | None = None) -> dict:
    if not trades:
        return {
            "n": 0, "syms": 0, "wr": 0.0, "mean": 0.0, "med": 0.0,
            "px_mean": 0.0, "fr_mean": 0.0, "pf": 0.0, "sum": 0.0,
            "comp": 0.0, "mdd": 0.0, "worst": 0.0, "sl_cnt": 0,
        }

    # Optional portfolio simulation (1x equal notional, optional cap per settlement hour)
    rets = [t["ret"] for t in trades]
    wins = [x for x in rets if x > 0]
    losses = [-x for x in rets if x < 0]
    pf = (sum(wins) / sum(losses)) if losses else 99.0

    # 1x compounded equity curve (grouped by settlement timestamp, equal-split if concurrent > 1?
    # Keep consistent with prior backtest_extreme_funding.py: 1x notional per trade, concurrent summed at same t_min)
    by_t: dict[int, list[dict]] = defaultdict(list)
    for t in trades:
        by_t[t["ev"]["t_min"]].append(t)

    eq = 1.0
    peak = 1.0
    mdd = 0.0
    used_trades = []
    for t_min in sorted(by_t):
        grp = by_t[t_min]
        if max_per_hour is not None and len(grp) > max_per_hour:
            grp = sorted(grp, key=lambda x: abs(x["ev"]["fr"]), reverse=True)[:max_per_hour]
        used_trades.extend(grp)
        bar_pnl = sum(x["ret"] for x in grp)
        eq *= max(0.01, 1.0 + bar_pnl)
        if eq > peak:
            peak = eq
        dd = (eq - peak) / peak
        if dd < mdd:
            mdd = dd

    if max_per_hour is not None:
        rets = [t["ret"] for t in used_trades]
        wins = [x for x in rets if x > 0]
        losses = [-x for x in rets if x < 0]
        pf = (sum(wins) / sum(losses)) if losses else 99.0
        trades = used_trades

    return {
        "n": len(trades),
        "syms": len({t["ev"]["sym"] for t in trades}),
        "wr": len(wins) / len(rets),
        "mean": statistics.mean(rets),
        "med": statistics.median(rets),
        "px_mean": statistics.mean(t["px_ret"] for t in trades),
        "fr_mean": statistics.mean(t["fr_ret"] for t in trades),
        "pf": pf,
        "sum": sum(rets),
        "comp": eq - 1.0,
        "mdd": mdd,
        "worst": min(rets),
        "sl_cnt": sum(1 for t in trades if t["stopped"]),
    }


def fmt_row(label: str, s: dict) -> str:
    return (
        f"{label:<36} n={s['n']:>4d}({s['syms']:>3d}币)  "
        f"胜率={s['wr']*100:>5.1f}%  均净={s['mean']*100:>+6.3f}%  "
        f"(价差={s['px_mean']*100:>+6.2f}% 资费={s['fr_mean']*100:>+6.2f}%)  "
        f"PF={s['pf']:>5.2f}  累计={s['sum']*100:>+7.1f}%  1x复利={s['comp']*100:>+7.1f}%  MDD={s['mdd']*100:>+6.1f}%"
    )


def run_batch(
    events: list[dict],
    k1s: dict[str, dict[int, tuple[float, float, float, float]]],
    *,
    side: str,
    pre_sec: int = 10,
    post_sec: int = 120,
    cost_rt: float = 0.0020,
    sl_pct: float | None = None,
) -> list[dict]:
    out = []
    for e in events:
        smap = k1s.get(e["sym"])
        if not smap:
            continue
        res = sim_trade_1s(e, smap, side=side, pre_sec=pre_sec, post_sec=post_sec, cost_rt=cost_rt, sl_pct=sl_pct)
        if res is not None:
            out.append(res)
    return out


def main() -> None:
    events, k1s = load_data()
    neg = [e for e in events if e["fr"] <= -0.005]
    pos = [e for e in events if e["fr"] >= 0.005]

    cov_neg = len(run_batch(neg, k1s, side="SHORT", pre_sec=10, post_sec=120, cost_rt=0.002))
    cov_pos = len(run_batch(pos, k1s, side="LONG", pre_sec=10, post_sec=120, cost_rt=0.002))
    print("=" * 135)
    print(f"秒级数据覆盖率：极端负费率 {cov_neg}/{len(neg)} ({cov_neg/len(neg)*100:.1f}%) | 极端正费率 {cov_pos}/{len(pos)} ({cov_pos/len(pos)*100:.1f}%)")
    print("=" * 135)

    # 1. 核心：负费率反空（T-10s -> T+2m）按 0.5% / 1.0% / 1.5% 累计阈值 & 分层区间
    print("\n【一】极端负费率反空：结前 10s 开空 → 结后 2m (120s) 平空（主动付负资费）")
    print("-" * 135)
    for cost_label, cost in [("仅Taker 0.10%", 0.0010), ("常规成本 0.20%", 0.0020), ("严苛成本 0.40%", 0.0040)]:
        print(f"\n>>> 成本口径：{cost_label}（无止损 vs +5%秒级硬止损）")
        for label, thresh in [("<= -0.50%", -0.005), ("<= -1.00%", -0.010), ("<= -1.50%", -0.015)]:
            sub = [e for e in neg if e["fr"] <= thresh]
            tr_nosl = run_batch(sub, k1s, side="SHORT", pre_sec=10, post_sec=120, cost_rt=cost, sl_pct=None)
            tr_sl5 = run_batch(sub, k1s, side="SHORT", pre_sec=10, post_sec=120, cost_rt=cost, sl_pct=0.05)
            print(fmt_row(f"  {label} 全量 (无止损)", summarize(tr_nosl)))
            print(fmt_row(f"  {label} 全量 (+5%硬损)", summarize(tr_sl5)))

    print("\n>>> 分层区间拆解（常规成本 0.20%，+5%秒级硬止损，看各档独立边际贡献）")
    bands = [
        ("[-1.00%, -0.50%]", lambda e: -0.010 < e["fr"] <= -0.005),
        ("[-1.50%, -1.00%]", lambda e: -0.015 < e["fr"] <= -0.010),
        ("<= -1.50%", lambda e: e["fr"] <= -0.015),
    ]
    for label, fn in bands:
        sub = [e for e in neg if fn(e)]
        tr = run_batch(sub, k1s, side="SHORT", pre_sec=10, post_sec=120, cost_rt=0.0020, sl_pct=0.05)
        print(fmt_row(f"  {label}", summarize(tr)))

    # 2. 叠加高流动性过滤 (vol_30m >= 5M U) & 样本内外前后半段
    print("\n【二】叠加流动性过滤 (vol_30m >= 5M U) + 样本内外稳定性（T-10s -> T+2m，+5%硬损）")
    print("-" * 135)
    for label, thresh in [("<= -0.50%", -0.005), ("<= -1.00%", -0.010), ("<= -1.50%", -0.015)]:
        sub = [e for e in neg if e["fr"] <= thresh and e["vol_30m"] >= 5_000_000]
        for cost_label, cost in [("0.20%", 0.0020), ("0.40%", 0.0040)]:
            tr = run_batch(sub, k1s, side="SHORT", pre_sec=10, post_sec=120, cost_rt=cost, sl_pct=0.05)
            tr_h1 = [t for t in tr if t["ev"]["ym"] <= "2026-08"]
            tr_h2 = [t for t in tr if t["ev"]["ym"] >= "2026-09"]
            s_all = summarize(tr, max_per_hour=3)
            s_h1 = summarize(tr_h1, max_per_hour=3)
            s_h2 = summarize(tr_h2, max_per_hour=3)
            print(
                fmt_row(f"  {label} vol>=5M ({cost_label})", s_all)
                + f"  | H1 PF={s_h1['pf']:.2f} H2 PF={s_h2['pf']:.2f}"
            )

    # 3. 极端正费率（>= +0.5% / +1.0% / +1.5%）：对比“反多(付费逼空)” vs “正空(吃正资费)”
    print("\n【三】极端正费率对照：结前 10s → 结后 2m（成本 0.20%，+5%硬损）")
    print("-" * 135)
    for label, thresh in [(">= +0.50%", 0.005), (">= +1.00%", 0.010), (">= +1.50%", 0.015)]:
        sub = [e for e in pos if e["fr"] >= thresh]
        tr_long = run_batch(sub, k1s, side="LONG", pre_sec=10, post_sec=120, cost_rt=0.0020, sl_pct=0.05)
        tr_short = run_batch(sub, k1s, side="SHORT", pre_sec=10, post_sec=120, cost_rt=0.0020, sl_pct=0.05)
        print(fmt_row(f"  {label} [付费反多逼空]", summarize(tr_long)))
        print(fmt_row(f"  {label} [做空吃正资费]", summarize(tr_short)))

    # 4. 双向反向合并（|fr| >= 0.5% / 1.0% / 1.5%：负费率反空 + 正费率反多）
    print("\n【四】双向反向策略合并（负费率反空 + 正费率反多，T-10s -> T+2m，成本 0.20%，+5%硬损）")
    print("-" * 135)
    for label, thresh in [("|fr| >= 0.50%", 0.005), ("|fr| >= 1.00%", 0.010), ("|fr| >= 1.50%", 0.015)]:
        sub_n = [e for e in neg if e["fr"] <= -thresh]
        sub_p = [e for e in pos if e["fr"] >= thresh]
        tr = (
            run_batch(sub_n, k1s, side="SHORT", pre_sec=10, post_sec=120, cost_rt=0.0020, sl_pct=0.05)
            + run_batch(sub_p, k1s, side="LONG", pre_sec=10, post_sec=120, cost_rt=0.0020, sl_pct=0.05)
        )
        print(fmt_row(f"  {label} 双向反向", summarize(tr)))

    # 5. 开平仓时间敏感性矩阵（在 <= -1.50% 和 <= -1.00% 上对比 T-60s/30s/10s/5s x T+1m/2m/3m/5m）
    print("\n【五】开平仓时间敏感性矩阵（极端负费率反空，常规成本 0.20%，+5%硬损）")
    print("-" * 135)
    for thresh_label, thresh in [("<= -1.00%", -0.010), ("<= -1.50%", -0.015)]:
        sub = [e for e in neg if e["fr"] <= thresh]
        print(f"\n>>> {thresh_label} (n={len(sub)}) — 单元格：均净利% / PF / 胜率%")
        header = f"{'开仓\\平仓':<10}" + "".join(f"{f'T+{p}s({p//60}m)':>22}" for p in (60, 120, 180, 300))
        print(header)
        for pre in (60, 30, 15, 10, 5):
            row_str = f"T-{pre:<2d}s     "
            for post in (60, 120, 180, 300):
                tr = run_batch(sub, k1s, side="SHORT", pre_sec=pre, post_sec=post, cost_rt=0.0020, sl_pct=0.05)
                s = summarize(tr)
                cell = f"{s['mean']*100:+.2f}% / {s['pf']:.2f} / {s['wr']*100:.0f}%"
                row_str += f"{cell:>22}"
            print(row_str)


if __name__ == "__main__":
    main()
