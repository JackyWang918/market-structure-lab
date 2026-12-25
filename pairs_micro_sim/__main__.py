"""CLI entry point: `uv run python -m pairs_micro_sim run | status`."""

from __future__ import annotations

import argparse
import asyncio
import logging
from pathlib import Path

from .config import DB_PATH, PairsSimConfig
from .runner import run_live_simulation
from .storage import load_summary


def _print_status(db_path: Path, recent: int) -> None:
    summary = load_summary(db_path, recent_limit=recent)
    if not summary["exists"] or not summary["ledgers"]:
        print(f"暂无模拟数据（数据库路径：{db_path}）。请先运行: uv run python -m pairs_micro_sim run")
        return

    print(f"\n=== 12 对全池实时盘口 Maker 配对模拟状态 ({db_path.name}) ===")
    live = summary["runtime"].get("live_status", {}).get("value")
    if live:
        print(
            f"标的就绪: {live['ready_symbols']}/{live['total_symbols']} ({live['total_pairs']} 对) | "
            f"入口门槛: Z>={live['entry_z']:.1f}, MinMove>={live['min_expected_move_pct']:.2f}% | "
            f"累计消息: book={live['book_msgs']:,}, k5m={live['kline_closes']:,}"
        )
        top_z = live.get("top_z_pairs") or []
        if top_z:
            txt = " | ".join(f"{x['pair']} z={x['z_live']:+.2f}({x['exp_move_pct']:.2f}%)" for x in top_z[:4])
            print(f"当前最偏离: {txt}")

    hdr = (
        f"{'Ledger':<22} | {'Equity':>9} | {'PnL%':>7} | {'uPnL':>7} | {'Fees':>6} | "
        f"{'Fund':>6} | {'MDD%':>5} | {'Open':>4} | {'Trds':>4} | {'MakerFill':>9} | {'AvgLR(bp)':>9}"
    )
    print("\n" + hdr)
    print("-" * len(hdr))
    for name, s in sorted(summary["ledgers"].items()):
        pnl_pct = (s["equity"] - 2000.0) / 2000.0 * 100.0
        mkr_txt = f"{s['maker_fills']}/{s['maker_attempts']}" if s["maker_attempts"] else "—"
        print(
            f"{name:<22} | {s['equity']:9.2f} | {pnl_pct:+6.2f}% | {s['unrealized_pnl']:+7.2f} | "
            f"{s['total_fees']:6.2f} | {s['total_funding']:+6.2f} | {s['max_dd_pct']:4.2f}% | "
            f"{s['open_pairs']:4d} | {s['trades_count']:4d} | {mkr_txt:>9} | {s['avg_leg_risk_bps']:+9.2f}"
        )

    if summary["maker_stats"]:
        print("\nMaker 挂单统计:", ", ".join(f"{k}={v}" for k, v in sorted(summary["maker_stats"].items())))

    if summary["recent_trades"]:
        print(f"\n最近 {len(summary['recent_trades'])} 笔已平仓配对:")
        for t in summary["recent_trades"]:
            print(
                f"  {t['exit_iso'][:19]} | {t['ledger']:<20} | {t['pair']:<20} dir={t['direction']:+d} | "
                f"hold={t['hold_sec']/3600:4.1f}h | net={t['net_pnl']:+7.3f}U (fee={t['fees']:.2f} lr={t['leg_risk_bps']:+.1f}bp) | "
                f"{t['entry_mode']}->{t['exit_mode']} ({t['reason']})"
            )


def main() -> None:
    parser = argparse.ArgumentParser(description="12 对全池实时盘口 Maker 配对模拟盘（A/B 双账本对照）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="启动 12 对全池实时 WebSocket A/B 模拟盘")
    p_run.add_argument("--seconds", type=float, default=None, help="运行时长（秒），不填则持续运行")
    p_run.add_argument("--log-interval", type=float, default=30.0, help="心跳日志打印间隔（秒）")
    p_run.add_argument("--entry-z", type=float, default=3.5, help="进场 Z-Score 门槛（默认 3.5）")
    p_run.add_argument("--db", type=Path, default=DB_PATH, help="SQLite 数据库路径")

    p_st = sub.add_parser("status", help="查看当前 A/B 双账本净值、Maker 成交率与腿险统计")
    p_st.add_argument("--recent", type=int, default=15, help="展示最近 N 笔已平仓配对")
    p_st.add_argument("--db", type=Path, default=DB_PATH, help="SQLite 数据库路径")

    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )

    if args.cmd == "run":
        cfg = PairsSimConfig(entry_z=args.entry_z)
        try:
            asyncio.run(
                run_live_simulation(
                    db_path=args.db,
                    duration_sec=args.seconds,
                    log_interval_sec=args.log_interval,
                    cfg=cfg,
                )
            )
        except KeyboardInterrupt:
            print("\n已停止配对模拟盘。")
    elif args.cmd == "status":
        _print_status(args.db, args.recent)


if __name__ == "__main__":
    main()
