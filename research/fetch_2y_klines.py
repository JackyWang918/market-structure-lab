"""一键拉取 2024-11 至今 ETHUSDT 永续合约完整 1h 与 1m K 线至本地 SQLite（支持 Mac / Windows）。

用法：
    uv run python research/fetch_2y_klines.py
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from zec_replay.klines_2026 import (
    INTERVAL_MS,
    KLINES_DB_PATH,
    _download_zip_rows,
    _fetch_rest_range,
    _parse_kline_row,
    open_klines_db,
)

OUT_DB = PROJECT_ROOT / "data" / "ETHUSDT_202412_2026_klines.sqlite3"
SYMBOL = "ETHUSDT"
START_UTC = datetime(2024, 11, 1, 0, 0, tzinfo=UTC)


def _iter_months(start_utc: datetime, end_utc: datetime) -> list[str]:
    months: list[str] = []
    cur = datetime(start_utc.year, start_utc.month, 1, tzinfo=UTC)
    limit = datetime(end_utc.year, end_utc.month, 1, tzinfo=UTC)
    while cur < limit:
        months.append(cur.strftime("%Y-%m"))
        cur = datetime(cur.year + (1 if cur.month == 12 else 0), 1 if cur.month == 12 else cur.month + 1, 1, tzinfo=UTC)
    return months


def _download_path(path: str) -> tuple[str, list[tuple]]:
    raw_rows = _download_zip_rows(path)
    if not raw_rows:
        return path, []
    parsed = []
    for raw in raw_rows:
        if not raw or raw[0] == "open_time":
            continue
        parsed.append(_parse_kline_row(raw))
    return path, parsed


def main() -> None:
    now_utc = datetime.now(UTC)
    months = _iter_months(START_UTC, now_utc)
    daily_dates: list[str] = []
    d = datetime(now_utc.year, now_utc.month, 1, tzinfo=UTC).date()
    while d < now_utc.date():
        daily_dates.append(d.isoformat())
        d += timedelta(days=1)

    with closing(open_klines_db(OUT_DB)) as db:
        if KLINES_DB_PATH.is_file():
            print("检测到本地 2026 库，先复用已有 2026 数据…", flush=True)
            db.execute("ATTACH DATABASE ? AS src", (str(KLINES_DB_PATH),))
            with db:
                db.execute("INSERT OR IGNORE INTO klines_1h SELECT * FROM src.klines_1h")
                db.execute("INSERT OR IGNORE INTO klines_1m SELECT * FROM src.klines_1m")
            db.execute("DETACH DATABASE src")

        for interval in ("1h", "1m"):
            step_ms = INTERVAL_MS[interval]
            start_ms = int(START_UTC.timestamp() * 1000)
            end_ms = (int(now_utc.timestamp() * 1000) // step_ms) * step_ms - 1

            paths = [f"monthly/klines/{SYMBOL}/{interval}/{SYMBOL}-{interval}-{m}" for m in months]
            paths += [f"daily/klines/{SYMBOL}/{interval}/{SYMBOL}-{interval}-{day}" for day in daily_dates]
            print(f"正在下载 {interval} 归档（{len(months)} 个月 + {len(daily_dates)} 天）…", flush=True)

            with ThreadPoolExecutor(max_workers=6) as pool:
                for path, rows in pool.map(_download_path, paths):
                    if rows:
                        with db:
                            db.executemany(
                                f"INSERT OR REPLACE INTO klines_{interval} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                rows,
                            )

            mx = db.execute(f"SELECT MAX(open_time_ms) FROM klines_{interval}").fetchone()[0]
            tail_start = max(start_ms, (mx + step_ms) if mx is not None else start_ms)
            if tail_start <= end_ms:
                rest_rows = _fetch_rest_range(interval, tail_start, end_ms)
                if rest_rows:
                    with db:
                        db.executemany(
                            f"INSERT OR REPLACE INTO klines_{interval} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            rest_rows,
                        )

            cnt, mn, mx_final = db.execute(
                f"SELECT COUNT(*), MIN(open_time_ms), MAX(open_time_ms) FROM klines_{interval}"
            ).fetchone()
            expected = (mx_final - mn) // step_ms + 1
            print(f"校验 {interval}: 共 {cnt:,} 根 | 预期 {expected:,} | 缺口 {expected - cnt}", flush=True)


if __name__ == "__main__":
    main()
