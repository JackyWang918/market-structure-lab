"""SQLite persistence for 12-pair A/B paper simulator (trades, maker attempts, equity, state)."""

from __future__ import annotations

from datetime import UTC, datetime
import json
from pathlib import Path
import sqlite3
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
                entry_ts_ms INTEGER NOT NULL,
                exit_ts_ms INTEGER NOT NULL,
                exit_iso TEXT NOT NULL,
                ledger TEXT NOT NULL,
                pair TEXT NOT NULL,
                sector TEXT NOT NULL,
                direction INTEGER NOT NULL,
                beta REAL NOT NULL,
                entry_z REAL NOT NULL,
                exit_z REAL NOT NULL,
                hold_sec REAL NOT NULL,
                notional_a REAL NOT NULL,
                notional_b REAL NOT NULL,
                entry_pa REAL NOT NULL,
                entry_pb REAL NOT NULL,
                exit_pa REAL NOT NULL,
                exit_pb REAL NOT NULL,
                price_pnl REAL NOT NULL,
                funding_pnl REAL NOT NULL,
                fees REAL NOT NULL,
                net_pnl REAL NOT NULL,
                leg_risk_bps REAL NOT NULL,
                entry_mode TEXT NOT NULL,
                exit_mode TEXT NOT NULL,
                reason TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS maker_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts_ms INTEGER NOT NULL,
                ts_iso TEXT NOT NULL,
                ledger TEXT NOT NULL,
                pair TEXT NOT NULL,
                phase TEXT NOT NULL,
                maker_symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                quote_price REAL NOT NULL,
                outcome TEXT NOT NULL,
                wait_sec REAL NOT NULL,
                z_at_place REAL NOT NULL,
                z_at_end REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS equity_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts_ms INTEGER NOT NULL,
                ts_iso TEXT NOT NULL,
                ledger TEXT NOT NULL,
                cash_balance REAL NOT NULL,
                unrealized_pnl REAL NOT NULL,
                equity REAL NOT NULL,
                max_dd_pct REAL NOT NULL,
                open_pairs INTEGER NOT NULL,
                pending_makers INTEGER NOT NULL,
                trades_count INTEGER NOT NULL,
                total_fees REAL NOT NULL,
                total_funding REAL NOT NULL,
                maker_fills INTEGER NOT NULL,
                maker_attempts INTEGER NOT NULL,
                avg_leg_risk_bps REAL NOT NULL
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
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pairs_trades_ledger_ts ON trades(ledger, exit_ts_ms);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pairs_eq_ledger_ts ON equity_snapshots(ledger, ts_ms);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pairs_maker_ts ON maker_attempts(ledger, ts_ms);")
    return db_path


def _ms_to_iso(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC).isoformat()


def record_trade(trade: dict[str, Any], db_path: Path = DB_PATH) -> None:
    exit_ts = int(trade["exit_ts_ms"])
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO trades (
                entry_ts_ms, exit_ts_ms, exit_iso, ledger, pair, sector, direction, beta,
                entry_z, exit_z, hold_sec, notional_a, notional_b,
                entry_pa, entry_pb, exit_pa, exit_pb,
                price_pnl, funding_pnl, fees, net_pnl, leg_risk_bps,
                entry_mode, exit_mode, reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(trade["entry_ts_ms"]),
                exit_ts,
                _ms_to_iso(exit_ts),
                str(trade["ledger"]),
                str(trade["pair"]),
                str(trade.get("sector", "")),
                int(trade["direction"]),
                float(trade["beta"]),
                float(trade["entry_z"]),
                float(trade["exit_z"]),
                float(trade["hold_sec"]),
                float(trade["notional_a"]),
                float(trade["notional_b"]),
                float(trade["entry_pa"]),
                float(trade["entry_pb"]),
                float(trade["exit_pa"]),
                float(trade["exit_pb"]),
                float(trade["price_pnl"]),
                float(trade["funding_pnl"]),
                float(trade["fees"]),
                float(trade["net_pnl"]),
                float(trade.get("leg_risk_bps", 0.0)),
                str(trade.get("entry_mode", "")),
                str(trade.get("exit_mode", "")),
                str(trade.get("reason", "")),
            ),
        )


def record_maker_attempt(attempt: dict[str, Any], db_path: Path = DB_PATH) -> None:
    ts_ms = int(attempt["ts_ms"])
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO maker_attempts (
                ts_ms, ts_iso, ledger, pair, phase, maker_symbol, side,
                quote_price, outcome, wait_sec, z_at_place, z_at_end
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts_ms,
                _ms_to_iso(ts_ms),
                str(attempt["ledger"]),
                str(attempt["pair"]),
                str(attempt["phase"]),
                str(attempt["maker_symbol"]),
                str(attempt["side"]),
                float(attempt["quote_price"]),
                str(attempt["outcome"]),
                float(attempt["wait_sec"]),
                float(attempt["z_at_place"]),
                float(attempt["z_at_end"]),
            ),
        )


def record_equity_snapshot(snap: dict[str, Any], db_path: Path = DB_PATH) -> None:
    ts_ms = int(snap["ts_ms"])
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO equity_snapshots (
                ts_ms, ts_iso, ledger, cash_balance, unrealized_pnl, equity,
                max_dd_pct, open_pairs, pending_makers, trades_count,
                total_fees, total_funding, maker_fills, maker_attempts, avg_leg_risk_bps
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts_ms,
                _ms_to_iso(ts_ms),
                str(snap["ledger"]),
                float(snap["cash_balance"]),
                float(snap["unrealized_pnl"]),
                float(snap["equity"]),
                float(snap["max_dd_pct"]),
                int(snap["open_pairs"]),
                int(snap["pending_makers"]),
                int(snap["trades_count"]),
                float(snap["total_fees"]),
                float(snap["total_funding"]),
                int(snap.get("maker_fills", 0)),
                int(snap.get("maker_attempts", 0)),
                float(snap.get("avg_leg_risk_bps", 0.0)),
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


def load_summary(db_path: Path = DB_PATH, recent_limit: int = 15) -> dict[str, Any]:
    if not db_path.exists():
        return {"exists": False, "ledgers": {}, "recent_trades": [], "maker_stats": {}, "runtime": {}}

    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        runtime_rows = conn.execute("SELECT key, value_json, updated_at FROM runtime_state").fetchall()
        runtime = {
            r["key"]: {"value": json.loads(r["value_json"]), "updated_at": r["updated_at"]}
            for r in runtime_rows
        }

        ledgers: dict[str, dict[str, Any]] = {}
        for name_row in conn.execute("SELECT DISTINCT ledger FROM equity_snapshots").fetchall():
            name = name_row["ledger"]
            row = conn.execute(
                "SELECT * FROM equity_snapshots WHERE ledger=? ORDER BY id DESC LIMIT 1",
                (name,),
            ).fetchone()
            if row:
                ledgers[name] = dict(row)

        recent_trades = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM trades ORDER BY id DESC LIMIT ?",
                (recent_limit,),
            ).fetchall()
        ]

        maker_rows = conn.execute(
            "SELECT phase, outcome, COUNT(*) AS cnt FROM maker_attempts GROUP BY phase, outcome"
        ).fetchall()
        maker_stats = {f"{r['phase']}:{r['outcome']}": int(r["cnt"]) for r in maker_rows}

    return {
        "exists": True,
        "ledgers": ledgers,
        "recent_trades": recent_trades,
        "maker_stats": maker_stats,
        "runtime": runtime,
    }
