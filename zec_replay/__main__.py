import argparse
from datetime import UTC, datetime
from pathlib import Path

from .config import BAR_DURATION, CACHE_PATH, DEMO_PATH, DISPLAY_ZONE, INTERVAL, PROJECT_DIR, SYMBOL, TITLE
from .data import DataError, fetch_history, read_csv, replay_start, replay_window, write_csv
from .deepseek import DeepSeekError, candle_time, load_review, market_payload, read_config, request_review, review_key, save_review
from .demo import demo_candles
from .evidence import check_reference_range


def prewarm_reviews(path: Path, count: int) -> None:
    candles = read_csv(path)
    first = replay_start(candles)
    end = min(first + count, len(candles))
    config = read_config()
    for cursor in range(first, end):
        window = replay_window(candles, cursor)
        market = market_payload(window, check_reference_range(window))
        key = review_key(config.model, market)
        stamp = candle_time(window[-1])
        if load_review(key) is None:
            print(f"[{cursor - first + 1}/{end - first}] 正在生成 {stamp}", flush=True)
            save_review(key, request_review(config, market))
        else:
            print(f"[{cursor - first + 1}/{end - first}] 已有解读 {stamp}", flush=True)
    print(f"默认回放区间前 {end - first} 根 K 线的解读已就绪。", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=TITLE)
    commands = parser.add_subparsers(dest="command", required=True)
    fetch = commands.add_parser("fetch", help="下载币安 USDⓈ-M 永续合约 K 线")
    fetch.add_argument("--output", type=Path, default=CACHE_PATH)
    commands.add_parser("demo", help="生成离线演示 CSV")
    prewarm = commands.add_parser("prewarm", help="预生成默认回放区间开头的 DeepSeek 解读")
    prewarm.add_argument("--csv", type=Path, default=CACHE_PATH)
    prewarm.add_argument("--count", type=int, default=10)
    live = commands.add_parser("live", help="启动本机实盘和回放页面")
    live.add_argument("--execute-orders", action="store_true", help="允许 AI 小时分析提交 ETHUSDT 实盘市价单")
    monitor = commands.add_parser("monitor", help="独立运行实盘小时监控（仅分析）")
    monitor.add_argument("--status", action="store_true", help="检查监控是否运行，不访问币安或 DeepSeek")
    entry = commands.add_parser("entry-review", help="补录一小时内的外部开仓成交及当时依据")
    entry.add_argument("--hour", required=True, help="该小时的收盘时点，未带时区时按北京时间")
    entry.add_argument("--confirm-manual-order", type=int, help="将已确认的外部订单标为手动开仓")
    args = parser.parse_args()
    if args.command == "entry-review":
        import sqlite3

        from .entry_review import evidence_lines, review_external_entries
        from .live import LIVE_LEDGER, LiveError, read_credentials

        try:
            cutoff = datetime.fromisoformat(args.hour)
            if cutoff.tzinfo is None:
                cutoff = cutoff.replace(tzinfo=DISPLAY_ZONE)
            cutoff = cutoff.astimezone(UTC)
            if cutoff.minute or cutoff.second or cutoff.microsecond or cutoff > datetime.now(UTC):
                raise ValueError("请填写已过去的整点，按该整点之前的一小时补录。")
            records = review_external_entries(
                LIVE_LEDGER, read_credentials(), read_config(), cutoff - BAR_DURATION, cutoff,
                confirm_manual_order=args.confirm_manual_order,
            )
        except (DataError, LiveError, OSError, ValueError, sqlite3.Error) as exc:
            entry.exit(1, f"开仓复盘补录未完成。{exc}\n")
        print(f"已核对 {len(records)} 条外部开仓成交。")
        for record in records:
            print(f"{'开多' if record['side'] == 'LONG' else '开空'} {record['quantity']} ETH · {record['price']} USDT")
            for line in evidence_lines(record.get("facts", [])):
                print(line)
            if record.get("review"):
                print(record["review"])
            elif record.get("data_error"):
                print(record["data_error"])
        if args.confirm_manual_order is not None and not any(
            item["order_id"] == str(args.confirm_manual_order) and item["source"] == "manual" for item in records
        ):
            entry.exit(1, "本轮没有查到指定的手动开仓订单。\n")
        return
    if args.command == "monitor":
        import sqlite3

        from .live import live_monitor

        if args.status:
            try:
                print("running" if live_monitor.worker_running() else "stopped")
            except (OSError, sqlite3.Error) as exc:
                monitor.exit(1, f"无法检查小时监控状态。{exc}\n")
            return
        live_monitor.start(execute_orders=False)
        try:
            live_monitor.wait()
        except KeyboardInterrupt:
            live_monitor.pause()
            live_monitor.wait()
            return
        _, _, problem = live_monitor.status()
        monitor.exit(1, f"{problem or '小时监控已退出。'}\n")
    if args.command == "live":
        from socket import socket

        from streamlit.web import cli as streamlit_cli

        from .live import live_monitor

        try:
            with socket() as listener:
                listener.bind(("127.0.0.1", 8501))
        except OSError:
            live.exit(1, "本机 8501 端口无法使用。请先结束旧的回放服务。\n")
        live_monitor.start(execute_orders=args.execute_orders)
        streamlit_cli.main(args=["run", str(PROJECT_DIR / "app.py"), "--server.address", "127.0.0.1",
                                 "--server.port", "8501", "--server.headless", "true", "--server.fileWatcherType", "none"])
        return
    try:
        if args.command == "prewarm":
            if args.count < 1:
                prewarm.error("--count 必须大于 0")
            prewarm_reviews(args.csv, args.count)
            return
        if args.command == "fetch":
            print(f"正在下载 {SYMBOL} {INTERVAL} 已收盘 K 线…", flush=True)
            candles, path = fetch_history(), args.output
        else:
            candles, path = demo_candles(), DEMO_PATH
        write_csv(path, candles)
    except (DataError, DeepSeekError, OSError) as exc:
        parser.exit(1, f"{exc}\n")
    print(f"已写入 {len(candles)} 根 K 线 → {path.resolve()}")
    print(f"UTC：{candles[0].open_time.isoformat()} 至 {candles[-1].close_time.isoformat()}")


if __name__ == "__main__":
    main()
