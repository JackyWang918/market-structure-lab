"""Fetch 5-year (2021-10 ~ 2026-12) BTCUSDT & SOLUSDT 1h klines, hourly 1m-pulse aggregates, and Deribit BTC DVOL.

Saves compact SQLite database to data/BTC_SOL_5y_dvol_audit.sqlite3 (ignored by Git).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3
import sys
import time
import urllib.request

import requests

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from zec_replay.config import BINANCE_URL, REQUEST_ATTEMPTS, REQUEST_TIMEOUT
from zec_replay.klines_2026 import INTERVAL_MS, _download_zip_rows, _parse_kline_row

OUT_DB = PROJECT_ROOT / "data" / "BTC_SOL_5y_dvol_audit.sqlite3"
SYMBOLS = ("BTCUSDT", "SOLUSDT")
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
            symbol TEXT NOT NULL,
            open_time_ms INTEGER NOT NULL,
            close_time_ms INTEGER NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            volume REAL NOT NULL,
            PRIMARY KEY (symbol, open_time_ms)
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS pulse_1h (
            symbol TEXT NOT NULL,
            open_time_ms INTEGER NOT NULL,
            bar_count INTEGER NOT NULL,
            max_up_body REAL NOT NULL,
            max_down_body REAL NOT NULL,
            max_range REAL NOT NULL,
            pulse_count INTEGER NOT NULL,
            PRIMARY KEY (symbol, open_time_ms)
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS dvol_1h (
            currency TEXT NOT NULL,
            open_time_ms INTEGER NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            PRIMARY KEY (currency, open_time_ms)
        )
        """
    )
    return db


def _fetch_rest_symbol(symbol: str, interval: str, start_ms: int, end_ms: int) -> list[tuple]:
    step_ms = INTERVAL_MS[interval]
    rows: list[tuple] = []
    cur = start_ms
    session = requests.Session()
    while cur <= end_ms:
        batch = None
        for attempt in range(REQUEST_ATTEMPTS):
            try:
                resp = session.get(
                    f"{BINANCE_URL}/fapi/v1/klines",
                    params={"symbol": symbol, "interval": interval, "startTime": cur, "endTime": end_ms, "limit": 1500},
                    timeout=REQUEST_TIMEOUT,
                )
                resp.raise_for_status()
                batch = resp.json()
                break
            except requests.RequestException:
                if attempt + 1 == REQUEST_ATTEMPTS:
                    raise
                time.sleep(2**attempt)
        if not batch:
            break
        for raw in batch:
            rows.append(_parse_kline_row(raw))
        next_cur = int(batch[-1][0]) + step_ms
        if next_cur <= cur:
            break
        cur = next_cur
    return rows


def _aggregate_1m_rows(symbol: str, rows: list[tuple]) -> list[tuple]:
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
    return [(symbol, hr, st[0], st[1], st[2], st[3], st[4]) for hr, st in sorted(acc.items())]


def _download_1h_zip(args: tuple[str, str]) -> tuple[str, list[tuple]]:
    symbol, path = args
    raw_rows = _download_zip_rows(path)
    if not raw_rows:
        return path, []
    out = []
    for raw in raw_rows:
        if not raw or raw[0] == "open_time":
            continue
        r = _parse_kline_row(raw)
        out.append((symbol, r[0], r[1], r[2], r[3], r[4], r[5], r[6]))
    return path, out


def _download_1m_zip_agg(args: tuple[str, str]) -> tuple[str, list[tuple]]:
    symbol, path = args
    raw_rows = _download_zip_rows(path)
    if not raw_rows:
        return path, []
    parsed: list[tuple] = []
    for raw in raw_rows:
        if not raw or raw[0] == "open_time":
            continue
        parsed.append((int(raw[0]), float(raw[1]), float(raw[2]), float(raw[3]), float(raw[4])))
    return path, _aggregate_1m_rows(symbol, parsed)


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
        return urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener()


