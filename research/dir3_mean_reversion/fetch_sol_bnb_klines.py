"""通过 Binance Futures REST 接口拉取 2024-11 至今 SOLUSDT 与 BNBUSDT 完整 1h 与 5m K 线至本地 SQLite。

用法：
    uv run python research/dir3_mean_reversion/fetch_sol_bnb_klines.py
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
import sqlite3
from time import sleep

import requests

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SYMBOLS = ["SOLUSDT", "BNBUSDT"]
START_UTC = datetime(2024, 11, 1, 0, 0, tzinfo=UTC)
FAPI_KLINES = "https://fapi.binance.com/fapi/v1/klines"
INTERVAL_MS = {"1h": 3_600_000, "5m": 300_000}


def open_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.execute("PRAGMA journal_mode=WAL")
    for interval in ("1h", "5m"):
        db.execute(
            f"""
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
            """
        )
    return db


def parse_row(raw: list) -> tuple:
    o, h, l, c = float(raw[1]), float(raw[2]), float(raw[3]), float(raw[4])
    vol = float(raw[5])
    vol_u = float(raw[7])
    buy = float(raw[9])
    buy_u = float(raw[10])
    return (
        int(raw[0]),
        int(raw[6]),
        o,
        h,
        l,
        c,
        vol,
        vol_u,
        buy,
        buy_u,
        max(0.0, vol - buy),
        max(0.0, vol_u - buy_u),
    )


def fetch_chunk(symbol: str, interval: str, start_ms: int, end_ms: int) -> list[tuple]:
    session = requests.Session()
    step_ms = INTERVAL_MS[interval]
    rows: list[tuple] = []
    cur = start_ms
    while cur <= end_ms:
        for attempt in range(5):
            try:
                resp = session.get(
                    FAPI_KLINES,
                    params={"symbol": symbol, "interval": interval, "startTime": cur, "endTime": end_ms, "limit": 1500},
                    timeout=20,
                )
                if resp.status_code == 429:
                    sleep(2 ** (attempt + 1))
                    continue
                resp.raise_for_status()
                batch = resp.json()
                break
            except requests.RequestException:
                if attempt == 4:
                    raise
                sleep(1.5 * (attempt + 1))
        if not batch:
            break
        for raw in batch:
            rows.append(parse_row(raw))
        last_open = int(batch[-1][0])
        if last_open < cur:
            break
        cur = last_open + step_ms
        if len(batch) < 1500:
            break
    return rows


def fetch_symbol(symbol: str) -> None:
    out_db = PROJECT_ROOT / "data" / f"{symbol}_202412_2026_klines.sqlite3"
    now_utc = datetime.now(UTC)
    start_ms = int(START_UTC.timestamp() * 1000)
    end_ms = int(now_utc.timestamp() * 1000)

    print(f"\n=== 拉取 {symbol} (1h + 5m) -> {out_db.name} ===", flush=True)
    with closing(open_db(out_db)) as db:
        for interval in ("1h", "5m"):
            # Split into 4 time chunks in parallel for fast download
            n_chunks = 1 if interval == "1h" else 4
            span = (end_ms - start_ms) // n_chunks
            ranges = [
                (start_ms + k * span, end_ms if k == n_chunks - 1 else start_ms + (k + 1) * span - 1)
                for k in range(n_chunks)
            ]
            all_rows: list[tuple] = []
            with ThreadPoolExecutor(max_workers=n_chunks) as pool:
                futs = [pool.submit(fetch_chunk, symbol, interval, r0, r1) for r0, r1 in ranges]
                for fut in as_completed(futs):
                    all_rows.extend(fut.result())

            with db:
                db.executemany(
                    f"INSERT OR REPLACE INTO klines_{interval} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    all_rows,
                )
            cnt, mn, mx = db.execute(
                f"SELECT COUNT(*), MIN(open_time_ms), MAX(open_time_ms) FROM klines_{interval}"
            ).fetchone()
            s0 = datetime.fromtimestamp(mn / 1000, tz=UTC).strftime("%Y-%m-%d %H:%M")
            s1 = datetime.fromtimestamp(mx / 1000, tz=UTC).strftime("%Y-%m-%d %H:%M")
            print(f"[OK] {symbol} klines_{interval}: {cnt:,} rows | {s0} -> {s1} UTC", flush=True)


def main() -> None:
    for sym in SYMBOLS:
        fetch_symbol(sym)


if __name__ == "__main__":
    main()
