"""对 H3b（4h 顺大势回调均值回归）做参数高原检验、多空拆解、严苛成本压测与三币组合分析。

用法：
    uv run python research/dir3_mean_reversion/validate_h3b.py
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime
import math
from pathlib import Path
import statistics
import sys

# Allow importing helper functions from sibling deep_dive_mr.py
sys.path.insert(0, str(Path(__file__).resolve().parent))
from deep_dive_mr import (
    CHOP_END_MS,
    CHOP_START_MS,
    START_MS,
    Y2026_MS,
    Trade,
    agg_bars,
    calc_ema,
    calc_ma_std,
    load_coin,
    sim_1m_exit,
    summarize,
)


def run_h3b(
    bars: list[tuple],
    m1_ts: list[int],
    m1: list[tuple],
    *,
    ema_span: int,
    z_thr: float,
    sl_pct: float,
    max_hold_h: int = 72,
    fee_open: float = 0.0005,
    fee_tp: float = 0.0002,
    fee_sl: float = 0.0005,
    side_filter: int = 0,
) -> list[Trade]:
    closes = [r[5] for r in bars]
    ma20, sd20 = calc_ma_std(closes, 20)
    ema = calc_ema(closes, ema_span)
    trades: list[Trade] = []
    next_free = 0
    warmup = max(ema_span, 25)
    for i in range(warmup, len(bars) - 1):
        entry_ms = bars[i + 1][0]
        if entry_ms < START_MS or entry_ms < next_free:
            continue
        if math.isnan(ma20[i]) or sd20[i] <= 1e-12:
            continue
        c = closes[i]
        z = (c - ma20[i]) / sd20[i]
        side = 0
        if c > ema[i] and z <= -z_thr and side_filter >= 0:
            side = 1
        elif c < ema[i] and z >= z_thr and side_filter <= 0:
            side = -1
        if side == 0:
            continue
        sl_p = c * (1.0 - sl_pct) if side == 1 else c * (1.0 + sl_pct)
        tp_p = ma20[i]
        tr = sim_1m_exit(m1_ts, m1, entry_ms, c, side, sl_p, tp_p, max_hold_h * 60, fee_open, fee_tp, fee_sl)
        trades.append(tr)
        next_free = tr.exit_ms + 60_000
    return trades


def main() -> None:
    cache = {}
    for sym in ["ETHUSDT", "BTCUSDT", "ZECUSDT"]:
        h1, m1_ts, m1 = load_coin(sym)
        cache[sym] = (h1, agg_bars(h1, 2), agg_bars(h1, 4), agg_bars(h1, 6), m1_ts, m1)

    print("=" * 105)
    print("一、参数高原检验：4h H3b 在 Z 阈值 × EMA 周期 × 硬止损 网格下的三币汇总表现")
    print("（三币等权相加：每币 1.0x 名义仓位，展示三币总笔数、加权胜率、三币各自 PF 及总净利）")
    print("=" * 105)
    hdr = f"{'EMA':>4} {'Z阈值':>5} {'SL(主/Z)':>9} {'总笔数':>5} {'总胜率':>6} {'总净利':>8} {'总PF':>5} {'ETH PF':>7} {'BTC PF':>7} {'ZEC PF':>7} {'25年':>7} {'26年':>7}"
    print(hdr)
    print("-" * len(hdr))

    for ema_span in (40, 60, 80, 120):
        for z_thr in (1.4, 1.6, 1.8, 2.0):
            for sl_main, sl_zec in ((0.025, 0.045), (0.030, 0.050), (0.040, 0.060)):
                if ema_span != 60 and (sl_main != 0.030 or z_thr not in (1.6, 1.8)):
                    continue
                all_tr: list[Trade] = []
                pfs = {}
                for sym in ["ETHUSDT", "BTCUSDT", "ZECUSDT"]:
                    _, _, h4, _, m1_ts, m1 = cache[sym]
                    sl = sl_zec if sym == "ZECUSDT" else sl_main
                    trs = run_h3b(h4, m1_ts, m1, ema_span=ema_span, z_thr=z_thr, sl_pct=sl)
                    all_tr.extend(trs)
                    pfs[sym] = summarize(trs)["pf"]
                all_tr.sort(key=lambda t: t.entry_ms)
                s = summarize(all_tr)
                print(
                    f"{ema_span:>4d} {z_thr:>5.1f} {sl_main*100:>3.1f}/{sl_zec*100:<3.1f}% "
                    f"{s['n']:>5d} {s['wr']*100:>5.1f}% {s['net']*100:>+7.1f}% {s['pf']:>5.2f} "
                    f"{pfs['ETHUSDT']:>7.2f} {pfs['BTCUSDT']:>7.2f} {pfs['ZECUSDT']:>7.2f} "
                    f"{s['net25']*100:>+6.1f}% {s['net26']*100:>+6.1f}%"
                )

    print("\n" + "=" * 105)
    print("二、邻近周期对比（2h vs 4h vs 6h，均用约 10 日 EMA，Z=1.6 & 1.8，SL=3%/5%）")
    print("=" * 105)
    for tf_name, idx_b, ema_s in [("2h", 1, 120), ("4h", 2, 60), ("6h", 3, 40)]:
        for z_thr in (1.6, 1.8):
            all_tr = []
            pfs = {}
            for sym in ["ETHUSDT", "BTCUSDT", "ZECUSDT"]:
                bars = cache[sym][idx_b]
                m1_ts, m1 = cache[sym][4], cache[sym][5]
                sl = 0.050 if sym == "ZECUSDT" else 0.030
                trs = run_h3b(bars, m1_ts, m1, ema_span=ema_s, z_thr=z_thr, sl_pct=sl)
                all_tr.extend(trs)
                pfs[sym] = summarize(trs)["pf"]
            all_tr.sort(key=lambda t: t.entry_ms)
            s = summarize(all_tr)
            print(
                f"周期={tf_name} EMA={ema_s:<3d} Z={z_thr:.1f} | 总笔数={s['n']:3d} 胜率={s['wr']*100:5.1f}% "
                f"总净利={s['net']*100:+6.1f}% 总PF={s['pf']:.2f} (ETH={pfs['ETHUSDT']:.2f} BTC={pfs['BTCUSDT']:.2f} ZEC={pfs['ZECUSDT']:.2f}) "
                f"25={s['net25']*100:+5.1f}% 26={s['net26']*100:+5.1f}%"
            )

    print("\n" + "=" * 105)
    print("三、基准配置（4h EMA60, Z>=1.6 & Z>=1.8, SL=3%/5%）多空拆解 + 严苛成本（单边 0.07% / 来回 0.14%）")
    print("=" * 105)
    for z_thr in (1.6, 1.8):
        print(f"\n--- Z >= {z_thr:.1f} ---")
        for sym in ["ETHUSDT", "BTCUSDT", "ZECUSDT"]:
            _, _, h4, _, m1_ts, m1 = cache[sym]
            sl = 0.050 if sym == "ZECUSDT" else 0.030
            tr_all = run_h3b(h4, m1_ts, m1, ema_span=60, z_thr=z_thr, sl_pct=sl)
            tr_long = [t for t in tr_all if t.side == 1]
            tr_short = [t for t in tr_all if t.side == -1]
            tr_strict = run_h3b(
                h4, m1_ts, m1, ema_span=60, z_thr=z_thr, sl_pct=sl,
                fee_open=0.0007, fee_tp=0.0007, fee_sl=0.0007
            )
            sa, slg, ssh, sst = summarize(tr_all), summarize(tr_long), summarize(tr_short), summarize(tr_strict)
            print(
                f"{sym:<8} 全部: {sa['n']:2d}笔 胜率{sa['wr']*100:5.1f}% 净利{sa['net']*100:+6.1f}% PF={sa['pf']:.2f} DD={sa['dd']*100:6.1f}% | "
                f"多:{slg['n']:2d}笔({slg['net']*100:+5.1f}%, PF={slg['pf']:.2f}) "
                f"空:{ssh['n']:2d}笔({ssh['net']*100:+5.1f}%, PF={ssh['pf']:.2f}) | "
                f"严苛0.14%: {sst['net']*100:+6.1f}% PF={sst['pf']:.2f}"
            )

    # Portfolio combined equity curve (equal weight 1/3 per coin, Z=1.6)
    print("\n" + "=" * 105)
    print("四、三币等权组合（ETH + BTC + ZEC 各 1/3 仓位，4h EMA60 + Z>=1.6, SL=3%/5%）")
    print("=" * 105)
    for z_thr in (1.6, 1.8):
        port_trades = []
        for sym in ["ETHUSDT", "BTCUSDT", "ZECUSDT"]:
            _, _, h4, _, m1_ts, m1 = cache[sym]
            sl = 0.050 if sym == "ZECUSDT" else 0.030
            for t in run_h3b(h4, m1_ts, m1, ema_span=60, z_thr=z_thr, sl_pct=sl):
                port_trades.append(Trade(t.entry_ms, t.exit_ms, t.side, t.pnl / 3.0, t.reason))
        port_trades.sort(key=lambda t: t.exit_ms)
        s = summarize(port_trades)
        # Daily PnL Sharpe
        daily_pnl: dict[int, float] = defaultdict(float)
        for t in port_trades:
            day = t.exit_ms // 86_400_000
            daily_pnl[day] += t.pnl
        days_span = 745
        all_days = [daily_pnl.get(d, 0.0) for d in range(START_MS // 86_400_000, START_MS // 86_400_000 + days_span)]
        mu = statistics.mean(all_days)
        sd = statistics.stdev(all_days) if len(all_days) > 1 else 0.0
        sharpe = (mu / sd * math.sqrt(365)) if sd > 1e-12 else 0.0
        calmar = (s["net"] / 2.04) / abs(s["dd"]) if abs(s["dd"]) > 1e-9 else 0.0
        print(
            f"Z>={z_thr:.1f} | 总笔数={s['n']:3d} 胜率={s['wr']*100:5.1f}% 两年净利={s['net']*100:+6.1f}% "
            f"最大回撤={s['dd']*100:6.1f}% PF={s['pf']:.2f} 夏普={sharpe:.2f} 卡玛={calmar:.2f} "
            f"2025={s['net25']*100:+5.1f}% 2026={s['net26']*100:+5.1f}% 106d震荡={s['chop']*100:+5.1f}%"
        )


if __name__ == "__main__":
    main()
