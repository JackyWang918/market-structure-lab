"""拉取 Binance USDⓈ-M 永续合约 Top 50+ 候选币池两年完整 1h K 线（含主动买盘）与历史资金费率。

时间范围：2024-11-01 00:00 UTC ~ 至今（含 30 天预热期，对齐 2024-12-01 起的 2 年回测基准）
输出库：data/universe_top50_202412_2026.sqlite3（不入 Git）

用法：
    uv run python research/dir2_high_freq_rotation/fetch_universe_data.py
    uv run python research/dir2_high_freq_rotation/fetch_universe_data.py --include-15m --top-15m 25
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
import sqlite3
from time import sleep

import requests

PROJECT_ROOT = Path(__file__).resolve().parents[2]
OUT_DB = PROJECT_ROOT / "data" / "universe_top50_202412_2026.sqlite3"

START_UTC = datetime(2024, 11, 1, 0, 0, tzinfo=UTC)
FAPI_BASE = "https://fapi.binance.com"
TIMEOUT = 20
ATTEMPTS = 5

EXCLUDE_SYMBOLS = {
    "USDCUSDT",
    "USDEUSDT",
    "FDUSDUSDT",
    "TUSDUSDT",
    "BUSDUSDT",
    "DAIUSDT",
    "EURUSDT",
    "XAUUSDT",
    "PAXGUSDT",
    "XAGUSDT",
    "BTCDOMUSDT",
    "DEFIUSDT",
}

# 2024~2026 常见高流动性主流/山寨永续核心池（防止仅按今日成交额遗漏历史活跃主流）
CORE_HISTORICAL_SYMBOLS = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT",
    "DOGEUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT", "SUIUSDT",
    "TONUSDT", "TRXUSDT", "DOTUSDT", "LTCUSDT", "BCHUSDT",
    "NEARUSDT", "APTUSDT", "OPUSDT", "ARBUSDT", "ATOMUSDT",
    "FILUSDT", "INJUSDT", "AAVEUSDT", "UNIUSDT", "ETCUSDT",
    "WIFUSDT", "1000PEPEUSDT", "1000SHIBUSDT", "1000BONKUSDT", "FETUSDT",
    "RENDERUSDT", "TIAUSDT", "SEIUSDT", "TAOUSDT", "WLDUSDT",
    "CRVUSDT", "LDOUSDT", "DYDXUSDT", "RUNEUSDT", "STXUSDT",
    "ZECUSDT", "HBARUSDT", "XLMUSDT", "ENAUSDT", "PENDLEUSDT",
    "JUPUSDT", "ONDOUSDT", "ORDIUSDT", "GALAUSDT", "SANDUSDT",
]


def _get_json(session: requests.Session, url: str, params: dict | None = None):
    for attempt in range(ATTEMPTS):
        try:
            resp = session.get(url, params=params, timeout=TIMEOUT)
            if resp.status_code in (429, 418):
                ra = resp.headers.get("Retry-After")
                wait_s = int(ra) + 2 if (ra and ra.isdigit()) else min(90, 15 * (attempt + 1))
                print(f"   [HTTP {resp.status_code}] 等待 {wait_s}s 后重试...", flush=True)
                sleep(wait_s)
                continue
            resp.raise_for_status()
            sleep(0.35)
            return resp.json()
        except requests.RequestException:
            if attempt + 1 == ATTEMPTS:
                raise
            sleep(2.0 * (attempt + 1))
    raise RuntimeError(f"Rate limited after {ATTEMPTS} attempts: {url}")


def open_db(path: Path = OUT_DB) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=60)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS symbols (
            symbol TEXT PRIMARY KEY,
            onboard_date_ms INTEGER,
            quote_vol_24h REAL,
            source TEXT,
            fetched_at TEXT
        )
        """
    )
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
        CREATE TABLE IF NOT EXISTS klines_15m (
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


def select_universe(top_live: int = 35) -> list[tuple[str, int, float, str]]:
    """选择 ~55 个高流动性永续合约候选币种（当前 Top + 历史核心池去重合并）。"""
    session = requests.Session()
    info = _get_json(session, f"{FAPI_BASE}/fapi/v1/exchangeInfo")
    active_meta: dict[str, int] = {}
    for s in info.get("symbols", []):
        sym = s.get("symbol", "")
        if (
            s.get("contractType") == "PERPETUAL"
            and s.get("quoteAsset") == "USDT"
            and s.get("status") == "TRADING"
            and sym not in EXCLUDE_SYMBOLS
        ):
            active_meta[sym] = int(s.get("onboardDate", 0))

    tickers = _get_json(session, f"{FAPI_BASE}/fapi/v1/ticker/24hr")
    vol_map: dict[str, float] = {}
    for t in tickers:
        sym = t.get("symbol", "")
        if sym in active_meta:
            vol_map[sym] = float(t.get("quoteVolume", 0.0))

    ranked = sorted(vol_map.items(), key=lambda kv: kv[1], reverse=True)
    selected: dict[str, str] = {}

    for sym, _ in ranked[:top_live]:
        selected[sym] = "top_live"

    for sym in CORE_HISTORICAL_SYMBOLS:
        if sym in active_meta:
            if sym in selected:
                selected[sym] = "both"
            else:
                selected[sym] = "core_hist"

    result = [
        (sym, active_meta[sym], vol_map.get(sym, 0.0), src)
        for sym, src in selected.items()
    ]
    result.sort(key=lambda x: x[2], reverse=True)
    return result


def fetch_klines_symbol(symbol: str, interval: str, start_ms: int, end_ms: int) -> list[tuple]:
    session = requests.Session()
    step_ms = 3_600_000 if interval == "1h" else 900_000
    rows: list[tuple] = []
    cur = start_ms
    while cur <= end_ms:
        batch = _get_json(
            session,
            f"{FAPI_BASE}/fapi/v1/klines",
            {"symbol": symbol, "interval": interval, "startTime": cur, "endTime": end_ms, "limit": 1500},
        )
        if not batch:
            break
        for raw in batch:
            rows.append(
                (
                    symbol,
                    int(raw[0]),
                    int(raw[6]),
                    float(raw[1]),
                    float(raw[2]),
                    float(raw[3]),
                    float(raw[4]),
                    float(raw[5]),
                    float(raw[7]),
                    int(raw[8]),
                    float(raw[9]),
                    float(raw[10]),
                )
            )
        last_open = int(batch[-1][0])
        if last_open < cur:
            break
        cur = last_open + step_ms
        if len(batch) < 1500:
            break
    return rows


def fetch_funding_symbol(symbol: str, start_ms: int, end_ms: int) -> list[tuple]:
    session = requests.Session()
    rows: list[tuple] = []
    cur = start_ms
    while cur <= end_ms:
        batch = _get_json(
            session,
            f"{FAPI_BASE}/fapi/v1/fundingRate",
            {"symbol": symbol, "startTime": cur, "endTime": end_ms, "limit": 1000},
        )
        if not batch:
            break
        for item in batch:
            t_ms = int(item["fundingTime"])
            rate = float(item["fundingRate"])
            mp_raw = item.get("markPrice")
            mp = float(mp_raw) if mp_raw not in (None, "") else None
            rows.append((symbol, t_ms, rate, mp))
        last_t = int(batch[-1]["fundingTime"])
        if last_t < cur:
            break
        cur = last_t + 1
        if len(batch) < 1000:
            break
    return rows


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--top-live", type=int, default=35)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--refresh-universe", action="store_true")
    parser.add_argument("--include-15m", action="store_true")
    parser.add_argument("--top-15m", type=int, default=20)
    args = parser.parse_args()

    now_utc = datetime.now(UTC)
    start_ms = int(START_UTC.timestamp() * 1000)
    end_ms = int(now_utc.timestamp() * 1000)

    with closing(open_db(OUT_DB)) as db:
        cached = db.execute(
            "SELECT symbol, onboard_date_ms, quote_vol_24h, source FROM symbols ORDER BY quote_vol_24h DESC"
        ).fetchall()
        if cached and not args.refresh_universe:
            universe = [(r[0], int(r[1] or 0), float(r[2] or 0.0), str(r[3] or "cached")) for r in cached]
            print(f"1) 复用已保存的 {len(universe)} 个候选永续合约（Top 10: {[u[0] for u in universe[:10]]}）", flush=True)
        else:
            print("1) 获取 Binance USDⓈ-M 永续候选币池...", flush=True)
            universe = select_universe(top_live=args.top_live)
            print(f"   共选定 {len(universe)} 个候选永续合约（Top 10: {[u[0] for u in universe[:10]]}）", flush=True)
            fetched_at = now_utc.isoformat()
            db.executemany(
                """
                INSERT OR REPLACE INTO symbols (symbol, onboard_date_ms, quote_vol_24h, source, fetched_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                [(s, ob, qv, src, fetched_at) for s, ob, qv, src in universe],
            )
            db.commit()

        # 检查每个币种已存在的最新时间戳，支持断点续传
        existing_1h = dict(db.execute("SELECT symbol, MAX(open_time_ms) FROM klines_1h GROUP BY symbol").fetchall())
        existing_fr = dict(db.execute("SELECT symbol, MAX(funding_time_ms) FROM funding_rates GROUP BY symbol").fetchall())

        print(f"2) 并发拉取 {len(universe)} 币 1h K 线与历史资金费率 (workers={args.workers})...", flush=True)

        def _worker_1h_fr(sym: str, ob_ms: int) -> tuple[str, list[tuple], list[tuple]]:
            eff_start_1h = max(start_ms, ob_ms, (existing_1h.get(sym, 0) + 3_600_000) if sym in existing_1h else 0)
            eff_start_fr = max(start_ms, ob_ms, (existing_fr.get(sym, 0) + 1) if sym in existing_fr else 0)
            k_rows = fetch_klines_symbol(sym, "1h", eff_start_1h, end_ms) if eff_start_1h <= end_ms - 3_600_000 else []
            f_rows = fetch_funding_symbol(sym, eff_start_fr, end_ms) if eff_start_fr <= end_ms - 3_600_000 else []
            return sym, k_rows, f_rows

        done = 0
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futs = {pool.submit(_worker_1h_fr, sym, ob): sym for sym, ob, _, _ in universe}
            for fut in as_completed(futs):
                sym = futs[fut]
                done += 1
                try:
                    sym, k_rows, f_rows = fut.result()
                    if k_rows:
                        db.executemany(
                            """
                            INSERT OR REPLACE INTO klines_1h
                            (symbol, open_time_ms, close_time_ms, open, high, low, close,
                             volume, quote_volume, trades, taker_buy_volume, taker_buy_quote_volume)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            k_rows,
                        )
                    if f_rows:
                        db.executemany(
                            """
                            INSERT OR REPLACE INTO funding_rates
                            (symbol, funding_time_ms, funding_rate, mark_price)
                            VALUES (?, ?, ?, ?)
                            """,
                            f_rows,
                        )
                    db.commit()
                    if done % 5 == 0 or done == len(universe):
                        print(f"   [{done}/{len(universe)}] {sym}: +{len(k_rows)} 1h bars, +{len(f_rows)} funding", flush=True)
                except Exception as exc:
                    print(f"   [WARN] {sym} 拉取失败: {exc}", flush=True)

        if args.include_15m:
            sub_15m = universe[: args.top_15m]
            existing_15m = dict(db.execute("SELECT symbol, MAX(open_time_ms) FROM klines_15m GROUP BY symbol").fetchall())
            print(f"3) 并发拉取 Top {len(sub_15m)} 币 15m K 线...", flush=True)

            def _worker_15m(sym: str, ob_ms: int) -> tuple[str, list[tuple]]:
                eff_start = max(start_ms, ob_ms, (existing_15m.get(sym, 0) + 900_000) if sym in existing_15m else 0)
                k_rows = fetch_klines_symbol(sym, "15m", eff_start, end_ms) if eff_start <= end_ms - 900_000 else []
                return sym, k_rows

            done15 = 0
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                futs = {pool.submit(_worker_15m, sym, ob): sym for sym, ob, _, _ in sub_15m}
                for fut in as_completed(futs):
                    sym = futs[fut]
                    done15 += 1
                    try:
                        sym, k_rows = fut.result()
                        if k_rows:
                            db.executemany(
                                """
                                INSERT OR REPLACE INTO klines_15m
                                (symbol, open_time_ms, close_time_ms, open, high, low, close,
                                 volume, quote_volume, trades, taker_buy_volume, taker_buy_quote_volume)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                k_rows,
                            )
                            db.commit()
                        if done15 % 5 == 0 or done15 == len(sub_15m):
                            print(f"   [15m {done15}/{len(sub_15m)}] {sym}: +{len(k_rows)} bars", flush=True)
                    except Exception as exc:
                        print(f"   [WARN 15m] {sym} 拉取失败: {exc}", flush=True)

        # 汇总校验
        c_sym = db.execute("SELECT COUNT(DISTINCT symbol) FROM klines_1h").fetchone()[0]
        c_1h = db.execute("SELECT COUNT(*) FROM klines_1h").fetchone()[0]
        c_fr = db.execute("SELECT COUNT(*) FROM funding_rates").fetchone()[0]
        c_15m = db.execute("SELECT COUNT(*) FROM klines_15m").fetchone()[0]
        print(
            f"\n完成！库文件: {OUT_DB} ({OUT_DB.stat().st_size / 1e6:.1f} MB) | "
            f"币种={c_sym}, 1h={c_1h:,}, funding={c_fr:,}, 15m={c_15m:,}",
            flush=True,
        )


if __name__ == "__main__":
    main()
