import argparse
import asyncio
import csv
import fcntl
import os
import signal
import sqlite3
import subprocess
import sys
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

from . import candles, order_book, trades
from .storage import DATA_DIR, book_summary_rows, book_window, database_path, open_database
from .streams import CollectionCounts


@contextmanager
def prevent_idle_sleep():
    if sys.platform != "darwin":
        yield
        return
    command = ["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())]
    with subprocess.Popen(command, start_new_session=True) as awake:
        try:
            yield
        finally:
            awake.terminate()


async def collect(db: sqlite3.Connection, seconds: int | None, counts: CollectionCounts) -> None:
    loop = asyncio.get_running_loop()
    main_task = asyncio.current_task()
    loop.add_signal_handler(signal.SIGTERM, main_task.cancel)
    try:
        async with asyncio.timeout(seconds):
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(candles.collect(db, counts))
                tasks.create_task(order_book.collect(db, counts))
                tasks.create_task(trades.collect(db))
    except (TimeoutError, asyncio.CancelledError):
        pass
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


def run_collector(path: Path, seconds: int | None) -> None:
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(path.suffix + ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(f"数据库已有采集进程：{path}") from exc
        with closing(open_database(path)) as db, prevent_idle_sleep():
            counts = CollectionCounts()
            print(f"正在通过 WebSocket 采集 {candles.SYMBOL} → {path}", flush=True)
            try:
                asyncio.run(collect(db, seconds, counts))
            except KeyboardInterrupt:
                pass
            print(f"写入 {counts.book_samples} 个盘口样本和 {counts.closed_candles} 根已收盘 K 线", flush=True)


def export(db: sqlite3.Connection, output: Path) -> tuple[int, int]:
    output.parent.mkdir(parents=True, exist_ok=True)
    count = covered = 0
    db.execute("BEGIN")
    try:
        with NamedTemporaryFile(dir=output.parent, mode="w", newline="", encoding="utf-8", delete=False) as stream:
            temporary = Path(stream.name)
            try:
                writer = csv.writer(stream)
                writer.writerow(("symbol", "market", "open_time_utc", "close_time_utc", *candles.FIELDS, *order_book.FIELDS))
                for row in db.execute("SELECT * FROM candles ORDER BY open_time_ms"):
                    start = row[0]
                    end = start + candles.MINUTE_MS
                    book = order_book.summarize(book_summary_rows(book_window(db, start)), start)
                    writer.writerow((candles.SYMBOL, "binance_usdm_perpetual", candles.utc_time(start).isoformat(),
                                     candles.utc_time(end).isoformat(), *row, *book))
                    count += 1
                    covered += book[1] > 0
                if not count:
                    raise RuntimeError("暂无已采集的收盘 K 线")
                stream.close()
                temporary.replace(output)
            finally:
                temporary.unlink(missing_ok=True)
    finally:
        db.rollback()
    return count, covered


def positive(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("请输入正整数")
    return number


def main() -> None:
    parser = argparse.ArgumentParser(description="采集币安 ETHUSDT 永续的分钟 K 线、主动成交与盘口")
    parser.add_argument("--db", type=Path, default=database_path(), help="SQLite 文件路径")
    commands = parser.add_subparsers(dest="command", required=True)
    collection = commands.add_parser("collect", help="实时采集 1 分钟 K 线和买卖各 20 档盘口")
    collection.add_argument("--seconds", type=positive, help="采集时长，默认持续运行")
    csv_export = commands.add_parser("export", help="将数据库中的已采集行情导出为 CSV")
    csv_export.add_argument("--output", type=Path, default=DATA_DIR / "live.csv", help="CSV 文件路径")
    args = parser.parse_args()

    try:
        if args.command == "collect":
            run_collector(args.db, args.seconds)
        else:
            if args.db.resolve() == args.output.resolve():
                raise RuntimeError("导出文件路径必须与数据库路径不同")
            with closing(open_database(args.db, read_only=True)) as db:
                count, covered = export(db, args.output)
            print(f"已导出 {count} 根 K 线，其中 {covered} 根有盘口覆盖 → {args.output}")
    except (OSError, sqlite3.Error, RuntimeError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
