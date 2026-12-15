import argparse
import csv
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from io import BytesIO, TextIOWrapper
from pathlib import Path
from time import sleep
from zipfile import ZipFile

import requests

from .config import BINANCE_URL, PROJECT_DIR, REQUEST_ATTEMPTS, REQUEST_TIMEOUT, SYMBOL
from .data import DataError

ARCHIVE = "https://data.binance.vision/data/futures/um"
ARCHIVE_ORIGIN = "https://s3.ap-northeast-1.amazonaws.com/data.binance.vision/data/futures/um"
KLINES_DB_PATH = PROJECT_DIR / "data" / f"{SYMBOL}_2026_klines.sqlite3"
HOUR_CSV_PATH = PROJECT_DIR / "data" / f"{SYMBOL}_1h_2026.csv"
MINUTE_CSV_PATH = PROJECT_DIR / "data" / f"{SYMBOL}_1m_2026.csv"

CSV_FIELDS = (
    "open_time_utc", "close_time_utc",
    "open", "high", "low", "close",
    "volume_eth", "volume_usdt",
    "taker_buy_eth", "taker_buy_usdt",
    "taker_sell_eth", "taker_sell_usdt",
)

INTERVAL_MS = {"1h": 3_600_000, "1m": 60_000}


def open_klines_db(path: Path = KLINES_DB_PATH, *, read_only: bool = False) -> sqlite3.Connection:
    if read_only:
        db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(path, timeout=30)
        db.execute("PRAGMA journal_mode=WAL")
        for interval in ("1h", "1m"):
            db.execute(f"""
                CREATE TABLE IF NOT EXISTS klines_{interval} (
                    open_time_ms INTEGER PRIMARY KEY,
                    close_time_ms INTEGER NOT NULL,
                    open REAL NOT NULL,
                    high REAL NOT NULL,
                    low REAL NOT NULL,
                    close REAL NOT NULL,
                    volume_eth REAL NOT NULL,
                    volume_usdt REAL NOT NULL,
                    taker_buy_eth REAL NOT NULL,
                    taker_buy_usdt REAL NOT NULL,
                    taker_sell_eth REAL NOT NULL,
                    taker_sell_usdt REAL NOT NULL
                )
            """)
    db.row_factory = sqlite3.Row
    return db


def _download_zip_rows(path: str) -> list[list[str]] | None:
    for attempt in range(REQUEST_ATTEMPTS):
        base = ARCHIVE if attempt == 0 else ARCHIVE_ORIGIN
        url = f"{base}/{path}.zip"
        try:
            resp = requests.get(url, timeout=30)
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            with ZipFile(BytesIO(resp.content)) as zf:
                name = zf.namelist()[0]
                with TextIOWrapper(zf.open(name), encoding="utf-8-sig", newline="") as stream:
                    return list(csv.reader(stream))
        except requests.RequestException as exc:
            if attempt + 1 == REQUEST_ATTEMPTS:
                raise DataError(f"下载失败 · {url} · {exc}") from exc
            sleep(2 ** attempt)
    return None


def _parse_kline_row(row: list) -> tuple:
    open_ms = int(row[0])
    close_ms = int(row[6])
    o, h, l, c = float(row[1]), float(row[2]), float(row[3]), float(row[4])
    vol_eth = float(row[5])
    vol_usdt = float(row[7])
    buy_eth = float(row[9])
    buy_usdt = float(row[10])
    sell_eth = max(0.0, vol_eth - buy_eth)
    sell_usdt = max(0.0, vol_usdt - buy_usdt)
    return (open_ms, close_ms, o, h, l, c, vol_eth, vol_usdt, buy_eth, buy_usdt, sell_eth, sell_usdt)


def _fetch_rest_range(interval: str, start_ms: int, end_ms: int) -> list[tuple]:
    step_ms = INTERVAL_MS[interval]
    rows: list[tuple] = []
    cur = start_ms
    session = requests.Session()
    while cur <= end_ms:
        for attempt in range(REQUEST_ATTEMPTS):
            try:
                resp = session.get(
                    f"{BINANCE_URL}/fapi/v1/klines",
                    params={"symbol": SYMBOL, "interval": interval, "startTime": cur, "endTime": end_ms, "limit": 1500},
                    timeout=REQUEST_TIMEOUT,
                )
                resp.raise_for_status()
                batch = resp.json()
                break
            except requests.RequestException as exc:
                if attempt + 1 == REQUEST_ATTEMPTS:
                    raise DataError(f"REST 下载失败 · {interval} · {exc}") from exc
                sleep(2 ** attempt)
        if not batch:
            break
        for raw in batch:
            rows.append(_parse_kline_row(raw))
        next_cur = int(batch[-1][0]) + step_ms
        if next_cur <= cur:
            break
        cur = next_cur
    return rows


