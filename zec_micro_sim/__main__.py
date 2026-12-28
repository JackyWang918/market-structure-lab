"""命令行入口：`uv run python -m zec_micro_sim run | status | live | live-status`。"""

from __future__ import annotations

import argparse
import asyncio
import logging
from pathlib import Path

from .config import DB_PATH, LIVE_DB_PATH, load_live_config
from .live_runner import run_play1_live
from .runner import run_live_simulation
from .storage import load_summary


def _print_status(db_path: Path, recent: int) -> None:
    summary = load_summary(db_path, recent_limit=recent)
    if not summary["exists"] or not summary["strategies"]:
        print(f"暂无模拟数据（数据库路径：{db_path}）。请先运行: uv run python -m zec_micro_sim run")
        return

    print(f"\n=== ZECUSDT 实时微观结构双策略模拟状态 ({db_path.name}) ===")
    live = summary["runtime"].get("live_status", {}).get("value")
    if live:
        print(
            f"最新盘口: mid={live['mark_price']} ({live['best_bid']}/{live['best_ask']}) | "
            f"Flow60s={live['flow_ratio_60s']:+.2f} | Flow20s={live['flow_ratio_20s']:+.2f} | "
            f"ATR={live['atr_pct']:.3f}% | VolRatio={live['vol_ratio_30m']:.1f}x"
        )

    hdr = f"{'Strategy':<20} | {'Equity':>9} | {'PnL%':>7} | {'uPnL':>8} | {'Fees':>6} | {'MaxDD%':>6} | {'Inv':>4} | {'Trds':>5}"
    print("\n" + hdr)
    print("-" * len(hdr))
    for name, s in summary["strategies"].items():
        pnl_pct = (s["equity"] - 1000.0) / 1000.0 * 100.0
        print(
            f"{name:<20} | {s['equity']:9.2f} | {pnl_pct:+6.2f}% | {s['unrealized_pnl']:+8.2f} | "
            f"{s['total_fees']:6.2f} | {s['max_dd_pct']:5.2f}% | {s['inv_units']:+4d} | {s['trades_count']:5d}"
        )

    if summary["recent_trades"]:
        print(f"\n最近 {len(summary['recent_trades'])} 笔虚拟成交:")
        for t in summary["recent_trades"]:
            print(
                f"  {t['ts_iso'][:19]} | {t['strategy']:<18} | {t['side']:<4} {t['action']:<12} "
                f"@ {t['price']:.2f} | {t['notional']:6.1f}U | fee={t['fee']:.4f} | "
                f"rpnl={t['realized_pnl']:+7.4f} | inv={t['inv_units']:+d} | {t['reason']}"
            )


