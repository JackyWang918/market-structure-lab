"""从 Binance 官方静态归档 (data.binance.vision) 拉取全部极端资金费率事件 (|fr| >= 0.50%)
周边 [T-90s, T+330s] 的逐笔成交 (aggTrades)，聚合为 1 秒级 K 线写入 data/extreme_funding_2026.sqlite3。

特点：
- 仅解析落入目标事件时间窗内的行，按时间升序提前终止，内存占用极低；
- 支持断点续传（已拉取的 (symbol, day) 记录在 agg_fetched_days 表中）；
- 无幸存者偏差（包含已下架合约）。

用法：
    uv run python research/dir1_funding_arb/fetch_extreme_funding_1s.py
"""

from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from datetime import UTC, datetime
from io import BytesIO, TextIOWrapper
from pathlib import Path
import sqlite3
import threading
import time
from zipfile import BadZipFile, ZipFile

import requests

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DB_PATH = PROJECT_ROOT / "data" / "extreme_funding_2026.sqlite3"
BASE_URL = "https://data.binance.vision/data/futures/um/daily/aggTrades"

PRE_MS = 90_000     # T - 90s
POST_MS = 330_000   # T + 330s
MAX_WORKERS = 20

_tls = threading.local()


def _session() -> requests.Session:
    s = getattr(_tls, "session", None)
    if s is None:
        s = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=32, pool_maxsize=32)
        s.mount("https://", adapter)
        _tls.session = s
    return s


