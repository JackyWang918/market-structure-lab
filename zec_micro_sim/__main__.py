"""命令行入口：`uv run python -m zec_micro_sim run | status`。"""

from __future__ import annotations

import argparse
import asyncio
import logging
from pathlib import Path

from .config import DB_PATH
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


def main() -> None:
    parser = argparse.ArgumentParser(description="ZECUSDT 实时微观结构双策略模拟盘")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="启动实时 WebSocket 模拟盘（并行运行玩法 1 和玩法 2）")
    p_run.add_argument("--seconds", type=float, default=None, help="运行时长（秒），不填则持续运行直到 Ctrl+C")
    p_run.add_argument("--log-interval", type=float, default=30.0, help="心跳日志打印间隔（秒）")
    p_run.add_argument("--db", type=Path, default=DB_PATH, help="SQLite 数据库路径")

    p_st = sub.add_parser("status", help="查看当前双策略模拟净值与近期成交")
    p_st.add_argument("--recent", type=int, default=10, help="展示最近 N 笔成交")
    p_st.add_argument("--db", type=Path, default=DB_PATH, help="SQLite 数据库路径")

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


if __name__ == "__main__":
    main()
