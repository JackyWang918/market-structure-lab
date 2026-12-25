"""Fetch 5-year (2021-10 ~ 2026-12) ETHUSDT 1h klines, hourly 1m-pulse aggregates, and Deribit ETH DVOL.

Saves compact SQLite database to data/ETHUSDT_5y_dvol_audit.sqlite3 (ignored by Git).
"""

from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3
import sys
import time
import urllib.request

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from zec_replay.klines_2026 import (
    INTERVAL_MS,
    _download_zip_rows,
    _fetch_rest_range,
    _parse_kline_row,
)

OUT_DB = PROJECT_ROOT / "data" / "ETHUSDT_5y_dvol_audit.sqlite3"
SYMBOL = "ETHUSDT"
START_UTC = datetime(2021, 10, 1, 0, 0, tzinfo=UTC)
PULSE_THRESHOLD = 0.005


def _iter_months(start_utc: datetime, end_utc: datetime) -> list[str]:
    months: list[str] = []
    cur = datetime(start_utc.year, start_utc.month, 1, tzinfo=UTC)
    limit = datetime(end_utc.year, end_utc.month, 1, tzinfo=UTC)
    while cur < limit:
        months.append(cur.strftime("%Y-%m"))
        cur = datetime(
            cur.year + (1 if cur.month == 12 else 0),
            1 if cur.month == 12 else cur.month + 1,
            1,
            tzinfo=UTC,
        )
    return months


