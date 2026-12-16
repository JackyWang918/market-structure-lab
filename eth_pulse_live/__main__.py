"""命令行入口：python -m eth_pulse_live [once|run|status|dashboard]"""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
from pathlib import Path

from .config import DEFAULT_DASHBOARD_PORT, DISPLAY_ZONE, load_config
from .engine import run_loop, run_once
from .storage import get_dry_cash, is_paused, list_recent_runs, load_active_position


def _setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def main() -> None:
    _setup_logging()
    parser = argparse.ArgumentParser(description="ETH 1m 脉冲质检实盘/模拟系统")
    sub = parser.add_subparsers(dest="cmd", required=True)

    for name, help_text in (
        ("once", "立即对最新已收盘整点执行一次评估"),
        ("run", "启动每小时整点常驻监控与交易循环"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--live", action="store_true", help="切换到真实下单模式（默认为 DRY_RUN 模拟模式）")
        p.add_argument("--dry-run", action="store_true", help="强制使用 DRY_RUN 模拟模式")
        if name == "once":
            p.add_argument("--force", action="store_true", help="即使当前整点已评估过仍强制重跑")

    sub.add_parser("status", help="查看当前持仓、模式与最近评估记录")

    dash = sub.add_parser("dashboard", help="启动独立 Streamlit 监控看板")
    dash.add_argument("--port", type=int, default=DEFAULT_DASHBOARD_PORT, help=f"端口（默认 {DEFAULT_DASHBOARD_PORT}）")

    args = parser.parse_args()

    if args.cmd == "dashboard":
        script = Path(__file__).resolve().parent / "dashboard.py"
        cmd = [
            sys.executable, "-m", "streamlit", "run", str(script),
            "--server.address", "127.0.0.1",
            "--server.port", str(args.port),
            "--server.headless", "true",
        ]
        raise SystemExit(subprocess.call(cmd))

    if args.cmd == "status":
        cfg = load_config()
        pos = load_active_position(cfg.mode)
        runs = list_recent_runs(limit=3)
        out = {
            "configured_mode": cfg.mode,
            "paused": is_paused(),
            "dry_cash_usdt": round(get_dry_cash(), 2),
            "active_position": pos.to_dict() if pos else None,
            "recent_runs": [
                {
                    "cutoff_utc": r["cutoff_utc"],
                    "mode": r["mode"],
                    "close_price": r["close_price"],
                    "max_1m_body_pct": round(r["max_1m_body_pct"], 3),
                    "has_pulse": bool(r["has_pulse"]),
                    "action": r["action"],
                    "filter_note": r["filter_note"],
                }
                for r in runs
            ],
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return

    mode_override = "LIVE" if getattr(args, "live", False) else ("DRY_RUN" if getattr(args, "dry_run", False) else None)
    cfg = load_config(mode_override=mode_override)

    if args.cmd == "once":
        res = run_once(cfg, force=args.force)
        print(json.dumps({
            "cutoff_utc": res.get("cutoff_utc"),
            "mode": res.get("mode", cfg.mode),
            "action": res.get("action"),
            "close_price": res.get("close_price"),
            "max_1m_body_pct": res.get("max_1m_body_pct"),
            "has_pulse": res.get("has_pulse"),
            "filter_note": res.get("filter_note"),
            "news_count": len((res.get("news") or {}).get("items", [])),
            "skipped": res.get("skipped", False),
        }, ensure_ascii=False, indent=2))
    elif args.cmd == "run":
        run_loop(cfg)


if __name__ == "__main__":
    main()
