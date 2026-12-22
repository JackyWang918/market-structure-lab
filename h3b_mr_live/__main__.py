"""H3b 4h 顺势回调均值回归实盘/模拟系统 CLI 入口。

用法：
    uv run python -m h3b_mr_live once --dry-run
    uv run python -m h3b_mr_live run --dry-run
    uv run python -m h3b_mr_live run --live
    uv run python -m h3b_mr_live status
"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
import json

from .config import DISPLAY_ZONE, load_config
from .engine import H3bEngine
from .storage import Storage


def main() -> None:
    parser = argparse.ArgumentParser(description="H3b 4h 顺势回调均值回归实盘/模拟系统")
    sub = parser.add_subparsers(dest="cmd", required=True)

    for name in ("once", "run"):
        p = sub.add_parser(name)
        g = p.add_mutually_exclusive_group()
        g.add_argument("--dry-run", action="store_true", help="强制模拟模式（默认）")
        g.add_argument("--live", action="store_true", help="启用真实下单模式")

    sub.add_parser("status", help="查看当前持仓、历史成交与最近评估记录")

    args = parser.parse_args()
    if args.cmd == "status":
        st = Storage().summary_stats()
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return

    mode_override = "LIVE" if getattr(args, "live", False) else ("DRY_RUN" if getattr(args, "dry_run", False) else None)
    cfg = load_config(mode_override=mode_override)
    engine = H3bEngine(cfg)

    if args.cmd == "once":
        engine.evaluate_once()
    elif args.cmd == "run":
        engine.run_forever()


if __name__ == "__main__":
    main()
