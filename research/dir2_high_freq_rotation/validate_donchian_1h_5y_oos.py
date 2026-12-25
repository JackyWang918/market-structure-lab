"""1h 顺势放量通道突破（Donchian_Trend）5 年纯历史样本外（2022-01 ~ 2024-11）+ 全 5 年（2022-01 ~ 2026-12）证伪审计。

专门检验 Phase 2 在近 2 年（2024-12 ~ 2026-12）暴露出的核心疑点：
  - 近 2 年几乎全部盈利来自空头腿（Short +83% vs Long -1.5%）；
  - 在包含 2022 大熊市、2023 震荡修复、2024 大牛市的 3 年纯样本外（2022-01 ~ 2024-11）中：
    1. 策略本体（无过滤 vs ETH DVOL双排雷 vs ETH 本地 RV7<P70）是跨牛熊成立，还是近 2 年山寨阴跌幻觉？
    2. 多头腿与空头腿在 2022 / 2023 / 2024 / 2025 / 2026 逐年表现如何？
    3. 36 组参数高原在纯样本外（2022-01 ~ 2024-11）的真实胜出比例是多少？

用法：
    uv run python research/dir2_high_freq_rotation/validate_donchian_1h_5y_oos.py
"""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import sys

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "research" / "dir2_high_freq_rotation"))

from common import UniversePanel, resample_panel
import validate_donchian_1h_phase2 as v2

OOS_DB = PROJECT_ROOT / "data" / "universe_oos_202111_202410.sqlite3"
CUR_DB = PROJECT_ROOT / "data" / "universe_top50_202412_2026.sqlite3"

OOS_START = pd.Timestamp("2022-01-01 00:00:00", tz="UTC")
IS_START = pd.Timestamp("2024-12-01 00:00:00", tz="UTC")


