"""通过 Binance Vision 高速补齐 2021-11 ~ 2024-10（36 个月）历史 1h K 线与资金费率，用于多币种 5 年纯样本外（2022-01 ~ 2024-11）审计。

输出独立库：data/universe_oos_202111_202410.sqlite3（不改动现有 2 年库，合并加载即可组成 5 年全量面板）。
严格遵守 Point-in-Time：未上市的月份 Binance Vision 返回 404 自动跳过，天然还原历史上市时间。

用法：
    uv run python research/dir2_high_freq_rotation/fetch_universe_5y_oos.py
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
CUR_2Y_DB = PROJECT_ROOT / "data" / "universe_top50_202412_2026.sqlite3"
OUT_DB = PROJECT_ROOT / "data" / "universe_oos_202111_202410.sqlite3"
VISION_BASE = "https://data.binance.vision/data/futures/um"

# 补充 2021~2024 曾位列高流动性的历史主流永续（防幸存者偏差）
EXTRA_2022_HIST_SYMBOLS = [
    "MATICUSDT", "FTMUSDT", "GMTUSDT", "APEUSDT", "EOSUSDT",
    "THETAUSDT", "AXSUSDT", "MANAUSDT", "CHZUSDT", "ALGOUSDT",
    "ICPUSDT", "VETUSDT", "GRTUSDT", "SNXUSDT", "COMPUSDT",
    "MKRUSDT", "SUSHIUSDT", "1INCHUSDT", "ENJUSDT", "KAVAUSDT",
    "DYDXUSDT", "EGLDUSDT", "FLOWUSDT", "ROSEUSDT", "IMXUSDT",
    "BLURUSDT", "CFXUSDT", "MASKUSDT", "ENSUSDT", "ARUSDT",
]

MONTHS = (
    [f"2021-{m:02d}" for m in (11, 12)]
    + [f"2022-{m:02d}" for m in range(1, 13)]
    + [f"2023-{m:02d}" for m in range(1, 13)]
    + [f"2024-{m:02d}" for m in range(1, 11)]
)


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


def init_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=60)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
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
            quote_volume REAL NOT NULL,
            trades INTEGER NOT NULL,
            taker_buy_volume REAL NOT NULL,
            taker_buy_quote_volume REAL NOT NULL,
            PRIMARY KEY (symbol, open_time_ms)
        )
        """
    )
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
    db.execute("CREATE INDEX IF NOT EXISTS idx_k1h_time ON klines_1h (open_time_ms)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_fr_time ON funding_rates (funding_time_ms)")
    return db


def fetch_symbol(symbol: str) -> tuple[str, list[tuple], list[tuple]]:
    session = requests.Session()
    k_rows: list[tuple] = []
    f_rows: list[tuple] = []

    # 先倒序探最后一个月 2024-10，若连 2024-10 都没有（2025+ 才上市的新币），直接跳过省时间
    probe = _download_zip_rows(
        session, f"{VISION_BASE}/monthly/klines/{symbol}/1h/{symbol}-1h-2024-10.zip"
    )
    if not probe:
        # 也试一下 2023-06（防 MATIC/FTM 在 2024-09 改名下架）
        probe2 = _download_zip_rows(
            session, f"{VISION_BASE}/monthly/klines/{symbol}/1h/{symbol}-1h-2023-06.zip"
        )
        if not probe2:
            return symbol, [], []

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
        # Funding rate (Binance Vision fundingRate archive starts from 2024-01 for many pairs; skip 404 cleanly)
        furl = f"{VISION_BASE}/monthly/fundingRate/{symbol}/{symbol}-fundingRate-{ym}.zip"
        for r in _download_zip_rows(session, furl):
            f_rows.append((symbol, int(r[0]), float(r[2]), None))

    return symbol, k_rows, f_rows


def main() -> None:
    syms_set: set[str] = set(EXTRA_2022_HIST_SYMBOLS)
    if CUR_2Y_DB.is_file():
        with closing(sqlite3.connect(CUR_2Y_DB, timeout=30)) as db2:
            for (s,) in db2.execute("SELECT symbol FROM symbols").fetchall():
                if s.isascii():
                    syms_set.add(s)
    all_syms = sorted(syms_set)

    with closing(init_db(OUT_DB)) as db:
        done_syms = {
            r[0]
            for r in db.execute(
                "SELECT symbol FROM klines_1h GROUP BY symbol HAVING COUNT(*) >= 700"
            ).fetchall()
        }
        todo = [s for s in all_syms if s not in done_syms]
        print(f"候选 {len(all_syms)} 币，本次需拉取 2021-11~2024-10 数据：{len(todo)} 币...", flush=True)

        done = 0
        with ThreadPoolExecutor(max_workers=12) as pool:
            futs = {pool.submit(fetch_symbol, s): s for s in todo}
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
                    if done % 10 == 0 or done == len(todo):
                        print(f"   [{done}/{len(todo)}] {sym}: +{len(k_rows)} 1h, +{len(f_rows)} fr", flush=True)
                except Exception as exc:
                    print(f"   [WARN] {sym}: {exc}", flush=True)

        c_sym = db.execute("SELECT COUNT(DISTINCT symbol) FROM klines_1h").fetchone()[0]
        c_1h = db.execute("SELECT COUNT(*) FROM klines_1h").fetchone()[0]
        c_fr = db.execute("SELECT COUNT(*) FROM funding_rates").fetchone()[0]
        print(
            f"\n完成！{OUT_DB} ({OUT_DB.stat().st_size / 1e6:.1f} MB) | 有效历史币种={c_sym}, 1h={c_1h:,}, fr={c_fr:,}",
            flush=True,
        )


if __name__ == "__main__":
    main()
