"""Fetch 2-year hourly Deribit DVOL (30d Implied Volatility Index) for BTC and ETH.

Saves into data/deribit_dvol_202412_2026.sqlite3 (ignored by Git).
"""

from __future__ import annotations

import json
import sqlite3
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = Path("data/deribit_dvol_202412_2026.sqlite3")
START_MS = int(datetime(2024, 11, 1, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
END_MS = int(datetime(2026, 12, 22, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
RESOLUTION_SEC = 3600
CHUNK_MS = 1000 * RESOLUTION_SEC * 1000  # 1000 hours per request (Deribit max per page)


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


def fetch_currency_dvol(
    opener: urllib.request.OpenerDirector,
    currency: str,
    start_ms: int,
    end_ms: int,
) -> list[tuple[str, int, float, float, float, float]]:
    rows_by_ts: dict[int, tuple[str, int, float, float, float, float]] = {}
    cur_end = end_ms

    while cur_end > start_ms:
        cur_start = max(start_ms, cur_end - CHUNK_MS)
        url = (
            "https://www.deribit.com/api/v2/public/get_volatility_index_data"
            f"?currency={currency}&start_timestamp={cur_start}&end_timestamp={cur_end}"
            f"&resolution={RESOLUTION_SEC}"
        )
        last_err: Exception | None = None
        payload = None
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
            raise RuntimeError(f"Deribit fetch failed for {currency}: {last_err}")

        result = payload.get("result", {})
        data = result.get("data", [])
        if not data:
            cur_end = cur_start
            continue

        for item in data:
            ts_ms = int(item[0])
            rows_by_ts[ts_ms] = (
                currency,
                ts_ms,
                float(item[1]),
                float(item[2]),
                float(item[3]),
                float(item[4]),
            )

        continuation = result.get("continuation")
        earliest_ts = min(int(item[0]) for item in data)
        if continuation is not None and int(continuation) < cur_end:
            cur_end = int(continuation)
        elif earliest_ts > cur_start:
            cur_end = cur_start
        else:
            cur_end = earliest_ts - RESOLUTION_SEC * 1000
        time.sleep(0.15)

    return [rows_by_ts[k] for k in sorted(rows_by_ts)]


def main() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    opener = _get_opener()

    con = sqlite3.connect(DB_PATH)
    con.execute(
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

    for cur in ("BTC", "ETH"):
        print(f"Fetching Deribit DVOL 1h for {cur}...")
        rows = fetch_currency_dvol(opener, cur, START_MS, END_MS)
        con.executemany(
            """
            INSERT OR REPLACE INTO dvol_1h (currency, open_time_ms, open, high, low, close)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        con.commit()
        if rows:
            t0 = datetime.fromtimestamp(rows[0][1] / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
            t1 = datetime.fromtimestamp(rows[-1][1] / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
            # Check gaps
            ts_list = [r[1] for r in rows]
            gaps = sum(1 for a, b in zip(ts_list, ts_list[1:]) if b - a != 3600_000)
            print(f"  {cur}: {len(rows)} rows ({t0} ~ {t1} UTC), gaps={gaps}")

    con.close()
    print(f"Done -> {DB_PATH}")


if __name__ == "__main__":
    main()
