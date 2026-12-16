"""独立 SQLite 账本：记录运行状态、每小时评估（含 1m 脉冲与新闻）、订单与模拟权益。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from .config import DB_PATH, DRY_RUN_INITIAL_EQUITY
from .strategy import ActivePosition


def open_db(path: Path = DB_PATH) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS bot_state (
            key TEXT PRIMARY KEY,
            value_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS hourly_runs (
            cutoff_utc TEXT PRIMARY KEY,
            mode TEXT NOT NULL,
            evaluated_at TEXT NOT NULL,
            close_price REAL NOT NULL,
            daily_direction TEXT,
            raw_signal_reason TEXT,
            max_1m_body_pct REAL NOT NULL,
            max_1m_range_pct REAL NOT NULL,
            has_pulse INTEGER NOT NULL,
            action TEXT NOT NULL,
            filter_note TEXT NOT NULL,
            exit_note TEXT,
            decision_json TEXT NOT NULL,
            position_before_json TEXT,
            position_after_json TEXT,
            execution_json TEXT,
            news_json TEXT,
            error TEXT
        );

        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            cutoff_utc TEXT NOT NULL,
            mode TEXT NOT NULL,
            client_order_id TEXT UNIQUE NOT NULL,
            exchange_order_id TEXT,
            action TEXT NOT NULL,
            side TEXT NOT NULL,
            quantity TEXT NOT NULL,
            price REAL NOT NULL,
            fee REAL NOT NULL,
            realized_pnl REAL,
            reason TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS order_book_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            captured_at TEXT NOT NULL,
            cutoff_utc TEXT,
            best_bid REAL NOT NULL,
            best_ask REAL NOT NULL,
            spread_bps REAL NOT NULL,
            bid_depth_usdt REAL NOT NULL,
            ask_depth_usdt REAL NOT NULL,
            depth_imbalance REAL NOT NULL,
            snapshot_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS ws_klines_1m (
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
            taker_sell_usdt REAL NOT NULL,
            is_closed INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    return db


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def get_state(key: str, default=None, path: Path = DB_PATH):
    with closing(open_db(path)) as db:
        row = db.execute("SELECT value_json FROM bot_state WHERE key = ?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value_json"])
        except ValueError:
            return default


def set_state(key: str, value, path: Path = DB_PATH) -> None:
    with closing(open_db(path)) as db:
        with db:
            db.execute(
                """
                INSERT INTO bot_state (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                (key, json.dumps(value, ensure_ascii=False), _now_iso()),
            )


def load_active_position(mode: str, path: Path = DB_PATH) -> ActivePosition | None:
    raw = get_state(f"active_position_{mode.upper()}", None, path)
    return ActivePosition.from_dict(raw)


def save_active_position(mode: str, position: ActivePosition | None, path: Path = DB_PATH) -> None:
    set_state(f"active_position_{mode.upper()}", position.to_dict() if position else None, path)


def get_dry_cash(path: Path = DB_PATH) -> float:
    val = get_state("dry_cash", None, path)
    if val is None:
        set_state("dry_cash", DRY_RUN_INITIAL_EQUITY, path)
        return DRY_RUN_INITIAL_EQUITY
    return float(val)


def set_dry_cash(cash: float, path: Path = DB_PATH) -> None:
    set_state("dry_cash", round(float(cash), 6), path)


def is_paused(path: Path = DB_PATH) -> bool:
    return bool(get_state("paused", False, path))


def set_paused(paused: bool, path: Path = DB_PATH) -> None:
    set_state("paused", bool(paused), path)


def has_evaluated(cutoff_utc: datetime, path: Path = DB_PATH) -> bool:
    with closing(open_db(path)) as db:
        row = db.execute(
            "SELECT 1 FROM hourly_runs WHERE cutoff_utc = ?",
            (cutoff_utc.astimezone(UTC).isoformat(),),
        ).fetchone()
        return row is not None


def save_hourly_run(record: dict, path: Path = DB_PATH) -> None:
    with closing(open_db(path)) as db:
        with db:
            db.execute(
                """
                INSERT OR REPLACE INTO hourly_runs (
                    cutoff_utc, mode, evaluated_at, close_price, daily_direction,
                    raw_signal_reason, max_1m_body_pct, max_1m_range_pct, has_pulse,
                    action, filter_note, exit_note, decision_json,
                    position_before_json, position_after_json, execution_json, news_json, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["cutoff_utc"],
                    record["mode"],
                    record["evaluated_at"],
                    record["close_price"],
                    record.get("daily_direction"),
                    record.get("raw_signal_reason"),
                    record["max_1m_body_pct"],
                    record["max_1m_range_pct"],
                    1 if record["has_pulse"] else 0,
                    record["action"],
                    record["filter_note"],
                    record.get("exit_note"),
                    json.dumps(record["decision"], ensure_ascii=False),
                    json.dumps(record.get("position_before"), ensure_ascii=False),
                    json.dumps(record.get("position_after"), ensure_ascii=False),
                    json.dumps(record.get("execution"), ensure_ascii=False),
                    json.dumps(record.get("news"), ensure_ascii=False),
                    record.get("error"),
                ),
            )


def record_order(order: dict, path: Path = DB_PATH) -> None:
    with closing(open_db(path)) as db:
        with db:
            db.execute(
                """
                INSERT OR REPLACE INTO orders (
                    cutoff_utc, mode, client_order_id, exchange_order_id,
                    action, side, quantity, price, fee, realized_pnl,
                    reason, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    order["cutoff_utc"],
                    order["mode"],
                    order["client_order_id"],
                    str(order["exchange_order_id"]) if order.get("exchange_order_id") is not None else None,
                    order["action"],
                    order["side"],
                    str(order["quantity"]),
                    float(order["price"]),
                    float(order["fee"]),
                    float(order["realized_pnl"]) if order.get("realized_pnl") is not None else None,
                    order["reason"],
                    order["status"],
                    order.get("created_at") or _now_iso(),
                ),
            )


