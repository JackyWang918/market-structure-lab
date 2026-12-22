"""全市场扫描 Binance U 本位永续合约极端资金费率事件（2026-04 ~ 2026-11，8 个完整月），
全部走 data.binance.vision 官方静态归档（零限频、无幸存者偏差），并拉取极端事件（|fr| >= 0.50%）周边 1m K 线。

用法：
    uv run python research/scan_extreme_funding.py
"""

from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
import csv
from datetime import UTC, datetime, timedelta
from io import BytesIO, TextIOWrapper
from pathlib import Path
import sqlite3
import threading
import xml.etree.ElementTree as ET
from zipfile import ZipFile

import requests

PROJECT_ROOT = Path(__file__).resolve().parents[2]
OUT_DB = PROJECT_ROOT / "data" / "extreme_funding_2026.sqlite3"
ARCHIVE = "https://data.binance.vision/data/futures/um"
S3_LIST_URL = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"

MONTHS = [
    "2026-04",
    "2026-05",
    "2026-06",
    "2026-07",
    "2026-08",
    "2026-09",
    "2026-10",
    "2026-11",
]

STORE_THRESH = 0.003   # 保存 |fr| >= 0.30%
KLINE_THRESH = 0.005   # 拉取 |fr| >= 0.50% 周边 1m K 线

_tls = threading.local()


def _session() -> requests.Session:
    s = getattr(_tls, "session", None)
    if s is None:
        s = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=32, pool_maxsize=32)
        s.mount("https://", adapter)
        _tls.session = s
    return s


