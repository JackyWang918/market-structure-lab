import argparse
from pathlib import Path

from .config import CACHE_PATH, DEMO_PATH, INTERVAL, SYMBOL, TITLE
from .data import DataError, fetch_history, write_csv
from .demo import demo_candles


def main() -> None:
    parser = argparse.ArgumentParser(description=TITLE)
    commands = parser.add_subparsers(dest="command", required=True)
    fetch = commands.add_parser("fetch", help="下载币安 USDⓈ-M 永续合约 K 线")
    fetch.add_argument("--output", type=Path, default=CACHE_PATH)
    commands.add_parser("demo", help="生成离线演示 CSV")
    args = parser.parse_args()
    try:
        if args.command == "fetch":
            print(f"正在下载 {SYMBOL} {INTERVAL} 已收盘 K 线…", flush=True)
            candles, path = fetch_history(), args.output
        else:
            candles, path = demo_candles(), DEMO_PATH
        write_csv(path, candles)
    except (DataError, OSError) as exc:
        parser.exit(1, f"{exc}\n")
    print(f"已写入 {len(candles)} 根 K 线 → {path.resolve()}")
    print(f"UTC：{candles[0].open_time.isoformat()} 至 {candles[-1].close_time.isoformat()}")


if __name__ == "__main__":
    main()
