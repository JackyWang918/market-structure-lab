"""CLI 入口：uv run python -m gold_etf_monitor [--once] [--dry-run] [--force] [--no-ai] [--test-notify]"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime

from .config import BJ_TZ, load_config
from .notify import send_wecom_text
from .runner import run_daemon, run_once


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gold_etf_monitor",
        description="A股华安黄金ETF（518880）价格位置监测 + AI 新闻解读简报工具",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="执行一次简报后立即退出（适合本机测试或 Windows 任务计划程序调用）",
    )
    parser.add_argument(
        "--slot",
        choices=["morning", "afternoon"],
        default=None,
        help="指定简报槽位（默认按当前北京时间自动判断）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="试跑模式：打印简报并落盘（标记 dry_run=true），但不发企业微信也不占用去重槽位",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="强制执行：忽略休市检测与当日同槽位去重（适合周末/盘后手动联调）",
    )
    parser.add_argument(
        "--no-ai",
        action="store_true",
        help="本次跳过 DeepSeek AI 新闻解读",
    )
    parser.add_argument(
        "--test-notify",
        action="store_true",
        help="发送一条企业微信连通性测试消息并退出",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    args = build_parser().parse_args(argv)
    cfg = load_config()

    if args.test_notify:
        now_str = datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
        ok, detail = send_wecom_text(
            cfg.wecom_webhook_url,
            f"【黄金ETF 518880 监测测试】\n时间：{now_str}（北京时间）\n企业微信推送通道正常。",
            timeout=cfg.request_timeout_sec,
        )
        print(f"test_notify: ok={ok} detail={detail}")
        return 0 if ok else 1

    if args.once:
        outcome = run_once(
            cfg,
            slot=args.slot,
            dry_run=args.dry_run,
            force=args.force,
            no_ai=args.no_ai,
        )
        if outcome.message:
            print(outcome.message)
        print(f"\n[运行结果] status={outcome.status} slot={outcome.slot} trade_date={outcome.trade_date} detail={outcome.detail}")
        return 0 if outcome.status != "send_failed" else 1

    try:
        run_daemon(cfg, dry_run=args.dry_run, no_ai=args.no_ai)
    except KeyboardInterrupt:
        print("已手动停止黄金ETF监测。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
