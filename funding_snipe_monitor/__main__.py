"""CLI 入口：支持 run / once / dashboard / status。"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
from pathlib import Path
import subprocess
import sys

from .config import DISPLAY_ZONE, load_config
from .storage import read_monitor_summary
from .worker import FundingMonitorWorker


def main() -> None:
    parser = argparse.ArgumentParser(description="极端资金费率监听与模拟成交监控系统")
    sub = parser.add_subparsers(dest="cmd", required=True)

    run_p = sub.add_parser("run", help="持续运行后台全市场监听与模拟/实盘守护进程")
    mode_grp = run_p.add_mutually_exclusive_group()
    mode_grp.add_argument("--dry-run", action="store_true", help="模拟盘模式（默认）")
    mode_grp.add_argument("--live", action="store_true", help="实盘模式（逐仓5x固定小额）")

    once_p = sub.add_parser("once", help="执行单次全市场扫描并打印结果")
    once_p.add_argument("--live", action="store_true", help="使用实盘配置")

    sub.add_parser("status", help="查看当前守护状态与净值")

    dash = sub.add_parser("dashboard", help="启动本地 Streamlit 监控面板")
    dash.add_argument("--port", type=int, default=None, help="监听端口（默认 8520）")

    args = parser.parse_args()
    mode_override = "LIVE" if getattr(args, "live", False) else ("DRY_RUN" if getattr(args, "dry_run", False) else None)
    cfg = load_config(mode_override=mode_override)

    if args.cmd == "run":
        FundingMonitorWorker(cfg=cfg).run_forever()
    elif args.cmd == "once":
        res = FundingMonitorWorker(cfg=cfg).run_once()
        print(
            f"扫描完成: 全市场 {res['total_scanned']} 币种 | 观察池 {res['watch_count']} | "
            f"准触发 {res['qualified_count']} | 持仓 {res['open_count']}"
        )
    elif args.cmd == "status":
        s = read_monitor_summary()
        last_ms = int(s.get("last_scan_ms", "0"))
        dt_str = (
            datetime.fromtimestamp(last_ms / 1000, tz=UTC).astimezone(DISPLAY_ZONE).strftime("%Y-%m-%d %H:%M:%S")
            if last_ms
            else "从未运行"
        )
        print(
            f"最后心跳: {dt_str} | 扫描币种: {s.get('total_symbols_scanned', '0')} | "
            f"观察池: {s.get('watch_count', '0')} | 模拟净值: {float(s.get('equity_usdt', cfg.initial_equity_usdt)):.2f} U"
        )
    elif args.cmd == "dashboard":
        port = args.port or cfg.dashboard_port
        dash_path = Path(__file__).resolve().parent / "dashboard.py"
        cmd = [
            sys.executable,
            "-m",
            "streamlit",
            "run",
            str(dash_path),
            "--server.port",
            str(port),
            "--server.address",
            "127.0.0.1",
            "--server.headless",
            "true",
        ]
        raise SystemExit(subprocess.call(cmd))


if __name__ == "__main__":
    main()
