"""SQLite 持久化：仅存储虚拟成交、分钟级净值快照与运行状态（不存原始 tick）。"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import DB_PATH


def init_db(db_path: Path = DB_PATH) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts_ms INTEGER NOT NULL,
                ts_iso TEXT NOT NULL,
                strategy TEXT NOT NULL,
                side TEXT NOT NULL,
                action TEXT NOT NULL,
                price REAL NOT NULL,
                qty REAL NOT NULL,
                notional REAL NOT NULL,
                fee REAL NOT NULL,
                realized_pnl REAL NOT NULL,
                inv_units INTEGER NOT NULL,
                flow_ratio REAL NOT NULL,
                reason TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS equity_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts_ms INTEGER NOT NULL,
                ts_iso TEXT NOT NULL,
                strategy TEXT NOT NULL,
                mark_price REAL NOT NULL,
                cash_balance REAL NOT NULL,
                unrealized_pnl REAL NOT NULL,
                equity REAL NOT NULL,
                max_dd_pct REAL NOT NULL,
                inv_units INTEGER NOT NULL,
                notional REAL NOT NULL,
                flow_ratio_60s REAL NOT NULL,
                atr_pct REAL NOT NULL,
                trades_count INTEGER NOT NULL,
                total_fees REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS runtime_state (
                key TEXT PRIMARY KEY,
                value_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_trades_strat_ts ON trades(strategy, ts_ms);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_eq_strat_ts ON equity_snapshots(strategy, ts_ms);")
    return db_path


def _ms_to_iso(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC).isoformat()


def record_trade(trade: dict[str, Any], db_path: Path = DB_PATH) -> None:
    ts_ms = int(trade["ts_ms"])
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO trades (
                ts_ms, ts_iso, strategy, side, action, price, qty, notional,
                fee, realized_pnl, inv_units, flow_ratio, reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts_ms,
                _ms_to_iso(ts_ms),
                str(trade["strategy"]),
                str(trade["side"]),
                str(trade["action"]),
                float(trade["price"]),
                float(trade["qty"]),
                float(trade["notional"]),
                float(trade["fee"]),
                float(trade["realized_pnl"]),
                int(trade["inv_units"]),
                float(trade.get("flow_ratio", 0.0)),
                str(trade.get("reason", "")),
            ),
        )


def record_equity_snapshot(snap: dict[str, Any], db_path: Path = DB_PATH) -> None:
    ts_ms = int(snap["ts_ms"])
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO equity_snapshots (
                ts_ms, ts_iso, strategy, mark_price, cash_balance, unrealized_pnl,
                equity, max_dd_pct, inv_units, notional, flow_ratio_60s, atr_pct,
                trades_count, total_fees
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts_ms,
                _ms_to_iso(ts_ms),
                str(snap["strategy"]),
                float(snap["mark_price"]),
                float(snap["cash_balance"]),
                float(snap["unrealized_pnl"]),
                float(snap["equity"]),
                float(snap["max_dd_pct"]),
                int(snap["inv_units"]),
                float(snap["notional"]),
                float(snap["flow_ratio_60s"]),
                float(snap["atr_pct"]),
                int(snap["trades_count"]),
                float(snap["total_fees"]),
            ),
        )


def set_state(key: str, value: Any, db_path: Path = DB_PATH) -> None:
    now_iso = datetime.now(UTC).isoformat()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO runtime_state (key, value_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value_json = excluded.value_json,
                updated_at = excluded.updated_at
            """,
            (key, json.dumps(value, ensure_ascii=False), now_iso),
        )


def get_state(key: str, db_path: Path = DB_PATH) -> Any | None:
    if not db_path.exists():
        return None
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT value_json FROM runtime_state WHERE key = ?",
            (key,),
        ).fetchone()
    if not row:
        return None
    try:
        return json.loads(row[0])
    except Exception:
        return None


def load_latest_snapshot(strategy: str, db_path: Path = DB_PATH) -> dict[str, Any] | None:
    if not db_path.exists():
        return None
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM equity_snapshots WHERE strategy = ? ORDER BY ts_ms DESC LIMIT 1",
            (strategy,),
        ).fetchone()
    return dict(row) if row else None


def load_summary(db_path: Path = DB_PATH, recent_limit: int = 10) -> dict[str, Any]:
    if not db_path.exists():
        return {"exists": False, "strategies": {}, "recent_trades": [], "runtime": {}}

    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        runtime_rows = conn.execute("SELECT key, value_json, updated_at FROM runtime_state").fetchall()
        runtime = {
            r["key"]: {"value": json.loads(r["value_json"]), "updated_at": r["updated_at"]}
            for r in runtime_rows
        }

        strat_names = [
            r[0]
            for r in conn.execute("SELECT DISTINCT strategy FROM equity_snapshots ORDER BY strategy").fetchall()
        ]
        strategies: dict[str, Any] = {}
        for name in strat_names:
            latest = conn.execute(
                "SELECT * FROM equity_snapshots WHERE strategy = ? ORDER BY ts_ms DESC LIMIT 1",
                (name,),
            ).fetchone()
            first = conn.execute(
                "SELECT ts_iso, equity FROM equity_snapshots WHERE strategy = ? ORDER BY ts_ms ASC LIMIT 1",
                (name,),
            ).fetchone()
            t_agg = conn.execute(
                """
                SELECT COUNT(*) AS cnt,
                       COALESCE(SUM(fee), 0.0) AS fees,
                       COALESCE(SUM(realized_pnl), 0.0) AS realized_pnl
                FROM trades WHERE strategy = ?
                """,
                (name,),
            ).fetchone()
            if latest:
                strategies[name] = {
                    "started_at": first["ts_iso"] if first else latest["ts_iso"],
                    "updated_at": latest["ts_iso"],
                    "mark_price": latest["mark_price"],
                    "cash_balance": latest["cash_balance"],
                    "unrealized_pnl": latest["unrealized_pnl"],
                    "equity": latest["equity"],
                    "max_dd_pct": latest["max_dd_pct"],
                    "inv_units": latest["inv_units"],
                    "notional": latest["notional"],
                    "trades_count": t_agg["cnt"],
                    "total_fees": t_agg["fees"],
                    "realized_pnl": t_agg["realized_pnl"],
                }

        recent_rows = conn.execute(
            "SELECT * FROM trades ORDER BY id DESC LIMIT ?",
            (recent_limit,),
        ).fetchall()
        recent_trades = [dict(r) for r in recent_rows]

    return {
        "exists": True,
        "strategies": strategies,
        "recent_trades": recent_trades,
        "runtime": runtime,
    }
