"""拉取 2024-11 至今多币种 Binance 永续资金费率 + 8h 永续/现货 K 线至本地 SQLite。

用法：
    uv run python research/fetch_funding_basis_data.py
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
OUT_DB = PROJECT_ROOT / "data" / "funding_basis_202412_2026.sqlite3"

SYMBOLS = [
    "BTCUSDT",
    "ETHUSDT",
    "SOLUSDT",
    "BNBUSDT",
    "DOGEUSDT",
    "XRPUSDT",
    "SUIUSDT",
    "AVAXUSDT",
    "LINKUSDT",
    "ZECUSDT",
]

START_UTC = datetime(2024, 11, 1, 0, 0, tzinfo=UTC)

FAPI_BASE = "https://fapi.binance.com"
SPOT_BASE = "https://api.binance.com"
TIMEOUT = 20
ATTEMPTS = 4


def open_db(path: Path = OUT_DB) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS funding_rates (
            symbol TEXT NOT NULL,
            funding_time_ms INTEGER NOT NULL,
            funding_rate REAL NOT NULL,
            mark_price REAL,
            PRIMARY KEY (symbol, funding_time_ms)
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS perp_klines_8h (
            symbol TEXT NOT NULL,
            open_time_ms INTEGER NOT NULL,
            close_time_ms INTEGER NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            volume_usdt REAL NOT NULL,
            PRIMARY KEY (symbol, open_time_ms)
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS spot_klines_8h (
            symbol TEXT NOT NULL,
            open_time_ms INTEGER NOT NULL,
            close_time_ms INTEGER NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            volume_usdt REAL NOT NULL,
            PRIMARY KEY (symbol, open_time_ms)
        )
        """
    )
    return db


def _get_json(session: requests.Session, url: str, params: dict) -> list:
    for attempt in range(ATTEMPTS):
        try:
            resp = session.get(url, params=params, timeout=TIMEOUT)
            if resp.status_code == 429:
                sleep(2 ** (attempt + 1))
                continue
            resp.raise_for_status()
            return resp.json()
        except requests.RequestException:
            if attempt + 1 == ATTEMPTS:
                raise
            sleep(1.5 * (attempt + 1))
    return []


def fetch_funding_rates(session: requests.Session, symbol: str, start_ms: int, end_ms: int) -> list[tuple]:
    rows: list[tuple] = []
    cur = start_ms
    while cur <= end_ms:
        data = _get_json(
            session,
            f"{FAPI_BASE}/fapi/v1/fundingRate",
            {"symbol": symbol, "startTime": cur, "endTime": end_ms, "limit": 1000},
        )
        if not data:
            break
        for item in data:
            t_ms = int(item["fundingTime"])
            rate = float(item["fundingRate"])
            mp_raw = item.get("markPrice")
            mp = float(mp_raw) if mp_raw not in (None, "") else None
            rows.append((symbol, t_ms, rate, mp))
        last_t = int(data[-1]["fundingTime"])
        if last_t < cur:
            break
        cur = last_t + 1
        if len(data) < 1000:
            break
    return rows


def fetch_klines_8h(
    session: requests.Session, base_url: str, endpoint: str, symbol: str, start_ms: int, end_ms: int, limit: int
) -> list[tuple]:
    rows: list[tuple] = []
    cur = start_ms
    step_ms = 8 * 3_600_000
    while cur <= end_ms:
        data = _get_json(
            session,
            f"{base_url}{endpoint}",
            {"symbol": symbol, "interval": "8h", "startTime": cur, "endTime": end_ms, "limit": limit},
        )
        if not data:
            break
        for k in data:
            rows.append(
                (
                    symbol,
                    int(k[0]),
                    int(k[6]),
                    float(k[1]),
                    float(k[2]),
                    float(k[3]),
                    float(k[4]),
                    float(k[7]),
                )
            )
        last_open = int(data[-1][0])
        if last_open < cur:
            break
        cur = last_open + step_ms
        if len(data) < limit:
            break
    return rows


def fetch_symbol_all(symbol: str, start_ms: int, end_ms: int) -> tuple[str, list[tuple], list[tuple], list[tuple]]:
    session = requests.Session()
    fr = fetch_funding_rates(session, symbol, start_ms, end_ms)
    perp = fetch_klines_8h(session, FAPI_BASE, "/fapi/v1/klines", symbol, start_ms, end_ms, limit=1500)
    spot = fetch_klines_8h(session, SPOT_BASE, "/api/v3/klines", symbol, start_ms, end_ms, limit=1000)
    return symbol, fr, perp, spot


def main() -> None:
    now_utc = datetime.now(UTC)
    start_ms = int(START_UTC.timestamp() * 1000)
    end_ms = int(now_utc.timestamp() * 1000)
    print(f"拉取区间: {START_UTC.isoformat()} -> {now_utc.isoformat()} ({len(SYMBOLS)} 币种)", flush=True)

    with closing(open_db(OUT_DB)) as db:
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = {pool.submit(fetch_symbol_all, sym, start_ms, end_ms): sym for sym in SYMBOLS}
            for fut in as_completed(futures):
                sym = futures[fut]
                try:
                    _, fr, perp, spot = fut.result()
                except Exception as exc:
                    print(f"[FAIL] {sym}: {exc}", flush=True)
                    raise
                with db:
                    db.executemany(
                        "INSERT OR REPLACE INTO funding_rates VALUES (?, ?, ?, ?)",
                        fr,
                    )
                    db.executemany(
                        "INSERT OR REPLACE INTO perp_klines_8h VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        perp,
                    )
                    db.executemany(
                        "INSERT OR REPLACE INTO spot_klines_8h VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        spot,
                    )
                print(
                    f"[OK] {sym:<8} funding={len(fr):4d}  perp_8h={len(perp):4d}  spot_8h={len(spot):4d}",
                    flush=True,
                )

    print(f"全部完成，已写入 {OUT_DB}", flush=True)


if __name__ == "__main__":
    main()