def list_recent_runs(limit: int = 72, path: Path = DB_PATH) -> list[dict]:
    if not path.is_file():
        return []
    with closing(open_db(path)) as db:
        rows = db.execute(
            "SELECT * FROM hourly_runs ORDER BY cutoff_utc DESC LIMIT ?",
            (limit,),
        ).fetchall()
    result = []
    for r in rows:
        item = dict(r)
        for field_name in ("decision_json", "position_before_json", "position_after_json", "execution_json", "news_json"):
            raw = item.get(field_name)
            try:
                item[field_name.removesuffix("_json")] = json.loads(raw) if raw else None
            except ValueError:
                item[field_name.removesuffix("_json")] = None
        result.append(item)
    return result


def list_recent_orders(limit: int = 100, path: Path = DB_PATH) -> list[dict]:
    if not path.is_file():
        return []
    with closing(open_db(path)) as db:
        rows = db.execute(
            "SELECT * FROM orders ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def save_order_book_snapshot(book: dict, *, cutoff_utc: str | None = None, path: Path = DB_PATH) -> None:
    with closing(open_db(path)) as db:
        with db:
            db.execute(
                """
                INSERT INTO order_book_snapshots (
                    captured_at, cutoff_utc, best_bid, best_ask, spread_bps,
                    bid_depth_usdt, ask_depth_usdt, depth_imbalance, snapshot_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    book.get("timestamp_utc") or _now_iso(),
                    cutoff_utc,
                    float(book["best_bid"]),
                    float(book["best_ask"]),
                    float(book["spread_bps"]),
                    float(book["bid_depth_usdt"]),
                    float(book["ask_depth_usdt"]),
                    float(book["depth_imbalance"]),
                    json.dumps(book, ensure_ascii=False),
                ),
            )


def list_recent_order_books(limit: int = 24, path: Path = DB_PATH) -> list[dict]:
    if not path.is_file():
        return []
    with closing(open_db(path)) as db:
        rows = db.execute(
            "SELECT * FROM order_book_snapshots ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def upsert_ws_kline_1m(bar: dict, path: Path = DB_PATH) -> None:
    with closing(open_db(path)) as db:
        with db:
            db.execute(
                """
                INSERT INTO ws_klines_1m (
                    open_time_ms, close_time_ms, open, high, low, close,
                    volume_eth, volume_usdt, taker_buy_eth, taker_buy_usdt,
                    taker_sell_eth, taker_sell_usdt, is_closed
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(open_time_ms) DO UPDATE SET
                    close_time_ms = excluded.close_time_ms,
                    open = excluded.open,
                    high = excluded.high,
                    low = excluded.low,
                    close = excluded.close,
                    volume_eth = excluded.volume_eth,
                    volume_usdt = excluded.volume_usdt,
                    taker_buy_eth = excluded.taker_buy_eth,
                    taker_buy_usdt = excluded.taker_buy_usdt,
                    taker_sell_eth = excluded.taker_sell_eth,
                    taker_sell_usdt = excluded.taker_sell_usdt,
                    is_closed = MAX(ws_klines_1m.is_closed, excluded.is_closed)
                """,
                (
                    int(bar["open_time_ms"]),
                    int(bar["close_time_ms"]),
                    float(bar["open"]),
                    float(bar["high"]),
                    float(bar["low"]),
                    float(bar["close"]),
                    float(bar["volume_eth"]),
                    float(bar["volume_usdt"]),
                    float(bar["taker_buy_eth"]),
                    float(bar["taker_buy_usdt"]),
                    float(bar["taker_sell_eth"]),
                    float(bar["taker_sell_usdt"]),
                    1 if bar.get("is_closed") else 0,
                ),
            )


def query_ws_klines_1m(start_ms: int, end_ms: int, *, closed_only: bool = False, path: Path = DB_PATH) -> list[dict]:
    if not path.is_file():
        return []
    sql = "SELECT * FROM ws_klines_1m WHERE open_time_ms >= ? AND open_time_ms < ?"
    if closed_only:
        sql += " AND is_closed = 1"
    sql += " ORDER BY open_time_ms"
    with closing(open_db(path)) as db:
        rows = db.execute(sql, (start_ms, end_ms)).fetchall()
    return [dict(r) for r in rows]


def save_ws_latest_book(book: dict, path: Path = DB_PATH) -> None:
    set_state("ws_latest_book", book, path)


def load_ws_latest_book(path: Path = DB_PATH) -> dict | None:
    return get_state("ws_latest_book", None, path)
