"""Fetch 2-year (2024-12 ~ 2026-12-24) 5m klines and funding rates for Tier 2 pairs via Binance Vision.

Tier 2 Pairs (10 new symbols + SUIUSDT from Tier 1 DB):
  - ETHUSDT / LDOUSDT      (ETH Staking)
  - AAVEUSDT / UNIUSDT     (ETH DeFi)
  - ETHUSDT / SOLUSDT      (Major L1)
  - BTCUSDT / ETHUSDT      (Big 2 Majors)
  - SOLUSDT / SUIUSDT      (Next-Gen L1)
  - AVAXUSDT / NEARUSDT    (Alt L1)
  - WIFUSDT / 1000BONKUSDT (Solana Meme)

Saves SQLite database to data/pairs_tier2_5m_202412_202612.sqlite3 (ignored by Git).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from pathlib import Path
import time

from fetch_tier1_5m_data import (
    DEC_DAYS,
    MONTHS,
    PROJECT_ROOT,
    VISION_BASE,
    _fetch_one_url,
    _init_db,
)

OUT_DB = PROJECT_ROOT / "data" / "pairs_tier2_5m_202412_202612.sqlite3"

SYMBOLS = (
    "BTCUSDT",
    "ETHUSDT",
    "SOLUSDT",
    "LDOUSDT",
    "AAVEUSDT",
    "UNIUSDT",
    "AVAXUSDT",
    "NEARUSDT",
    "WIFUSDT",
    "1000BONKUSDT",
)


def main() -> None:
    t0 = time.time()
    tasks: list[tuple[str, str, str]] = []
    for sym in SYMBOLS:
        for ym in MONTHS:
            tasks.append(("kline", sym, f"{VISION_BASE}/monthly/klines/{sym}/5m/{sym}-5m-{ym}.zip"))
            tasks.append(("fr", sym, f"{VISION_BASE}/monthly/fundingRate/{sym}/{sym}-fundingRate-{ym}.zip"))
        for day in DEC_DAYS:
            tasks.append(("kline", sym, f"{VISION_BASE}/daily/klines/{sym}/5m/{sym}-5m-{day}.zip"))

    print(f"Downloading {len(tasks)} Binance Vision archives for {len(SYMBOLS)} Tier 2 symbols...")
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

        print("\n=== TIER 2 DB SUMMARY ===")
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
