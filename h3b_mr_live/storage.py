"""H3b SQLite 持久化层（持仓表、成交记录表、4h 评估日志表）。"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
import json
from pathlib import Path
import sqlite3

from .config import DB_PATH


@dataclass(frozen=True)
class ManagedPosition:
    symbol: str
    side: str               # "LONG" | "SHORT"
    quantity: str           # Decimal string
    entry_price: float
    notional_usd: float
    sl_pct: float
    sl_price: float
    tp_price: float
    opened_at_ms: int
    deadline_ms: int
    tp_order_id: str | None = None
    sl_order_id: str | None = None
    mode: str = "DRY_RUN"


class Storage:
    def __init__(self, path: Path = DB_PATH) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=20)
        db.execute("PRAGMA journal_mode=WAL")
        db.row_factory = sqlite3.Row
        return db

    def _init_schema(self) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS open_positions (
                    symbol TEXT PRIMARY KEY,
                    side TEXT NOT NULL,
                    quantity TEXT NOT NULL,
                    entry_price REAL NOT NULL,
                    notional_usd REAL NOT NULL,
                    sl_pct REAL NOT NULL,
                    sl_price REAL NOT NULL,
                    tp_price REAL NOT NULL,
                    opened_at_ms INTEGER NOT NULL,
                    deadline_ms INTEGER NOT NULL,
                    tp_order_id TEXT,
                    sl_order_id TEXT,
                    mode TEXT NOT NULL
                )
                """
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS closed_trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    quantity TEXT NOT NULL,
                    entry_price REAL NOT NULL,
                    exit_price REAL NOT NULL,
                    notional_usd REAL NOT NULL,
                    pnl_usd REAL NOT NULL,
                    reason TEXT NOT NULL,
                    opened_at_ms INTEGER NOT NULL,
                    closed_at_ms INTEGER NOT NULL,
                    mode TEXT NOT NULL
                )
                """
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS eval_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    bar_close_ms INTEGER NOT NULL,
                    symbol TEXT NOT NULL,
                    close_price REAL NOT NULL,
                    ema60 REAL NOT NULL,
                    ma20 REAL NOT NULL,
                    z_score REAL NOT NULL,
                    atr14 REAL NOT NULL,
                    action TEXT NOT NULL,
                    note TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(bar_close_ms, symbol)
                )
                """
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS kv_state (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )

    def list_open_positions(self) -> list[ManagedPosition]:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT * FROM open_positions ORDER BY opened_at_ms").fetchall()
        return [ManagedPosition(**dict(r)) for r in rows]

    def get_open_position(self, symbol: str) -> ManagedPosition | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM open_positions WHERE symbol = ?", (symbol,)).fetchone()
        return ManagedPosition(**dict(row)) if row else None

    def save_open_position(self, pos: ManagedPosition) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                """
                INSERT OR REPLACE INTO open_positions
                (symbol, side, quantity, entry_price, notional_usd, sl_pct, sl_price, tp_price,
                 opened_at_ms, deadline_ms, tp_order_id, sl_order_id, mode)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pos.symbol, pos.side, pos.quantity, pos.entry_price, pos.notional_usd,
                    pos.sl_pct, pos.sl_price, pos.tp_price, pos.opened_at_ms, pos.deadline_ms,
                    pos.tp_order_id, pos.sl_order_id, pos.mode,
                ),
            )

    def close_position_record(
        self,
        pos: ManagedPosition,
        exit_price: float,
        pnl_usd: float,
        reason: str,
        closed_at_ms: int,
    ) -> None:
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM open_positions WHERE symbol = ?", (pos.symbol,))
            db.execute(
                """
                INSERT INTO closed_trades
                (symbol, side, quantity, entry_price, exit_price, notional_usd, pnl_usd,
                 reason, opened_at_ms, closed_at_ms, mode)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pos.symbol, pos.side, pos.quantity, pos.entry_price, exit_price,
                    pos.notional_usd, pnl_usd, reason, pos.opened_at_ms, closed_at_ms, pos.mode,
                ),
            )

    def log_eval(
        self,
        bar_close_ms: int,
        symbol: str,
        close_price: float,
        ema60: float,
        ma20: float,
        z_score: float,
        atr14: float,
        action: str,
        note: str,
    ) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                """
                INSERT OR REPLACE INTO eval_logs
                (bar_close_ms, symbol, close_price, ema60, ma20, z_score, atr14, action, note, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    bar_close_ms, symbol, close_price, ema60, ma20, z_score, atr14,
                    action, note, datetime.now(UTC).isoformat(),
                ),
            )

    def has_evaluated_bar(self, bar_close_ms: int, symbol: str) -> bool:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT 1 FROM eval_logs WHERE bar_close_ms = ? AND symbol = ?",
                (bar_close_ms, symbol),
            ).fetchone()
        return row is not None

    def set_kv(self, key: str, value: dict | list) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                """
                INSERT OR REPLACE INTO kv_state (key, value_json, updated_at)
                VALUES (?, ?, ?)
                """,
                (key, json.dumps(value, ensure_ascii=False), datetime.now(UTC).isoformat()),
            )

    def get_kv(self, key: str) -> dict | list | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT value_json FROM kv_state WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value_json"]) if row else None

    def summary_stats(self) -> dict:
        with closing(self._connect()) as db:
            open_rows = db.execute("SELECT * FROM open_positions ORDER BY opened_at_ms").fetchall()
            closed_rows = db.execute("SELECT pnl_usd FROM closed_trades").fetchall()
            last_eval = db.execute(
                "SELECT bar_close_ms, symbol, z_score, action, note, created_at "
                "FROM eval_logs ORDER BY id DESC LIMIT 15"
            ).fetchall()
            pool_row = db.execute("SELECT value_json FROM kv_state WHERE key = 'active_pool'").fetchone()
        pnls = [float(r["pnl_usd"]) for r in closed_rows]
        wins = sum(1 for x in pnls if x > 0)
        return {
            "active_pool": json.loads(pool_row["value_json"]) if pool_row else None,
            "open_positions": [dict(r) for r in open_rows],
            "closed_count": len(pnls),
            "win_rate": (wins / len(pnls)) if pnls else 0.0,
            "total_pnl_usd": sum(pnls),
            "recent_evals": [dict(r) for r in last_eval],
        }
