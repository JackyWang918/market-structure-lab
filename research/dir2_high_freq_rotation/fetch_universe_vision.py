"""通过 Binance Vision 官方公开归档（data.binance.vision）高速补齐 Top 50+ 永续合约 1h K 线与资金费率。

优势：走 CloudFront 静态归档，不消耗 fapi.binance.com 限频配额，并发极快。
覆盖范围：2024-11 ~ 2026-11 月度包 + 2026-12-01 ~ 2026-12-22 日度包（对齐至 2026-12-22）。

用法：
    uv run python research/dir2_high_freq_rotation/fetch_universe_vision.py
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
import csv
import io
from pathlib import Path
import sqlite3
import zipfile

import requests

PROJECT_ROOT = Path(__file__).resolve().parents[2]
OUT_DB = PROJECT_ROOT / "data" / "universe_top50_202412_2026.sqlite3"
VISION_BASE = "https://data.binance.vision/data/futures/um"

MONTHS = [
    "2024-11", "2024-12",
    "2025-01", "2025-02", "2025-03", "2025-04", "2025-05", "2025-06",
    "2025-07", "2025-08", "2025-09", "2025-10", "2025-11", "2025-12",
    "2026-01", "2026-02", "2026-03", "2026-04", "2026-05", "2026-06",
    "2026-07", "2026-08", "2026-09", "2026-10", "2026-11",
]
DEC_DAYS = [f"2026-12-{d:02d}" for d in range(1, 23)]


def _download_zip_rows(session: requests.Session, url: str) -> list[list[str]]:
    for _ in range(3):
        try:
            resp = session.get(url, timeout=15)
            if resp.status_code == 404:
                return []
            if resp.status_code != 200:
                continue
            with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
                name = zf.namelist()[0]
                with zf.open(name) as f:
                    text = io.TextIOWrapper(f, encoding="utf-8")
                    return [row for row in csv.reader(text) if row and row[0].isdigit()]
        except Exception:
            continue
    return []


def fetch_symbol_vision(symbol: str, need_1h: bool, need_fr: bool) -> tuple[str, list[tuple], list[tuple]]:
    session = requests.Session()
    k_rows: list[tuple] = []
    f_rows: list[tuple] = []

    if need_1h:
        for ym in MONTHS:
            url = f"{VISION_BASE}/monthly/klines/{symbol}/1h/{symbol}-1h-{ym}.zip"
            for r in _download_zip_rows(session, url):
                k_rows.append(
                    (
                        symbol,
                        int(r[0]),
                        int(r[6]),
                        float(r[1]),
                        float(r[2]),
                        float(r[3]),
                        float(r[4]),
                        float(r[5]),
                        float(r[7]),
                        int(r[8]),
                        float(r[9]),
                        float(r[10]),
                    )
                )
        for day in DEC_DAYS:
            url = f"{VISION_BASE}/daily/klines/{symbol}/1h/{symbol}-1h-{day}.zip"
            for r in _download_zip_rows(session, url):
                k_rows.append(
                    (
                        symbol,
                        int(r[0]),
                        int(r[6]),
                        float(r[1]),
                        float(r[2]),
                        float(r[3]),
                        float(r[4]),
                        float(r[5]),
                        float(r[7]),
                        int(r[8]),
                        float(r[9]),
                        float(r[10]),
                    )
                )

    if need_fr:
        for ym in MONTHS:
            url = f"{VISION_BASE}/monthly/fundingRate/{symbol}/{symbol}-fundingRate-{ym}.zip"
            for r in _download_zip_rows(session, url):
                # calc_time, funding_interval_hours, last_funding_rate
                f_rows.append((symbol, int(r[0]), float(r[2]), None))

    return symbol, k_rows, f_rows


def main() -> None:
    with closing(sqlite3.connect(OUT_DB, timeout=60)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")

        all_syms = [
            r[0]
            for r in db.execute("SELECT symbol FROM symbols ORDER BY quote_vol_24h DESC").fetchall()
            if r[0].isascii()  # 过滤非 ASCII 奇葩合约名
        ]
        cnt_1h = dict(db.execute("SELECT symbol, COUNT(*) FROM klines_1h GROUP BY symbol").fetchall())
        cnt_fr = dict(db.execute("SELECT symbol, COUNT(*) FROM funding_rates GROUP BY symbol").fetchall())

        tasks = []
        for sym in all_syms:
            need_1h = cnt_1h.get(sym, 0) < 16000
            need_fr = cnt_fr.get(sym, 0) < 1800
            if need_1h or need_fr:
                tasks.append((sym, need_1h, need_fr))

        print(f"共 {len(all_syms)} 币，需通过 Binance Vision 补齐 {len(tasks)} 币...", flush=True)

        done = 0
        with ThreadPoolExecutor(max_workers=10) as pool:
            futs = {pool.submit(fetch_symbol_vision, s, n1, nf): s for s, n1, nf in tasks}
            for fut in as_completed(futs):
                sym = futs[fut]
                done += 1
                try:
                    sym, k_rows, f_rows = fut.result()
                    if k_rows:
                        db.executemany(
                            """
                            INSERT OR IGNORE INTO klines_1h
                            (symbol, open_time_ms, close_time_ms, open, high, low, close,
                             volume, quote_volume, trades, taker_buy_volume, taker_buy_quote_volume)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            k_rows,
                        )
                    if f_rows:
                        db.executemany(
                            """
                            INSERT OR IGNORE INTO funding_rates
                            (symbol, funding_time_ms, funding_rate, mark_price)
                            VALUES (?, ?, ?, ?)
                            """,
                            f_rows,
                        )
                    db.commit()
                    if done % 5 == 0 or done == len(tasks):
                        print(f"   [{done}/{len(tasks)}] {sym}: +{len(k_rows)} 1h, +{len(f_rows)} funding", flush=True)
                except Exception as exc:
                    print(f"   [WARN] {sym}: {exc}", flush=True)

        c_sym = db.execute("SELECT COUNT(DISTINCT symbol) FROM klines_1h").fetchone()[0]
        c_full = db.execute(
            "SELECT COUNT(*) FROM (SELECT symbol FROM klines_1h GROUP BY symbol HAVING COUNT(*) >= 15000)"
        ).fetchone()[0]
        c_1h = db.execute("SELECT COUNT(*) FROM klines_1h").fetchone()[0]
        c_fr = db.execute("SELECT COUNT(*) FROM funding_rates").fetchone()[0]
        print(
            f"\n完成！库文件: {OUT_DB} ({OUT_DB.stat().st_size / 1e6:.1f} MB) | "
            f"总币种={c_sym} (满2年={c_full}), 1h={c_1h:,}, funding={c_fr:,}",
            flush=True,
        )


if __name__ == "__main__":
    main()
