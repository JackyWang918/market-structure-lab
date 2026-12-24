"""SQLite 持久化层（WAL 模式，支持后台守护进程与 Streamlit 面板并发读写）。"""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3

from .config import DB_PATH


def open_db(path: Path = DB_PATH) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.execute("PRAGMA journal_mode=WAL")
    db.row_factory = sqlite3.Row
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS monitor_state (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS watchlist (
            symbol TEXT PRIMARY KEY,
            side_bucket TEXT NOT NULL,           -- NEG / POS
            funding_rate REAL NOT NULL,
            next_funding_time_ms INTEGER NOT NULL,
            countdown_sec INTEGER NOT NULL,
            mark_price REAL NOT NULL,
            index_price REAL NOT NULL,
            basis_pct REAL NOT NULL,
            bid1 REAL,
            ask1 REAL,
            spread_pct REAL,
            vol_30m_usdt REAL,
            status TEXT NOT NULL,                -- WATCHING / QUALIFIED / LOW_LIQ / OPEN
            updated_at_ms INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS paper_trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            settlement_time_ms INTEGER NOT NULL,
            trigger_fr REAL NOT NULL,
            actual_fr REAL,
            vol_30m_usdt REAL NOT NULL,
            entry_time_ms INTEGER NOT NULL,
            entry_price REAL NOT NULL,
            entry_mark REAL NOT NULL,
            entry_spread_pct REAL NOT NULL,
            notional_usdt REAL NOT NULL,
            qty REAL NOT NULL,
            sl_price REAL NOT NULL,
            last_price REAL,
            max_adverse_pct REAL NOT NULL DEFAULT 0.0,
            exit_time_ms INTEGER,
            exit_price REAL,
            exit_reason TEXT,                    -- TIME_5M / STOP_LOSS_5%
            price_pnl_usdt REAL,
            funding_pnl_usdt REAL,
            fee_usdt REAL,
            net_pnl_usdt REAL,
            net_return_pct REAL,
            equity_after REAL,
            status TEXT NOT NULL,                -- OPEN / CLOSED
            UNIQUE(symbol, settlement_time_ms)
        );

        CREATE TABLE IF NOT EXISTS equity_curve (
            ts_ms INTEGER PRIMARY KEY,
            equity_usdt REAL NOT NULL,
            trade_id INTEGER,
            note TEXT
        );

        CREATE TABLE IF NOT EXISTS event_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts_ms INTEGER NOT NULL,
            level TEXT NOT NULL,                 -- INFO / SIGNAL / OPEN / CLOSE / SKIP / WARN
            symbol TEXT,
            message TEXT NOT NULL
        );
        """
    )
    # 兼容老库平滑迁移实盘字段
    existing_cols = {str(r["name"]) for r in db.execute("PRAGMA table_info(paper_trades)").fetchall()}
    migrations = [
        ("mode", "TEXT NOT NULL DEFAULT 'DRY_RUN'"),
        ("side", "TEXT NOT NULL DEFAULT 'SHORT'"),
        ("open_order_id", "TEXT"),
        ("sl_algo_id", "TEXT"),
        ("close_order_id", "TEXT"),
        ("entry_slippage_bps", "REAL"),
    ]
    for col, col_def in migrations:
        if col not in existing_cols:
            db.execute(f"ALTER TABLE paper_trades ADD COLUMN {col} {col_def}")
    return db


def get_state(db: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = db.execute("SELECT value FROM monitor_state WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row else default


def set_state(db: sqlite3.Connection, key: str, value: str) -> None:
    db.execute("INSERT OR REPLACE INTO monitor_state (key, value) VALUES (?, ?)", (key, value))


def get_equity(db: sqlite3.Connection, initial_equity: float) -> float:
    raw = get_state(db, "equity_usdt")
    if raw is None:
        set_state(db, "equity_usdt", f"{initial_equity:.6f}")
        return initial_equity
    return float(raw)


def add_log(db: sqlite3.Connection, ts_ms: int, level: str, message: str, symbol: str | None = None) -> None:
    db.execute(
        "INSERT INTO event_logs (ts_ms, level, symbol, message) VALUES (?, ?, ?, ?)",
        (ts_ms, level, symbol, message),
    )
    # 仅保留最近 500 条日志
    db.execute(
        "DELETE FROM event_logs WHERE id NOT IN (SELECT id FROM event_logs ORDER BY id DESC LIMIT 500)"
    )


def replace_watchlist(db: sqlite3.Connection, rows: list[tuple]) -> None:
    db.execute("DELETE FROM watchlist")
    if rows:
        db.executemany(
            """
            INSERT INTO watchlist (
                symbol, side_bucket, funding_rate, next_funding_time_ms, countdown_sec,
                mark_price, index_price, basis_pct, bid1, ask1, spread_pct, vol_30m_usdt,
                status, updated_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )


def list_watchlist(path: Path = DB_PATH) -> list[dict]:
    with closing(open_db(path)) as db:
        rows = db.execute(
            "SELECT * FROM watchlist ORDER BY funding_rate ASC"
        ).fetchall()
        return [dict(r) for r in rows]


def list_open_trades(db: sqlite3.Connection) -> list[dict]:
    rows = db.execute(
        "SELECT * FROM paper_trades WHERE status = 'OPEN' ORDER BY entry_time_ms ASC"
    ).fetchall()
    return [dict(r) for r in rows]


def list_all_trades(path: Path = DB_PATH, limit: int = 200) -> list[dict]:
    with closing(open_db(path)) as db:
        rows = db.execute(
            "SELECT * FROM paper_trades ORDER BY entry_time_ms DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def list_equity_curve(path: Path = DB_PATH) -> list[dict]:
    with closing(open_db(path)) as db:
        rows = db.execute("SELECT * FROM equity_curve ORDER BY ts_ms ASC").fetchall()
        return [dict(r) for r in rows]


def list_recent_logs(path: Path = DB_PATH, limit: int = 100) -> list[dict]:
    with closing(open_db(path)) as db:
        rows = db.execute(
            "SELECT * FROM event_logs ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def read_monitor_summary(path: Path = DB_PATH) -> dict[str, str]:
    with closing(open_db(path)) as db:
        rows = db.execute("SELECT key, value FROM monitor_state").fetchall()
        return {str(r["key"]): str(r["value"]) for r in rows}
