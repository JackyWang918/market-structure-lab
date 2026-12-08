import argparse
from pathlib import Path

from .config import CACHE_PATH, DEMO_PATH, INTERVAL, SYMBOL, TITLE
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
    args = parser.parse_args()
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
