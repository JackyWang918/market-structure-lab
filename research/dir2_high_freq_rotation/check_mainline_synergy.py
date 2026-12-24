"""方向 2 Phase 2 补充：灾备 -20% 单腿止损、全币种隔离及与主线 ETH COMBO_B2 + DVOL双排雷 组合协同测试。"""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from pathlib import Path
import sys

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "research" / "dir2_high_freq_rotation"))
sys.path.insert(0, str(PROJECT_ROOT / "research" / "dir4_volatility"))

from common import compute_equity_metrics, load_universe_1h, resample_panel
from deep_dive_dir2 import simulate_detailed
from eth_pulse_live.config import NORMAL_QUANTITY
from eth_pulse_live.strategy import ActivePosition, evaluate_hour
import validate_combo_b2_dvol_gate as vdg


def simulate_mainline_daily() -> pd.Series:
    h1_rows, m1_by_hour, candles, feat_by_ts = vdg.load_data()
    scale = 0.3 / float(NORMAL_QUANTITY)
    active: ActivePosition | None = None
    daily_pnl: dict[int, float] = defaultdict(float)

    for i in range(60, len(h1_rows)):
        open_ms = h1_rows[i][0]
        if open_ms < vdg.START_EVAL_MS:
            continue
        cur_m1 = m1_by_hour.get(open_ms, [])
        day = open_ms // 86_400_000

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
                qty_eth = float(active.quantity) * scale
                ep = active.entry_price
                xp = active.disaster_stop_price
                raw = (xp - ep) * qty_eth if active.side == "LONG" else (ep - xp) * qty_eth
                fee = (ep + xp) * qty_eth * vdg.FEE_RATE
                daily_pnl[day] += raw - fee
                active = None
                continue

        decision = evaluate_hour(candles[: i + 1], cur_m1, active_position=active)
        close_px = candles[i].close

        if decision.action in ("CLOSE", "FLIP_LONG", "FLIP_SHORT") and active is not None:
            qty_eth = float(active.quantity) * scale
            ep = active.entry_price
            raw = (close_px - ep) * qty_eth if active.side == "LONG" else (ep - close_px) * qty_eth
            fee = (ep + close_px) * qty_eth * vdg.FEE_RATE
            daily_pnl[day] += raw - fee
            active = None

        if decision.action in ("OPEN_LONG", "OPEN_SHORT", "FLIP_LONG", "FLIP_SHORT"):
            f = feat_by_ts.get(open_ms)
            allow = True
            if f is not None:
                if f["dvol"] is None or f["p60"] is None or f["rv7"] is None:
                    allow = f["rv7_p60"] is None or f["rv7_p60"] < 0.70
                else:
                    allow = (f["p60"] < 0.75) and (f["dvol"] >= f["rv7"])
            if allow:
                side = "LONG" if decision.action.endswith("LONG") else "SHORT"
                open_qty = (
                    decision.open_quantity
                    if decision.open_quantity is not None
                    else Decimal(str(decision.filtered_signal.quantity))
                )
                stop_px = close_px * (1.0 - vdg.DISASTER_STOP_PCT) if side == "LONG" else close_px * (1.0 + vdg.DISASTER_STOP_PCT)
                active = ActivePosition(
                    side=side,
                    quantity=open_qty,
                    entry_price=close_px,
                    opened_at=candles[i].open_time,
                    reason=decision.filtered_signal.reason,
                    invalidation=decision.filtered_signal.invalidation,
                    disaster_stop_price=stop_px,
                )

    d0 = vdg.START_EVAL_MS // 86_400_000
    d1 = h1_rows[-1][0] // 86_400_000
    idx = [pd.Timestamp(d * 86400, unit="s", tz="UTC") for d in range(d0, d1 + 1)]
    vals = [daily_pnl.get(d, 0.0) / vdg.INIT_CAP for d in range(d0, d1 + 1)]
    return pd.Series(vals, index=idx)


def main() -> None:
    p1 = load_universe_1h()
    p8 = resample_panel(p1, "8h")

    print("=== 1. 灾备 -20% 单腿止损 & 全隔离币池测试（严苛 0.14% 成本）===")
    candidates = [
        ("等权 + 剔ETH/BTC + 灾备-20% + 资费屏蔽(-0.10%)", False, {"ETHUSDT", "BTCUSDT"}, 0.20),
        ("等权 + 剔ETH/BTC/SOL/ZEC + 灾备-20% + 资费屏蔽", False, {"ETHUSDT", "BTCUSDT", "SOLUSDT", "ZECUSDT"}, 0.20),
        ("VolParity + 剔ETH/BTC + 灾备-20% + 资费屏蔽", True, {"ETHUSDT", "BTCUSDT"}, 0.20),
        ("VolParity + 剔ETH/BTC/SOL/ZEC + 灾备-20%", True, {"ETHUSDT", "BTCUSDT", "SOLUSDT", "ZECUSDT"}, 0.20),
    ]
    res_map = {}
    for lbl, vp, excl, sl in candidates:
        r = simulate_detailed(p1, p8, 8, 14, 0, 30, 5, 5, vp, 0.0007, excl, sl, -0.001)
        res_map[lbl] = r
        m = r.metrics
        print(
            f"  {lbl}\n"
            f"    2年={m['total_ret']*100:+.1f}% | MDD={m['mdd']*100:+.1f}% | SR={m['sharpe']:.2f} | Calmar={m['calmar']:.2f} | "
            f"2025={m['ret_2025']*100:+.1f}% / 2026={m['ret_2026']*100:+.1f}% | 止损={r.stop_hits}次 | 单8h最差={r.worst_bar_pnl*100:+.1f}%"
        )

    print("\n=== 2. 与现行主线（ETH COMBO_B2 + DVOL双排雷）组合协同 ===")
    s_main = simulate_mainline_daily()
    s_d2_eq = res_map["等权 + 剔ETH/BTC + 灾备-20% + 资费屏蔽(-0.10%)"].daily_pnl
    s_d2_iso = res_map["等权 + 剔ETH/BTC/SOL/ZEC + 灾备-20% + 资费屏蔽"].daily_pnl

    for tag, s_d2 in [("方向2 等权(剔ETH/BTC,-20%灾备)", s_d2_eq), ("方向2 等权(全隔离4币,-20%灾备)", s_d2_iso)]:
        ci = s_main.index.intersection(s_d2.index)
        sm = s_main.reindex(ci).fillna(0.0)
        sd = s_d2.reindex(ci).fillna(0.0)
        corr = float(sm.corr(sd))
        print(f"\n[{tag}] 对齐={len(ci)}天 | 与主线日收益相关系数 Pearson r = {corr:+.4f}")
        for wm, wd, name in [
            (1.0, 0.0, "仅主线 (COMBO_B2+DVOL 100%)"),
            (0.0, 1.0, f"仅{tag} (100%)"),
            (0.5, 0.5, "50% 主线 + 50% 方向2"),
            (1.0, 0.5, "100% 主线 + 50% 方向2 (叠加)"),
            (1.0, 1.0, "100% 主线 + 100% 方向2 (独立)"),
        ]:
            cm = compute_equity_metrics(wm * sm + wd * sd, 0, 1.0, eval_start=ci[0])
            print(
                f"  {name:32s} | 2年={cm['total_ret']*100:+6.1f}% | MDD={cm['mdd']*100:+6.1f}% | "
                f"SR={cm['sharpe']:.2f} | Calmar={cm['calmar']:.2f} | "
                f"2025={cm['ret_2025']*100:+5.1f}% / 2026={cm['ret_2026']*100:+5.1f}%"
            )


if __name__ == "__main__":
    main()