def init_tables(db: sqlite3.Connection) -> None:
    db.execute("PRAGMA journal_mode=WAL")
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS klines_1s (
            symbol TEXT NOT NULL,
            sec_ms INTEGER NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            volume_usdt REAL NOT NULL,
            trades INTEGER NOT NULL,
            PRIMARY KEY (symbol, sec_ms)
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS agg_fetched_days (
            symbol TEXT NOT NULL,
            day_str TEXT NOT NULL,
            status TEXT NOT NULL,
            PRIMARY KEY (symbol, day_str)
        )
        """
    )
    db.commit()


def build_tasks(db: sqlite3.Connection) -> dict[tuple[str, str], list[tuple[int, int]]]:
    rows = db.execute(
        "SELECT symbol, funding_time_ms FROM extreme_events WHERE ABS(funding_rate) >= 0.005"
    ).fetchall()
    done = {
        (r[0], r[1])
        for r in db.execute("SELECT symbol, day_str FROM agg_fetched_days WHERE status IN ('ok', '404')").fetchall()
    }

    raw_windows: dict[tuple[str, str], list[tuple[int, int]]] = defaultdict(list)
    for sym, t_ms in rows:
        t_min = ((int(t_ms) + 30_000) // 60_000) * 60_000
        w_start = t_min - PRE_MS
        w_end = t_min + POST_MS
        d1 = datetime.fromtimestamp(w_start / 1000, tz=UTC).strftime("%Y-%m-%d")
        d2 = datetime.fromtimestamp(w_end / 1000, tz=UTC).strftime("%Y-%m-%d")
        for d in {d1, d2}:
            if (sym, d) not in done:
                raw_windows[(sym, d)].append((w_start, w_end))

    # Merge overlapping windows per (sym, day)
    merged: dict[tuple[str, str], list[tuple[int, int]]] = {}
    for key, wins in raw_windows.items():
        wins.sort()
        out: list[tuple[int, int]] = []
        for s, e in wins:
            if out and s <= out[-1][1]:
                out[-1] = (out[-1][0], max(out[-1][1], e))
            else:
                out.append((s, e))
        merged[key] = out
    return merged


def fetch_and_aggregate(
    sym: str,
    day_str: str,
    windows: list[tuple[int, int]],
) -> tuple[str, str, str, list[tuple[str, int, float, float, float, float, float, int]]]:
    url = f"{BASE_URL}/{sym}/{sym}-aggTrades-{day_str}.zip"
    s = _session()
    resp = None
    for attempt in range(3):
        try:
            resp = s.get(url, timeout=45)
            if resp.status_code == 404:
                return (sym, day_str, "404", [])
            if resp.status_code == 200:
                break
        except requests.RequestException:
            if attempt == 2:
                return (sym, day_str, "err", [])
            time.sleep(0.5 * (attempt + 1))

    if resp is None or resp.status_code != 200:
        return (sym, day_str, "err", [])

    # buckets: sec_ms -> [open, high, low, close, vol_usdt, trades]
    buckets: dict[int, list] = {}
    w_idx = 0
    n_wins = len(windows)
    w_start, w_end = windows[0]
    max_end = windows[-1][1]

    try:
        with ZipFile(BytesIO(resp.content)) as zf:
            name = zf.namelist()[0]
            with zf.open(name) as raw_f:
                f = TextIOWrapper(raw_f, encoding="utf-8", errors="ignore")
                first = f.readline()
                # Check if first line is header or data
                lines_iter = f if first.startswith("agg_trade_id") else _prepend(first, f)
                for line in lines_iter:
                    parts = line.split(",")
                    if len(parts) < 6:
                        continue
                    try:
                        ts = int(parts[5])
                    except ValueError:
                        continue
                    if ts < w_start:
                        continue
                    while ts > w_end:
                        w_idx += 1
                        if w_idx >= n_wins:
                            break
                        w_start, w_end = windows[w_idx]
                    if ts > max_end or w_idx >= n_wins:
                        break
                    if ts < w_start:
                        continue

                    price = float(parts[1])
                    qty = float(parts[2])
                    sec_ms = (ts // 1000) * 1000
                    b = buckets.get(sec_ms)
                    if b is None:
                        buckets[sec_ms] = [price, price, price, price, price * qty, 1]
                    else:
                        if price > b[1]:
                            b[1] = price
                        if price < b[2]:
                            b[2] = price
                        b[3] = price
                        b[4] += price * qty
                        b[5] += 1
    except (BadZipFile, KeyError, OSError):
        return (sym, day_str, "err", [])

    out_rows = [
        (sym, sec_ms, b[0], b[1], b[2], b[3], b[4], b[5])
        for sec_ms, b in sorted(buckets.items())
    ]
    return (sym, day_str, "ok", out_rows)


def _prepend(first_line: str, rest):
    yield first_line
    yield from rest


def main() -> None:
    t0 = time.time()
    with closing(sqlite3.connect(DB_PATH, timeout=60)) as db:
        init_tables(db)
        tasks = build_tasks(db)
        total = len(tasks)
        print(f"Pending (symbol, day) aggTrades zips to fetch: {total}", flush=True)
        if total == 0:
            return

        done_cnt = 0
        ok_cnt = 0
        not_found_cnt = 0
        err_cnt = 0
        rows_inserted = 0
        batch_rows: list[tuple] = []
        batch_status: list[tuple[str, str, str]] = []

        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
            futs = {
                ex.submit(fetch_and_aggregate, sym, day, wins): (sym, day)
                for (sym, day), wins in tasks.items()
            }
            for fut in as_completed(futs):
                sym, day, status, out_rows = fut.result()
                done_cnt += 1
                if status == "ok":
                    ok_cnt += 1
                    batch_rows.extend(out_rows)
                    batch_status.append((sym, day, "ok"))
                elif status == "404":
                    not_found_cnt += 1
                    batch_status.append((sym, day, "404"))
                else:
                    err_cnt += 1

                if len(batch_status) >= 50 or done_cnt == total:
                    if batch_rows:
                        db.executemany(
                            "INSERT OR REPLACE INTO klines_1s VALUES (?,?,?,?,?,?,?,?)",
                            batch_rows,
                        )
                        rows_inserted += len(batch_rows)
                        batch_rows.clear()
                    if batch_status:
                        db.executemany(
                            "INSERT OR REPLACE INTO agg_fetched_days VALUES (?,?,?)",
                            batch_status,
                        )
                        batch_status.clear()
                    db.commit()

                if done_cnt % 100 == 0 or done_cnt == total:
                    elapsed = time.time() - t0
                    rate = done_cnt / elapsed if elapsed > 0 else 0
                    eta = (total - done_cnt) / rate if rate > 0 else 0
                    print(
                        f"[{done_cnt}/{total}] ok={ok_cnt} 404={not_found_cnt} err={err_cnt} "
                        f"1s_rows={rows_inserted:,} elapsed={elapsed:.1f}s eta={eta:.0f}s",
                        flush=True,
                    )

        print(f"Done in {time.time() - t0:.1f}s. Total 1s rows inserted: {rows_inserted:,}")


if __name__ == "__main__":
    main()