def _open_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS klines_1h (
            open_time_ms INTEGER PRIMARY KEY,
            close_time_ms INTEGER NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            volume_eth REAL NOT NULL
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS pulse_1h (
            open_time_ms INTEGER PRIMARY KEY,
            bar_count INTEGER NOT NULL,
            max_up_body REAL NOT NULL,
            max_down_body REAL NOT NULL,
            max_range REAL NOT NULL,
            pulse_count INTEGER NOT NULL
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS dvol_1h (
            open_time_ms INTEGER PRIMARY KEY,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL
        )
        """
    )
    return db


def _download_1h_zip(path: str) -> tuple[str, list[tuple]]:
    raw_rows = _download_zip_rows(path)
    if not raw_rows:
        return path, []
    out = []
    for raw in raw_rows:
        if not raw or raw[0] == "open_time":
            continue
        r = _parse_kline_row(raw)
        out.append((r[0], r[1], r[2], r[3], r[4], r[5], r[6]))
    return path, out


def _aggregate_1m_rows(rows: list[tuple]) -> list[tuple]:
    """Aggregate raw 1m tuples into per-hour pulse summary rows."""
    acc: dict[int, list] = {}
    for open_ms, o, h, l, c in rows:
        if o <= 0:
            continue
        hr = (open_ms // 3_600_000) * 3_600_000
        up_body = max(0.0, (c - o) / o)
        down_body = max(0.0, (o - c) / o)
        abs_body = max(up_body, down_body)
        rng = (h - l) / o
        st = acc.get(hr)
        if st is None:
            acc[hr] = [1, up_body, down_body, rng, 1 if abs_body >= PULSE_THRESHOLD else 0]
        else:
            st[0] += 1
            if up_body > st[1]:
                st[1] = up_body
            if down_body > st[2]:
                st[2] = down_body
            if rng > st[3]:
                st[3] = rng
            if abs_body >= PULSE_THRESHOLD:
                st[4] += 1
    return [(hr, st[0], st[1], st[2], st[3], st[4]) for hr, st in sorted(acc.items())]


def _download_1m_zip_agg(path: str) -> tuple[str, list[tuple]]:
    raw_rows = _download_zip_rows(path)
    if not raw_rows:
        return path, []
    parsed: list[tuple] = []
    for raw in raw_rows:
        if not raw or raw[0] == "open_time":
            continue
        parsed.append((int(raw[0]), float(raw[1]), float(raw[2]), float(raw[3]), float(raw[4])))
    return path, _aggregate_1m_rows(parsed)


def _get_opener() -> urllib.request.OpenerDirector:
    proxy = None
    try:
        import winreg

        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        )
        enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
        if enabled:
            proxy, _ = winreg.QueryValueEx(key, "ProxyServer")
    except Exception:
        pass
    if proxy:
        if "://" not in proxy:
            proxy = f"http://{proxy}"
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        )
    return urllib.request.build_opener()


def fetch_deribit_eth_dvol(start_ms: int, end_ms: int) -> list[tuple[int, float, float, float, float]]:
    opener = _get_opener()
    chunk_ms = 1000 * 3_600_000
    rows_by_ts: dict[int, tuple[int, float, float, float, float]] = {}
    cur_end = end_ms
    pages = 0
    while cur_end > start_ms:
        cur_start = max(start_ms, cur_end - chunk_ms)
        url = (
            "https://www.deribit.com/api/v2/public/get_volatility_index_data"
            f"?currency=ETH&start_timestamp={cur_start}&end_timestamp={cur_end}&resolution=3600"
        )
        payload = None
        last_err: Exception | None = None
        for attempt in range(4):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with opener.open(req, timeout=20) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                break
            except Exception as exc:
                last_err = exc
                time.sleep(1.0 + attempt)
        if payload is None:
            raise RuntimeError(f"Deribit DVOL fetch failed: {last_err}")

        result = payload.get("result", {})
        data = result.get("data", [])
        if not data:
            cur_end = cur_start
            continue
        for item in data:
            ts_ms = int(item[0])
            if start_ms <= ts_ms <= end_ms:
                rows_by_ts[ts_ms] = (ts_ms, float(item[1]), float(item[2]), float(item[3]), float(item[4]))
        pages += 1
        earliest_ts = min(int(item[0]) for item in data)
        continuation = result.get("continuation")
        if continuation is not None and int(continuation) < cur_end:
            cur_end = int(continuation)
        elif earliest_ts > cur_start:
            cur_end = cur_start
        else:
            cur_end = earliest_ts - 3_600_000
        time.sleep(0.12)
    print(f"Deribit ETH DVOL pages={pages}, rows={len(rows_by_ts):,}", flush=True)
    return [rows_by_ts[k] for k in sorted(rows_by_ts)]


def main() -> None:
    t0 = time.time()
    now_utc = datetime.now(UTC)
    months = _iter_months(START_UTC, now_utc)
    daily_dates: list[str] = []
    d = datetime(now_utc.year, now_utc.month, 1, tzinfo=UTC).date()
    while d < now_utc.date():
        daily_dates.append(d.isoformat())
        d += timedelta(days=1)

    start_ms = int(START_UTC.timestamp() * 1000)
    end_ms_1h = (int(now_utc.timestamp() * 1000) // 3_600_000) * 3_600_000 - 1

    with closing(_open_db(OUT_DB)) as db:
        # 1. Fetch 1h klines
        paths_1h = [f"monthly/klines/{SYMBOL}/1h/{SYMBOL}-1h-{m}" for m in months]
        paths_1h += [f"daily/klines/{SYMBOL}/1h/{SYMBOL}-1h-{day}" for day in daily_dates]
        print(f"Downloading 1h archives ({len(months)} months + {len(daily_dates)} days)...", flush=True)
        with ThreadPoolExecutor(max_workers=8) as pool:
            for _, rows in pool.map(_download_1h_zip, paths_1h):
                if rows:
                    with db:
                        db.executemany("INSERT OR REPLACE INTO klines_1h VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
        mx1h = db.execute("SELECT MAX(open_time_ms) FROM klines_1h").fetchone()[0]
        tail_1h = max(start_ms, (mx1h + 3_600_000) if mx1h else start_ms)
        if tail_1h <= end_ms_1h:
            rest_1h = _fetch_rest_range("1h", tail_1h, end_ms_1h)
            if rest_1h:
                with db:
                    db.executemany(
                        "INSERT OR REPLACE INTO klines_1h VALUES (?, ?, ?, ?, ?, ?, ?)",
                        [(r[0], r[1], r[2], r[3], r[4], r[5], r[6]) for r in rest_1h],
                    )
        cnt1h, mn1h, mx1h_f = db.execute("SELECT COUNT(*), MIN(open_time_ms), MAX(open_time_ms) FROM klines_1h").fetchone()
        exp1h = (mx1h_f - mn1h) // 3_600_000 + 1
        print(
            f"1h done: {cnt1h:,} / expected {exp1h:,} (gaps={exp1h - cnt1h}) | "
            f"{datetime.fromtimestamp(mn1h/1000, UTC):%Y-%m-%d %H:%M} ~ {datetime.fromtimestamp(mx1h_f/1000, UTC):%Y-%m-%d %H:%M}",
            flush=True,
        )

        # 2. Fetch 1m archives and aggregate hourly pulse metrics
        paths_1m = [f"monthly/klines/{SYMBOL}/1m/{SYMBOL}-1m-{m}" for m in months]
        paths_1m += [f"daily/klines/{SYMBOL}/1m/{SYMBOL}-1m-{day}" for day in daily_dates]
        print(f"Downloading & aggregating 1m archives ({len(paths_1m)} files)...", flush=True)
        done_files = 0
        with ThreadPoolExecutor(max_workers=8) as pool:
            for _, agg_rows in pool.map(_download_1m_zip_agg, paths_1m):
                done_files += 1
                if agg_rows:
                    with db:
                        db.executemany("INSERT OR REPLACE INTO pulse_1h VALUES (?, ?, ?, ?, ?, ?)", agg_rows)
                if done_files % 15 == 0 or done_files == len(paths_1m):
                    print(f"  1m progress: {done_files}/{len(paths_1m)} ({time.time() - t0:.1f}s)", flush=True)

        mxp = db.execute("SELECT MAX(open_time_ms) FROM pulse_1h").fetchone()[0]
        tail_1m = max(start_ms, (mxp + 3_600_000) if mxp else start_ms)
        if tail_1m <= end_ms_1h:
            rest_1m = _fetch_rest_range("1m", tail_1m, end_ms_1h)
            if rest_1m:
                agg_tail = _aggregate_1m_rows([(r[0], r[2], r[3], r[4], r[5]) for r in rest_1m])
                with db:
                    db.executemany("INSERT OR REPLACE INTO pulse_1h VALUES (?, ?, ?, ?, ?, ?)", agg_tail)

        cntp, mnp, mxp_f = db.execute("SELECT COUNT(*), MIN(open_time_ms), MAX(open_time_ms) FROM pulse_1h").fetchone()
        expp = (mxp_f - mnp) // 3_600_000 + 1
        print(f"pulse_1h done: {cntp:,} / expected {expp:,} (gaps={expp - cntp})", flush=True)

        # 3. Fetch Deribit ETH DVOL
        print("Fetching Deribit ETH 1h DVOL (2021-10 ~ now)...", flush=True)
        dvol_rows = fetch_deribit_eth_dvol(start_ms, end_ms_1h + 1)
        with db:
            db.executemany("INSERT OR REPLACE INTO dvol_1h VALUES (?, ?, ?, ?, ?)", dvol_rows)
        cntd, mnd, mxd = db.execute("SELECT COUNT(*), MIN(open_time_ms), MAX(open_time_ms) FROM dvol_1h").fetchone()
        print(
            f"dvol_1h done: {cntd:,} | {datetime.fromtimestamp(mnd/1000, UTC):%Y-%m-%d %H:%M} ~ "
            f"{datetime.fromtimestamp(mxd/1000, UTC):%Y-%m-%d %H:%M} | total elapsed {time.time() - t0:.1f}s",
            flush=True,
        )


if __name__ == "__main__":
    main()