def load_5y_universe() -> UniversePanel:
    """合并 2021-11~2024-10 与 2024-11~2026-12 两个库，构建 5 年完整 1h 面板。"""
    dfs_k = []
    dfs_f = []
    for path in (OOS_DB, CUR_DB):
        uri = f"{path.resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=30)) as db:
            dfs_k.append(
                pd.read_sql_query(
                    "SELECT symbol, open_time_ms, open, high, low, close, quote_volume, taker_buy_quote_volume FROM klines_1h",
                    db,
                )
            )
            dfs_f.append(
                pd.read_sql_query(
                    "SELECT symbol, funding_time_ms, funding_rate FROM funding_rates",
                    db,
                )
            )

    df_k = pd.concat(dfs_k, ignore_index=True).drop_duplicates(subset=["symbol", "open_time_ms"])
    df_k["dt"] = pd.to_datetime(df_k["open_time_ms"], unit="ms", utc=True)

    open_df = df_k.pivot(index="dt", columns="symbol", values="open").sort_index()
    high_df = df_k.pivot(index="dt", columns="symbol", values="high").sort_index()
    low_df = df_k.pivot(index="dt", columns="symbol", values="low").sort_index()
    close_df = df_k.pivot(index="dt", columns="symbol", values="close").sort_index()
    qvol_df = df_k.pivot(index="dt", columns="symbol", values="quote_volume").sort_index()
    tb_df = df_k.pivot(index="dt", columns="symbol", values="taker_buy_quote_volume").sort_index()

    df_f = pd.concat(dfs_f, ignore_index=True).drop_duplicates(subset=["symbol", "funding_time_ms"])
    if not df_f.empty:
        df_f["hour_ms"] = ((df_f["funding_time_ms"] + 1_800_000) // 3_600_000) * 3_600_000
        df_f["dt"] = pd.to_datetime(df_f["hour_ms"], unit="ms", utc=True)
        fr_df = df_f.pivot_table(index="dt", columns="symbol", values="funding_rate", aggfunc="sum")
        fr_df = fr_df.reindex(index=close_df.index, columns=close_df.columns).fillna(0.0)
    else:
        fr_df = pd.DataFrame(0.0, index=close_df.index, columns=close_df.columns)

    return UniversePanel(
        open=open_df,
        high=high_df,
        low=low_df,
        close=close_df,
        quote_vol=qvol_df,
        taker_buy_qvol=tb_df,
        funding=fr_df,
        symbols=list(close_df.columns),
    )


def slice_stats(r: v2.SimResult, idx: pd.DatetimeIndex, start_ts: pd.Timestamp, end_ts: pd.Timestamp) -> dict[str, float]:
    s = r.hourly_mtm_ret.loc[(r.hourly_mtm_ret.index >= start_ts) & (r.hourly_mtm_ret.index < end_ts)]
    daily = s.resample("1D").sum()
    n_days = max(1, len(daily))
    tot = float(daily.sum())
    eq_h = 1.0 + s.cumsum()
    mdd_h = float((eq_h - eq_h.cummax()).min()) if len(eq_h) else 0.0
    std_d = float(daily.std(ddof=1)) if n_days > 1 else 0.0
    sr = (float(daily.mean()) / std_d * np.sqrt(365.0)) if std_d > 1e-12 else 0.0

    ts_arr = idx
    sub_trades = [t for t in r.trades if start_ts <= ts_arr[t.exit_i] < end_ts]
    w_rets = np.array([t.net_ret * t.weight for t in sub_trades], dtype=float)
    if len(w_rets):
        wr = float((w_rets > 0).mean())
        ps = float(w_rets[w_rets > 0].sum())
        ns = float(-w_rets[w_rets < 0].sum())
        pf = (ps / ns) if ns > 1e-12 else 99.0
    else:
        wr = pf = 0.0
    long_net = sum(t.net_ret * t.weight for t in sub_trades if t.side == 1)
    short_net = sum(t.net_ret * t.weight for t in sub_trades if t.side == -1)
    return {
        "n": len(sub_trades),
        "wr": wr,
        "pf": pf,
        "ret": tot,
        "mdd": mdd_h,
        "sr": sr,
        "long": long_net,
        "short": short_net,
    }


def main() -> None:
    print("合并加载 5 年全市场 1h 面板（2021-11 ~ 2026-12）...", flush=True)
    p1 = load_5y_universe()
    p4 = resample_panel(p1, "4h")

    # Monkey-patch EVAL_START inside v2 to 2022-01-01 so full 5y is simulated cleanly
    v2.EVAL_START = OOS_START
    cache = v2.precompute_panel_cache(p1, p4)
    idx = p1.close.index
    print(f"5 年面板加载完成：{len(p1.symbols)} 币，{len(idx)} 小时（{idx[0]} ~ {idx[-1]}）\n", flush=True)

    end_all = pd.Timestamp("2027-01-01", tz="UTC")
    years = [
        ("2022", pd.Timestamp("2022-01-01", tz="UTC"), pd.Timestamp("2023-01-01", tz="UTC")),
        ("2023", pd.Timestamp("2023-01-01", tz="UTC"), pd.Timestamp("2024-01-01", tz="UTC")),
        ("2024", pd.Timestamp("2024-01-01", tz="UTC"), pd.Timestamp("2025-01-01", tz="UTC")),
        ("2025", pd.Timestamp("2025-01-01", tz="UTC"), pd.Timestamp("2026-01-01", tz="UTC")),
        ("2026", pd.Timestamp("2026-01-01", tz="UTC"), pd.Timestamp("2027-01-01", tz="UTC")),
    ]

    cases = [
        ("0. 原版无过滤 (20h,v1.5,tr3.5, 0.14%+0.10%SL)", dict(vol_gate="none")),
        ("1. 全Top30 + ETH DVOL双排雷 (0.14%+0.10%SL)", dict(vol_gate="eth_dvol_dual")),
        ("2. 全Top30 + ETH 本地RV7<P70 (0.14%+0.10%SL)", dict(vol_gate="eth_rv7_p70")),
        ("3. 剔4币 + ETH DVOL双排雷 (0.14%+0.10%SL)", dict(vol_gate="eth_dvol_dual", exclude_symbols=("ETHUSDT", "BTCUSDT", "SOLUSDT", "ZECUSDT"))),
        ("4. 全Top30 + DVOL (len=30,v1.2,tr3.5)", dict(vol_gate="eth_dvol_dual", donchian_len=30, vol_mult=1.2, trail_atr=3.5)),
        ("5. 全Top30 + DVOL (len=48,v1.2,tr4.5)", dict(vol_gate="eth_dvol_dual", donchian_len=48, vol_mult=1.2, trail_atr=4.5)),
        ("6. 剔4币 + DVOL (len=48,v1.5,tr4.5)", dict(vol_gate="eth_dvol_dual", donchian_len=48, vol_mult=1.5, trail_atr=4.5, exclude_symbols=("ETHUSDT", "BTCUSDT", "SOLUSDT", "ZECUSDT"))),
        ("7. 全Top30 + DVOL 地狱滑点(0.20%+0.20%SL)", dict(vol_gate="eth_dvol_dual", fee_one_way=0.0010, sl_slippage=0.0020)),
    ]

    print("=" * 130)
    print("PART A: 5 年纯样本外（2022-01 ~ 2024-11）vs 近 2 年（2024-12 ~ 2026-12）vs 全 5 年总表")
    print("=" * 130)
    for lbl, kw in cases:
        kw_full = dict(fee_one_way=0.0007, sl_slippage=0.0010)
        kw_full.update(kw)
        r = v2.simulate_donchian_1h(cache, **kw_full)
        so = slice_stats(r, idx, OOS_START, IS_START)
        si = slice_stats(r, idx, IS_START, end_all)
        sa = slice_stats(r, idx, OOS_START, end_all)
        print(
            f"{lbl:44s}\n"
            f"   OOS(22-24.11): N={so['n']:4d} PF={so['pf']:.2f} 净利={so['ret']*100:+6.1f}% DD={so['mdd']*100:+6.1f}% SR={so['sr']:+.2f} | L={so['long']*100:+6.1f}% S={so['short']*100:+6.1f}%\n"
            f"   IS (24.12-26): N={si['n']:4d} PF={si['pf']:.2f} 净利={si['ret']*100:+6.1f}% DD={si['mdd']*100:+6.1f}% SR={si['sr']:+.2f} | L={si['long']*100:+6.1f}% S={si['short']*100:+6.1f}%\n"
            f"   全5年(22-26) : N={sa['n']:4d} PF={sa['pf']:.2f} 净利={sa['ret']*100:+6.1f}% DD={sa['mdd']*100:+6.1f}% SR={sa['sr']:+.2f} | L={sa['long']*100:+6.1f}% S={sa['short']*100:+6.1f}%"
        )
        yr_str = []
        for yn, ys, ye in years:
            sy = slice_stats(r, idx, ys, ye)
            yr_str.append(f"{yn}:{sy['ret']*100:+5.1f}%(L{sy['long']*100:+.0f}/S{sy['short']*100:+.0f},PF{sy['pf']:.2f})")
        print("   分年: " + " | ".join(yr_str))

    print("\n" + "=" * 130)
    print("PART B: 36 组参数高原在纯历史样本外（2022-01 ~ 2024-11）上的真实表现（0.14% + 0.10% SL）")
    print("=" * 130)
    for tag, vg in [("无门控 (none)", "none"), ("ETH DVOL双排雷", "eth_dvol_dual"), ("ETH 本地RV7<P70", "eth_rv7_p70")]:
        oos_rows = []
        for dlen in (12, 20, 30, 48):
            for vmul in (0.0, 1.2, 1.5):
                for tratr in (2.5, 3.5, 4.5):
                    r = v2.simulate_donchian_1h(
                        cache, donchian_len=dlen, vol_mult=vmul, trail_atr=tratr,
                        vol_gate=vg, fee_one_way=0.0007, sl_slippage=0.0010
                    )
                    so = slice_stats(r, idx, OOS_START, IS_START)
                    sa = slice_stats(r, idx, OOS_START, end_all)
                    oos_rows.append((dlen, vmul, tratr, so["ret"], so["pf"], so["mdd"], so["sr"], so["long"], so["short"], sa["ret"], sa["sr"]))
        n_oos_pos = sum(1 for x in oos_rows if x[3] > 0)
        n_all_pos = sum(1 for x in oos_rows if x[9] > 0)
        print(
            f"[{tag:16s}] OOS(22-24)正收益={n_oos_pos}/36 ({n_oos_pos/36*100:.0f}%) | 全5年正收益={n_all_pos}/36 ({n_all_pos/36*100:.0f}%) | "
            f"OOS中位净利={np.median([x[3] for x in oos_rows])*100:+6.1f}% | OOS中位PF={np.median([x[4] for x in oos_rows]):.2f} | "
            f"OOS中位DD={np.median([x[5] for x in oos_rows])*100:+6.1f}% | OOS中位SR={np.median([x[6] for x in oos_rows]):+.2f}"
        )


if __name__ == "__main__":
    main()