def open_db(path: Path = OUT_DB) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS extreme_events (
            symbol TEXT NOT NULL,
            funding_time_ms INTEGER NOT NULL,
            funding_rate REAL NOT NULL,
            mark_price REAL,
            interval_h REAL,
            prev_funding_rate REAL,
            PRIMARY KEY (symbol, funding_time_ms)
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS klines_1m (
            symbol TEXT NOT NULL,
            open_time_ms INTEGER NOT NULL,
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
        CREATE TABLE IF NOT EXISTS scan_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    return db


def list_all_usdt_symbols() -> list[str]:
    symbols: list[str] = []
    marker = ""
    s = _session()
    while True:
        params = {"prefix": "data/futures/um/monthly/fundingRate/", "delimiter": "/"}
        if marker:
            params["marker"] = marker
        r = s.get(S3_LIST_URL, params=params, timeout=20)
        r.raise_for_status()
        root = ET.fromstring(r.text)
        ns = {"s3": "http://s3.amazonaws.com/doc/2006-03-01/"}
        prefixes = root.findall("s3:CommonPrefixes/s3:Prefix", ns)
        for p in prefixes:
            if not p.text:
                continue
            sym = p.text.rstrip("/").split("/")[-1]
            if sym.endswith("USDT"):
                symbols.append(sym)
        is_trunc = root.findtext("s3:IsTruncated", default="false", namespaces=ns)
        if is_trunc.lower() == "true" and prefixes:
            marker = prefixes[-1].text or ""
        else:
            break
    return sorted(set(symbols))


def _download_zip_csv(url: str) -> list[list[str]] | None:
    s = _session()
    for attempt in range(3):
        try:
            r = s.get(url, timeout=15)
            if r.status_code == 404:
                return None
            r.raise_for_status()
            with ZipFile(BytesIO(r.content)) as zf:
                name = zf.namelist()[0]
                with TextIOWrapper(zf.open(name), encoding="utf-8-sig", newline="") as f:
                    return list(csv.reader(f))
        except Exception:
            if attempt == 2:
                return None
    return None


def fetch_symbol_funding(sym: str) -> tuple[str, int, list[tuple]]:
    all_rows: list[tuple[int, float, float]] = []
    for ym in MONTHS:
        url = f"{ARCHIVE}/monthly/fundingRate/{sym}/{sym}-fundingRate-{ym}.zip"
        rows = _download_zip_csv(url)
        if not rows:
            continue
        for raw in rows:
            if not raw or raw[0] == "calc_time":
                continue
            try:
                t_ms = int(raw[0])
                iv_h = float(raw[1])
                fr = float(raw[2])
            except (ValueError, IndexError):
                continue
            all_rows.append((t_ms, iv_h, fr))

    if not all_rows:
        return sym, 0, []

    all_rows.sort(key=lambda x: x[0])
    extremes: list[tuple] = []
    prev_fr: float | None = None
    for t_ms, iv_h, fr in all_rows:
        if abs(fr) >= STORE_THRESH:
            extremes.append((sym, t_ms, fr, None, iv_h, prev_fr))
        prev_fr = fr
    return sym, len(all_rows), extremes


def step1_scan_funding(db: sqlite3.Connection) -> None:
    row = db.execute("SELECT value FROM scan_meta WHERE key='vision_scan_done'").fetchone()
    if row and row[0] == "1":
        cnt = db.execute("SELECT COUNT(*) FROM extreme_events").fetchone()[0]
        print(f"已检测到步骤 1 完成（{cnt} 条极端事件），跳过。", flush=True)
        return

    syms = list_all_usdt_symbols()
    print(f"步骤 1：发现 {len(syms)} 个 USDT 永续合约（含已下架），开始扫描 {MONTHS[0]} ~ {MONTHS[-1]} 资金费率...", flush=True)

    total_rows = 0
    all_extremes: list[tuple] = []
    done = 0
    with ThreadPoolExecutor(max_workers=24) as pool:
        futs = [pool.submit(fetch_symbol_funding, sym) for sym in syms]
        for fut in as_completed(futs):
            _, n_rows, exts = fut.result()
            total_rows += n_rows
            if exts:
                all_extremes.extend(exts)
            done += 1
            if done % 100 == 0 or done == len(syms):
                print(f"  扫描进度: {done}/{len(syms)} 币种 | 累计极端事件: {len(all_extremes)}", flush=True)

    with db:
        db.execute("DELETE FROM extreme_events")
        db.executemany(
            "INSERT OR REPLACE INTO extreme_events VALUES (?, ?, ?, ?, ?, ?)",
            all_extremes,
        )
        db.execute("INSERT OR REPLACE INTO scan_meta VALUES ('vision_scan_done', '1')")
        db.execute("INSERT OR REPLACE INTO scan_meta VALUES ('total_scanned', ?)", (str(total_rows),))

    neg50 = sum(1 for r in all_extremes if r[2] <= -KLINE_THRESH)
    pos50 = sum(1 for r in all_extremes if r[2] >= KLINE_THRESH)
    sym_cnt = len({r[0] for r in all_extremes if abs(r[2]) >= KLINE_THRESH})
    print(
        f"步骤 1 完成：共扫描 {total_rows:,} 条全市场费率；|fr|>=0.30% 共 {len(all_extremes)} 条；"
        f"其中 <=-0.50% 有 {neg50} 条，>=+0.50% 有 {pos50} 条（涉及 {sym_cnt} 个币种）。",
        flush=True,
    )


def fetch_daily_1m(sym: str, day_str: str, keep_ranges: list[tuple[int, int]]) -> list[tuple]:
    url = f"{ARCHIVE}/daily/klines/{sym}/1m/{sym}-1m-{day_str}.zip"
    rows = _download_zip_csv(url)
    if not rows:
        return []
    out: list[tuple] = []
    for raw in rows:
        if not raw or raw[0] == "open_time":
            continue
        try:
            t_ms = int(raw[0])
        except ValueError:
            continue
        if any(a <= t_ms <= b for a, b in keep_ranges):
            out.append((sym, t_ms, float(raw[1]), float(raw[2]), float(raw[3]), float(raw[4]), float(raw[7])))
    return out


def step2_fetch_klines(db: sqlite3.Connection) -> None:
    row = db.execute("SELECT value FROM scan_meta WHERE key='vision_klines_done'").fetchone()
    if row and row[0] == "1":
        cnt = db.execute("SELECT COUNT(*) FROM klines_1m").fetchone()[0]
        print(f"已检测到步骤 2 完成（{cnt:,} 根 1m K 线），跳过。", flush=True)
        return

    ev_rows = db.execute(
        "SELECT symbol, funding_time_ms FROM extreme_events WHERE ABS(funding_rate) >= ?",
        (KLINE_THRESH,),
    ).fetchall()

    # Map (sym, day_str) -> list of [s0, s1] ranges to retain
    day_tasks: dict[tuple[str, str], list[tuple[int, int]]] = defaultdict(list)
    for sym, t_ms in ev_rows:
        t_min = ((t_ms + 30_000) // 60_000) * 60_000
        s0 = t_min - 35 * 60_000
        s1 = t_min + 20 * 60_000
        d0 = datetime.fromtimestamp(s0 / 1000, tz=UTC).date()
        d1 = datetime.fromtimestamp(s1 / 1000, tz=UTC).date()
        day_tasks[(sym, d0.isoformat())].append((s0, s1))
        if d1 != d0:
            day_tasks[(sym, d1.isoformat())].append((s0, s1))

    print(f"步骤 2：共需拉取 {len(day_tasks)} 个 (币种×日期) 1m K 线归档...", flush=True)
    done = 0
    total_bars = 0
    batch: list[tuple] = []

    with ThreadPoolExecutor(max_workers=24) as pool:
        futs = [pool.submit(fetch_daily_1m, sym, day_str, rngs) for (sym, day_str), rngs in day_tasks.items()]
        for fut in as_completed(futs):
            krows = fut.result()
            if krows:
                batch.extend(krows)
                total_bars += len(krows)
            done += 1
            if len(batch) >= 20_000 or done == len(day_tasks):
                with db:
                    db.executemany("INSERT OR REPLACE INTO klines_1m VALUES (?, ?, ?, ?, ?, ?, ?)", batch)
                batch.clear()
            if done % 100 == 0 or done == len(day_tasks):
                print(f"  K 线进度: {done}/{len(day_tasks)} 文件（累计保留 {total_bars:,} 根 1m）", flush=True)

    with db:
        db.execute("INSERT OR REPLACE INTO scan_meta VALUES ('vision_klines_done', '1')")
    print(f"全部完成！数据已写入 {OUT_DB}", flush=True)


def main() -> None:
    with closing(open_db(OUT_DB)) as db:
        step1_scan_funding(db)
        step2_fetch_klines(db)


if __name__ == "__main__":
    main()