def _print_live_status(db_path: Path, recent: int) -> None:
    summary = load_summary(db_path, recent_limit=recent)
    if not summary["exists"]:
        print(f"暂无实盘运行数据（数据库路径：{db_path}）。")
        return
    live = summary["runtime"].get("live_status", {}).get("value")
    if live:
        d = live.get("diagnostics", {})
        print(
            f"\n=== ZECUSDT Play1 实盘状态 [{live.get('mode')}] "
            f"({live.get('margin_type')} {live.get('leverage')}x, {live.get('order_notional')}U/份) ==="
        )
        print(
            f"盘口: mid={live.get('mark_price'):.2f} | Flow60s={live.get('flow_ratio_60s', 0.0):+.2f} | "
            f"ATR={live.get('atr_pct', 0.0) * 100.0:.3f}%"
        )
        print(
            f"持仓: qty={live.get('pos_qty', 0.0):+.4f} (inv={live.get('inv_units', 0):+d}) | "
            f"avg={live.get('avg_entry', 0.0):.2f} | SL={live.get('stop_trigger')} | "
            f"逐仓保证金={live.get('isolated_margin', 0.0):.2f}U | 强平价={live.get('liq_price', 0.0):.2f}"
        )
        print(
            f"盈亏: 累计净盈亏={live.get('equity', 0.0):+.2f}U (已实现={live.get('realized_pnl_total', 0.0):+.2f}U, "
            f"手续费={live.get('total_fees', 0.0):.2f}U, 浮盈={live.get('unrealized_pnl', 0.0):+.2f}U) | "
            f"今日={live.get('day_pnl', 0.0):+.2f}U | 止损={live.get('stops_today', 0)} | 熔断={live.get('daily_halted')}"
        )
        print(
            f"诊断: 挂单={d.get('orders_placed', 0)} | 保留={d.get('orders_kept', 0)} | "
            f"撤单={d.get('orders_canceled', 0)} | GTX拒单={d.get('gtx_rejects', 0)} ({d.get('gtx_reject_rate_pct', 0.0):.1f}%) | "
            f"成交={d.get('total_fills', 0)} (M/T={d.get('maker_fills', 0)}/{d.get('taker_fills', 0)}, "
            f"部分={d.get('partial_fills', 0)}) | 成交率={d.get('fill_rate_pct', 0.0):.1f}% | "
            f"撤单/成交={d.get('cancel_to_fill_ratio', 0.0):.2f} | 均偏离={d.get('avg_slippage_bps', 0.0):+.2f}bps"
        )
    if summary["recent_trades"]:
        print(f"\n最近 {len(summary['recent_trades'])} 笔实盘成交:")
        for t in summary["recent_trades"]:
            print(
                f"  {t['ts_iso'][:19]} | {t['side']:<4} {t['action']:<12} "
                f"@ {t['price']:.2f} | qty={t['qty']:.4f} ({t['notional']:6.1f}U) | "
                f"fee={t['fee']:.4f} | rpnl={t['realized_pnl']:+7.4f} | inv={t['inv_units']:+d} | {t['reason']}"
            )


def main() -> None:
    parser = argparse.ArgumentParser(description="ZECUSDT 实时微观结构策略（模拟盘 / Play1 实盘）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="启动实时 WebSocket 模拟盘（并行运行玩法 1 和玩法 2）")
    p_run.add_argument("--seconds", type=float, default=None, help="运行时长（秒），不填则持续运行直到 Ctrl+C")
    p_run.add_argument("--log-interval", type=float, default=30.0, help="心跳日志打印间隔（秒）")
    p_run.add_argument("--db", type=Path, default=DB_PATH, help="SQLite 数据库路径")

    p_st = sub.add_parser("status", help="查看当前双策略模拟净值与近期成交")
    p_st.add_argument("--recent", type=int, default=10, help="展示最近 N 笔成交")
    p_st.add_argument("--db", type=Path, default=DB_PATH, help="SQLite 数据库路径")

    p_live = sub.add_parser("live", help="启动 Play1 (CVD 做市) 实盘 / DRY_RUN 执行引擎")
    p_live.add_argument("--mode", choices=["DRY_RUN", "LIVE"], default=None, help="覆盖 .env 的 ZEC_MICRO_MODE")
    p_live.add_argument("--seconds", type=float, default=None, help="运行时长（秒）")
    p_live.add_argument("--log-interval", type=float, default=60.0, help="心跳日志打印间隔（秒）")

    p_lst = sub.add_parser("live-status", help="查看 Play1 实盘状态、诊断指标与近期成交")
    p_lst.add_argument("--recent", type=int, default=15, help="展示最近 N 笔成交")
    p_lst.add_argument("--db", type=Path, default=LIVE_DB_PATH, help="实盘 SQLite 数据库路径")

    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )

    if args.cmd == "run":
        try:
            asyncio.run(
                run_live_simulation(
                    db_path=args.db,
                    duration_sec=args.seconds,
                    log_interval_sec=args.log_interval,
                )
            )
        except KeyboardInterrupt:
            print("\n已停止模拟盘。")
    elif args.cmd == "status":
        _print_status(args.db, args.recent)
    elif args.cmd == "live":
        cfg = load_live_config(mode_override=args.mode)
        try:
            asyncio.run(
                run_play1_live(
                    cfg=cfg,
                    duration_sec=args.seconds,
                    log_interval_sec=args.log_interval,
                )
            )
        except KeyboardInterrupt:
            print("\n已停止 Play1 实盘引擎。")
    elif args.cmd == "live-status":
        _print_live_status(args.db, args.recent)


if __name__ == "__main__":
    main()
