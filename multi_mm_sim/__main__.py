"""命令行入口：`uv run python -m multi_mm_sim run | status`。"""

from __future__ import annotations

import argparse
import asyncio
import logging
from pathlib import Path

from .config import DB_PATH, DEFAULT_SYMBOLS, INITIAL_CAPITAL_PER_COIN
from .runner import run_multi_simulation
from .storage import load_summary


def _print_status(db_path: Path, recent: int) -> None:
    summary = load_summary(db_path, recent_limit=recent)
    if not summary["exists"] or not summary["symbols"]:
        print(f"暂无模拟数据（数据库路径：{db_path}）。请先运行: uv run python -m multi_mm_sim run")
        return

    print(f"\n=== 多币种轻量级 CVD 做市模拟盘状态 ({db_path.name}) ===")
    live = summary["runtime"].get("live_status", {}).get("value")
    if live:
        print(
            f"组合净值: {live.get('total_equity', 0.0):.2f} U / {live.get('total_initial_capital', 0.0):.0f} U "
            f"({live.get('total_pnl', 0.0):+.2f} U) | "
            f"msgs(book={live.get('book_msgs', 0)}, kline={live.get('kline_msgs', 0)}, eval={live.get('eval_ticks', 0)})"
        )

    hdr = (
        f"{'Symbol':<10} | {'Mark':>9} | {'Equity':>9} | {'PnL%':>7} | {'uPnL':>7} | "
        f"{'Fees':>6} | {'MaxDD%':>6} | {'Inv':>4} | {'Trds':>5} | {'Stops':>5}"
    )
    print("\n" + hdr)
    print("-" * len(hdr))
    tot_eq = 0.0
    tot_upnl = 0.0
    tot_fees = 0.0
    tot_trds = 0
    tot_stops = 0
    for sym, s in summary["symbols"].items():
        pnl_pct = (s["equity"] - INITIAL_CAPITAL_PER_COIN) / INITIAL_CAPITAL_PER_COIN * 100.0
        tot_eq += s["equity"]
        tot_upnl += s["unrealized_pnl"]
        tot_fees += s["total_fees"]
        tot_trds += s["trades_count"]
        tot_stops += s["stops_count"]
        print(
            f"{sym:<10} | {s['mark_price']:9.4f} | {s['equity']:9.2f} | {pnl_pct:+6.2f}% | "
            f"{s['unrealized_pnl']:+7.2f} | {s['total_fees']:6.2f} | {s['max_dd_pct']:5.2f}% | "
            f"{s['inv_units']:+4d} | {s['trades_count']:5d} | {s['stops_count']:5d}"
        )

    n_syms = len(summary["symbols"])
    tot_init = INITIAL_CAPITAL_PER_COIN * n_syms
    tot_pct = (tot_eq - tot_init) / tot_init * 100.0 if tot_init > 0 else 0.0
    print("-" * len(hdr))
    print(
        f"{'TOTAL':<10} | {'':>9} | {tot_eq:9.2f} | {tot_pct:+6.2f}% | "
        f"{tot_upnl:+7.2f} | {tot_fees:6.2f} | {'':>6} | {'':>4} | {tot_trds:5d} | {tot_stops:5d}"
    )

    if summary["recent_trades"]:
        print(f"\n最近 {len(summary['recent_trades'])} 笔虚拟成交:")
        for t in summary["recent_trades"]:
            print(
                f"  {t['ts_iso'][:19]} | {t['symbol']:<10} | {t['side']:<4} {t['action']:<12} "
                f"@ {t['price']:.4f} | {t['notional']:5.1f}U | fee={t['fee']:.4f} | "
                f"rpnl={t['realized_pnl']:+7.4f} | inv={t['inv_units']:+d} | {t['reason']}"
            )


def main() -> None:
    parser = argparse.ArgumentParser(description="多币种轻量级 CVD 做市模拟盘（6 币黄金标的池）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="启动单进程多币种实时 WebSocket 模拟盘")
    p_run.add_argument(
        "--symbols",
        type=str,
        default=",".join(DEFAULT_SYMBOLS),
        help="逗号分隔的交易对列表",
    )
    p_run.add_argument("--seconds", type=float, default=None, help="运行时长（秒），默认持续运行")
    p_run.add_argument("--log-interval", type=float, default=60.0, help="心跳日志间隔（秒）")
    p_run.add_argument("--snapshot-interval", type=float, default=300.0, help="净值快照写入间隔（秒）")
    p_run.add_argument("--db", type=Path, default=DB_PATH, help="SQLite 数据库路径")

    p_st = sub.add_parser("status", help="查看 6 币种模拟净值与近期成交")
    p_st.add_argument("--recent", type=int, default=15, help="展示最近 N 笔成交")
    p_st.add_argument("--db", type=Path, default=DB_PATH, help="SQLite 数据库路径")

    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )

    if args.cmd == "run":
        syms = tuple(s.strip().upper() for s in args.symbols.split(",") if s.strip())
        try:
            asyncio.run(
                run_multi_simulation(
                    symbols=syms,
                    db_path=args.db,
                    duration_sec=args.seconds,
                    log_interval_sec=args.log_interval,
                    snapshot_interval_sec=args.snapshot_interval,
                )
            )
        except KeyboardInterrupt:
            print("\n已停止多币种模拟盘。")
    elif args.cmd == "status":
        _print_status(args.db, args.recent)


if __name__ == "__main__":
    main()