def fetch_deribit_dvol(currency: str, start_ms: int, end_ms: int) -> list[tuple[str, int, float, float, float, float]]:
    opener = _get_opener()
    chunk_ms = 1000 * 3_600_000
    rows_by_ts: dict[int, tuple[str, int, float, float, float, float]] = {}
    cur_end = end_ms
    while cur_end > start_ms:
        cur_start = max(start_ms, cur_end - chunk_ms)
        url = (
            "https://www.deribit.com/api/v2/public/get_volatility_index_data"
            f"?currency={currency}&start_timestamp={cur_start}&end_timestamp={cur_end}&resolution=3600"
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
            raise RuntimeError(f"Deribit {currency} DVOL fetch failed: {last_err}")

        result = payload.get("result", {})
        data = result.get("data", [])
        if not data:
            cur_end = cur_start
            continue
        for item in data:
            ts_ms = int(item[0])
            if start_ms <= ts_ms <= end_ms:
                rows_by_ts[ts_ms] = (currency, ts_ms, float(item[1]), float(item[2]), float(item[3]), float(item[4]))
        earliest_ts = min(int(item[0]) for item in data)
        continuation = result.get("continuation")
        if continuation is not None and int(continuation) < cur_end:
            cur_end = int(continuation)
        elif earliest_ts > cur_start:
            cur_end = cur_start
        else:
            cur_end = earliest_ts - 3_600_000
        time.sleep(0.12)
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
        for sym in SYMBOLS:
            paths_1h = [(sym, f"monthly/klines/{sym}/1h/{sym}-1h-{m}") for m in months]
            paths_1h += [(sym, f"daily/klines/{sym}/1h/{sym}-1h-{day}") for day in daily_dates]
            print(f"[{sym}] Downloading 1h ({len(paths_1h)} files)...", flush=True)
            with ThreadPoolExecutor(max_workers=10) as pool:
                for _, rows in pool.map(_download_1h_zip, paths_1h):
                    if rows:
                        with db:
                            db.executemany("INSERT OR REPLACE INTO klines_1h VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
            mx1h = db.execute("SELECT MAX(open_time_ms) FROM klines_1h WHERE symbol=?", (sym,)).fetchone()[0]
            tail_1h = max(start_ms, (mx1h + 3_600_000) if mx1h else start_ms)
            if tail_1h <= end_ms_1h:
                rest_1h = _fetch_rest_symbol(sym, "1h", tail_1h, end_ms_1h)
                if rest_1h:
                    with db:
                        db.executemany(
                            "INSERT OR REPLACE INTO klines_1h VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            [(sym, r[0], r[1], r[2], r[3], r[4], r[5], r[6]) for r in rest_1h],
                        )
            cnt1h, mn1h, mx1h_f = db.execute(
                "SELECT COUNT(*), MIN(open_time_ms), MAX(open_time_ms) FROM klines_1h WHERE symbol=?", (sym,)
            ).fetchone()
            exp1h = (mx1h_f - mn1h) // 3_600_000 + 1
            print(f"[{sym}] 1h done: {cnt1h:,} / {exp1h:,} (gaps={exp1h - cnt1h})", flush=True)

            paths_1m = [(sym, f"monthly/klines/{sym}/1m/{sym}-1m-{m}") for m in months]
            paths_1m += [(sym, f"daily/klines/{sym}/1m/{sym}-1m-{day}") for day in daily_dates]
            print(f"[{sym}] Downloading & aggregating 1m ({len(paths_1m)} files)...", flush=True)
            with ThreadPoolExecutor(max_workers=10) as pool:
                for _, agg_rows in pool.map(_download_1m_zip_agg, paths_1m):
                    if agg_rows:
                        with db:
                            db.executemany("INSERT OR REPLACE INTO pulse_1h VALUES (?, ?, ?, ?, ?, ?, ?)", agg_rows)
            mxp = db.execute("SELECT MAX(open_time_ms) FROM pulse_1h WHERE symbol=?", (sym,)).fetchone()[0]
            tail_1m = max(start_ms, (mxp + 3_600_000) if mxp else start_ms)
            if tail_1m <= end_ms_1h:
                rest_1m = _fetch_rest_symbol(sym, "1m", tail_1m, end_ms_1h)
                if rest_1m:
                    agg_tail = _aggregate_1m_rows(sym, [(r[0], r[2], r[3], r[4], r[5]) for r in rest_1m])
                    with db:
                        db.executemany("INSERT OR REPLACE INTO pulse_1h VALUES (?, ?, ?, ?, ?, ?, ?)", agg_tail)
            cntp, mnp, mxp_f = db.execute(
                "SELECT COUNT(*), MIN(open_time_ms), MAX(open_time_ms) FROM pulse_1h WHERE symbol=?", (sym,)
            ).fetchone()
            expp = (mxp_f - mnp) // 3_600_000 + 1
            print(f"[{sym}] pulse_1h done: {cntp:,} / {expp:,} (gaps={expp - cntp}) ({time.time() - t0:.1f}s)", flush=True)

        print("[BTC] Fetching Deribit BTC 1h DVOL (2021-10 ~ now)...", flush=True)
        dvol_rows = fetch_deribit_dvol("BTC", start_ms, end_ms_1h + 1)
        with db:
            db.executemany("INSERT OR REPLACE INTO dvol_1h VALUES (?, ?, ?, ?, ?, ?)", dvol_rows)
        cntd = db.execute("SELECT COUNT(*) FROM dvol_1h WHERE currency='BTC'").fetchone()[0]
        print(f"[BTC] dvol_1h done: {cntd:,} | total elapsed {time.time() - t0:.1f}s", flush=True)


if __name__ == "__main__":
    main()