def download_interval(db: sqlite3.Connection, interval: str, start_date_utc: datetime, end_utc: datetime) -> int:
    start_ms = int(start_date_utc.timestamp() * 1000)
    step_ms = INTERVAL_MS[interval]
    # Only closed bars
    end_ms = (int(end_utc.timestamp() * 1000) // step_ms) * step_ms - 1

    # Determine months and recent days
    months: list[str] = []
    cur_month = datetime(start_date_utc.year, start_date_utc.month, 1, tzinfo=UTC)
    this_month = datetime(end_utc.year, end_utc.month, 1, tzinfo=UTC)
    while cur_month < this_month:
        if cur_month >= datetime(2026, 1, 1, tzinfo=UTC):
            months.append(cur_month.strftime("%Y-%m"))
        if cur_month.month == 12:
            cur_month = datetime(cur_month.year + 1, 1, 1, tzinfo=UTC)
        else:
            cur_month = datetime(cur_month.year, cur_month.month + 1, 1, tzinfo=UTC)

    # Also include 2025-12-31 daily zip so 2026-01-01 has prior-day context
    daily_dates = [datetime(2025, 12, 31, tzinfo=UTC).date()]
    d = datetime(end_utc.year, end_utc.month, 1, tzinfo=UTC).date()
    while d < end_utc.date():
        daily_dates.append(d)
        d += timedelta(days=1)

    paths = [f"monthly/klines/{SYMBOL}/{interval}/{SYMBOL}-{interval}-{m}" for m in months]
    paths += [f"daily/klines/{SYMBOL}/{interval}/{SYMBOL}-{interval}-{day.isoformat()}" for day in daily_dates]

    all_rows: dict[int, tuple] = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        for result in pool.map(_download_zip_rows, paths):
            if not result:
                continue
            for raw in result:
                if not raw or raw[0] == "open_time":
                    continue
                parsed = _parse_kline_row(raw)
                if start_ms <= parsed[0] <= end_ms:
                    all_rows[parsed[0]] = parsed

    # Fill any tail gap via REST API
    max_archive_ms = max(all_rows) if all_rows else start_ms - step_ms
    tail_start = max(start_ms, max_archive_ms + step_ms)
    if tail_start <= end_ms:
        for parsed in _fetch_rest_range(interval, tail_start, end_ms):
            if start_ms <= parsed[0] <= end_ms:
                all_rows[parsed[0]] = parsed

    ordered = [all_rows[k] for k in sorted(all_rows)]
    with db:
        db.executemany(
            f"INSERT OR REPLACE INTO klines_{interval} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ordered,
        )
    return len(ordered)


def export_csv(db: sqlite3.Connection, interval: str, out_path: Path, min_ms: int) -> int:
    rows = db.execute(
        f"SELECT * FROM klines_{interval} WHERE open_time_ms >= ? ORDER BY open_time_ms",
        (min_ms,),
    ).fetchall()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(CSV_FIELDS)
        for r in rows:
            ot = datetime.fromtimestamp(r["open_time_ms"] / 1000, tz=UTC).isoformat()
            ct = datetime.fromtimestamp((r["close_time_ms"] + 1) / 1000, tz=UTC).isoformat()
            writer.writerow((
                ot, ct, r["open"], r["high"], r["low"], r["close"],
                r["volume_eth"], r["volume_usdt"],
                r["taker_buy_eth"], r["taker_buy_usdt"],
                r["taker_sell_eth"], r["taker_sell_usdt"],
            ))
    return len(rows)


def query_klines(interval: str, start_ms: int, end_ms: int, db_path: Path = KLINES_DB_PATH) -> list[dict]:
    if not db_path.is_file():
        return []
    with closing(open_klines_db(db_path, read_only=True)) as db:
        rows = db.execute(
            f"SELECT * FROM klines_{interval} WHERE open_time_ms >= ? AND open_time_ms < ? ORDER BY open_time_ms",
            (start_ms, end_ms),
        ).fetchall()
    return [dict(r) for r in rows]


def main() -> None:
    parser = argparse.ArgumentParser(description="下载 2026 至今 ETHUSDT 永续 1h 与 1m K 线")
    parser.add_argument("--no-csv", action="store_true", help="仅写入 SQLite，不导出 CSV")
    args = parser.parse_args()

    start_utc = datetime(2025, 12, 31, 0, 0, tzinfo=UTC)
    now_utc = datetime.now(UTC)
    jan1_ms = int(datetime(2026, 1, 1, 0, 0, tzinfo=UTC).timestamp() * 1000)

    with closing(open_klines_db()) as db:
        n1h = download_interval(db, "1h", start_utc, now_utc)
        print(f"1h 已入库: {n1h:,} 根", flush=True)
        n1m = download_interval(db, "1m", start_utc, now_utc)
        print(f"1m 已入库: {n1m:,} 根", flush=True)
        if not args.no_csv:
            c1h = export_csv(db, "1h", HOUR_CSV_PATH, jan1_ms)
            c1m = export_csv(db, "1m", MINUTE_CSV_PATH, jan1_ms)
            print(f"已导出 CSV: {HOUR_CSV_PATH} ({c1h:,} 行), {MINUTE_CSV_PATH} ({c1m:,} 行)", flush=True)


if __name__ == "__main__":
    main()
