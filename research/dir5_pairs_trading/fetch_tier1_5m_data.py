"""Fetch 2-year (2024-12 ~ 2026-12-24) 5m klines and funding rates for Tier 1 pairs via Binance Vision.

Tier 1 Pairs (9 symbols):
  - XRPUSDT / XLMUSDT
  - ARBUSDT / OPUSDT
  - SUIUSDT / APTUSDT
  - DOGEUSDT / 1000SHIBUSDT
  - DOGEUSDT / 1000PEPEUSDT

Saves SQLite database to data/pairs_tier1_5m_202412_202612.sqlite3 (ignored by Git).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
import csv
import io
from pathlib import Path
import sqlite3
import time
import zipfile

import requests

PROJECT_ROOT = Path(__file__).resolve().parents[2]
OUT_DB = PROJECT_ROOT / "data" / "pairs_tier1_5m_202412_202612.sqlite3"
VISION_BASE = "https://data.binance.vision/data/futures/um"

SYMBOLS = (
    "XRPUSDT",
    "XLMUSDT",
    "ARBUSDT",
    "OPUSDT",
    "SUIUSDT",
    "APTUSDT",
    "DOGEUSDT",
    "1000SHIBUSDT",
    "1000PEPEUSDT",
)

MONTHS = (
    "2024-12",
    "2025-01", "2025-02", "2025-03", "2025-04", "2025-05", "2025-06",
    "2025-07", "2025-08", "2025-09", "2025-10", "2025-11", "2025-12",
    "2026-01", "2026-02", "2026-03", "2026-04", "2026-05", "2026-06",
    "2026-07", "2026-08", "2026-09", "2026-10", "2026-11",
)
DEC_DAYS = tuple(f"2026-12-{d:02d}" for d in range(1, 25))


def _download_zip_rows(session: requests.Session, url: str) -> list[list[str]]:
    for attempt in range(3):
        try:
            resp = session.get(url, timeout=20)
            if resp.status_code == 404:
                return []
            if resp.status_code != 200:
                time.sleep(0.5 * (attempt + 1))
                continue
            with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
                name = zf.namelist()[0]
                with zf.open(name) as f:
                    text = io.TextIOWrapper(f, encoding="utf-8")
                    return [row for row in csv.reader(text) if row and row[0].isdigit()]
        except Exception:
            time.sleep(0.5 * (attempt + 1))
    return []


def _fetch_one_url(task: tuple[str, str, str]) -> tuple[str, str, list[tuple]]:
    kind, symbol, url = task
    session = requests.Session()
    raw = _download_zip_rows(session, url)
    if kind == "kline":
        rows = [
            (
                symbol,
                int(r[0]),
                float(r[1]),
                float(r[2]),
                float(r[3]),
                float(r[4]),
                float(r[7]),  # quote_volume
            )
            for r in raw
        ]
    else:
        rows = [
            (
                symbol,
                int(r[0]),
                float(r[2]),
            )
            for r in raw
        ]
    return kind, symbol, rows


def _init_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=60)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS klines_5m (
            symbol TEXT NOT NULL,
            open_time_ms INTEGER NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            quote_vol REAL NOT NULL,
            PRIMARY KEY (symbol, open_time_ms)
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS funding_rates (
            symbol TEXT NOT NULL,
            calc_time_ms INTEGER NOT NULL,
            funding_rate REAL NOT NULL,
            PRIMARY KEY (symbol, calc_time_ms)
        )
        """
    )
    return db


def main() -> None:
    t0 = time.time()
    tasks: list[tuple[str, str, str]] = []
    for sym in SYMBOLS:
        for ym in MONTHS:
            tasks.append(("kline", sym, f"{VISION_BASE}/monthly/klines/{sym}/5m/{sym}-5m-{ym}.zip"))
            tasks.append(("fr", sym, f"{VISION_BASE}/monthly/fundingRate/{sym}/{sym}-fundingRate-{ym}.zip"))
        for day in DEC_DAYS:
            tasks.append(("kline", sym, f"{VISION_BASE}/daily/klines/{sym}/5m/{sym}-5m-{day}.zip"))

    print(f"Downloading {len(tasks)} Binance Vision archives for {len(SYMBOLS)} symbols...")
    k_total = 0
    f_total = 0
    with closing(_init_db(OUT_DB)) as db:
        with ThreadPoolExecutor(max_workers=16) as pool:
            futs = [pool.submit(_fetch_one_url, t) for t in tasks]
            done = 0
            for fut in as_completed(futs):
                kind, sym, rows = fut.result()
                done += 1
                if rows:
                    if kind == "kline":
                        db.executemany(
                            "INSERT OR REPLACE INTO klines_5m VALUES (?, ?, ?, ?, ?, ?, ?)",
                            rows,
                        )
                        k_total += len(rows)
                    else:
                        db.executemany(
                            "INSERT OR REPLACE INTO funding_rates VALUES (?, ?, ?)",
                            rows,
                        )
                        f_total += len(rows)
                if done % 100 == 0 or done == len(tasks):
                    db.commit()
                    print(f"  progress {done}/{len(tasks)} | klines={k_total:,} fr={f_total:,} ({time.time()-t0:.1f}s)")

        print("\n=== DB SUMMARY ===")
        for sym in SYMBOLS:
            k_cnt, k_min, k_max = db.execute(
                "SELECT COUNT(*), MIN(open_time_ms), MAX(open_time_ms) FROM klines_5m WHERE symbol=?",
                (sym,),
            ).fetchone()
            f_cnt = db.execute(
                "SELECT COUNT(*) FROM funding_rates WHERE symbol=?",
                (sym,),
            ).fetchone()[0]
            print(f"  {sym:13s}: 5m_bars={k_cnt:7,d} | fr={f_cnt:5,d} | min_ms={k_min} max_ms={k_max}")


if __name__ == "__main__":
    main()
