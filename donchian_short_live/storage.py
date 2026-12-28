"""1h 山寨破位纯空模拟盘 SQLite 持久化模块。"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import sqlite3

from .config import DB_PATH


@dataclass
class OpenPosition:
    symbol: str
    entry_price: float
    stop_price: float
    initial_stop_price: float
    lowest_price: float
    atr14: float
    notional_usd: float
    qty: float
    leverage: int
    margin_usd: float
    opened_at: str
    opened_bar_ms: int
    entry_vol_rank: int
    entry_vol_ratio: float
    entry_tbr: float
    funding_pnl_usd: float = 0.0
    last_mark_price: float = 0.0
    unrealized_pnl_usd: float = 0.0
    sl_order_id: str = ""


def open_db(path: Path = DB_PATH) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS open_positions (
            symbol TEXT PRIMARY KEY,
            entry_price REAL NOT NULL,
            stop_price REAL NOT NULL,
            initial_stop_price REAL NOT NULL,
            lowest_price REAL NOT NULL,
            atr14 REAL NOT NULL,
            notional_usd REAL NOT NULL,
            qty REAL NOT NULL,
            leverage INTEGER NOT NULL DEFAULT 5,
            margin_usd REAL NOT NULL DEFAULT 40.0,
            opened_at TEXT NOT NULL,
            opened_bar_ms INTEGER NOT NULL,
            entry_vol_rank INTEGER NOT NULL,
            entry_vol_ratio REAL NOT NULL,
            entry_tbr REAL NOT NULL,
            funding_pnl_usd REAL NOT NULL DEFAULT 0.0,
            last_mark_price REAL NOT NULL DEFAULT 0.0,
            unrealized_pnl_usd REAL NOT NULL DEFAULT 0.0,
            sl_order_id TEXT NOT NULL DEFAULT ''
        )
        """
    )
    cols = {r[1] for r in db.execute("PRAGMA table_info(open_positions)").fetchall()}
    if "sl_order_id" not in cols:
        db.execute("ALTER TABLE open_positions ADD COLUMN sl_order_id TEXT NOT NULL DEFAULT ''")
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS closed_trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            entry_price REAL NOT NULL,
            exit_price REAL NOT NULL,
            notional_usd REAL NOT NULL,
            qty REAL NOT NULL,
            opened_at TEXT NOT NULL,
            closed_at TEXT NOT NULL,
            hold_hours REAL NOT NULL,
            gross_pnl_usd REAL NOT NULL,
            funding_pnl_usd REAL NOT NULL,
            fee_usd REAL NOT NULL,
            net_pnl_usd REAL NOT NULL,
            net_pnl_pct REAL NOT NULL,
            reason TEXT NOT NULL,
            entry_vol_ratio REAL NOT NULL DEFAULT 0.0,
            entry_tbr REAL NOT NULL DEFAULT 0.0
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS scan_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_at TEXT NOT NULL,
            hour_key TEXT NOT NULL,
            pool_size INTEGER NOT NULL,
            vol_gate_allow INTEGER NOT NULL,
            vol_gate_source TEXT NOT NULL,
            vol_gate_reason TEXT NOT NULL,
            dvol REAL,
            rv7 REAL,
            signals_found INTEGER NOT NULL,
            opened_count INTEGER NOT NULL,
            closed_count INTEGER NOT NULL,
            open_count INTEGER NOT NULL,
            opened_detail TEXT NOT NULL,
            closed_detail TEXT NOT NULL,
            signal_detail TEXT NOT NULL,
            realized_pnl_usd REAL NOT NULL,
            unrealized_pnl_usd REAL NOT NULL,
            equity_usd REAL NOT NULL
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS state (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    return db


def load_open_positions(path: Path = DB_PATH) -> dict[str, OpenPosition]:
    with closing(open_db(path)) as db:
        rows = db.execute("SELECT * FROM open_positions ORDER BY opened_at, symbol").fetchall()
    return {
        r["symbol"]: OpenPosition(
            symbol=r["symbol"],
            entry_price=float(r["entry_price"]),
            stop_price=float(r["stop_price"]),
            initial_stop_price=float(r["initial_stop_price"]),
            lowest_price=float(r["lowest_price"]),
            atr14=float(r["atr14"]),
            notional_usd=float(r["notional_usd"]),
            qty=float(r["qty"]),
            leverage=int(r["leverage"]),
            margin_usd=float(r["margin_usd"]),
            opened_at=r["opened_at"],
            opened_bar_ms=int(r["opened_bar_ms"]),
            entry_vol_rank=int(r["entry_vol_rank"]),
            entry_vol_ratio=float(r["entry_vol_ratio"]),
            entry_tbr=float(r["entry_tbr"]),
            funding_pnl_usd=float(r["funding_pnl_usd"]),
            last_mark_price=float(r["last_mark_price"]),
            unrealized_pnl_usd=float(r["unrealized_pnl_usd"]),
            sl_order_id=str(r["sl_order_id"] or ""),
        )
        for r in rows
    }


def upsert_open_position(pos: OpenPosition, path: Path = DB_PATH) -> None:
    with closing(open_db(path)) as db:
        db.execute(
            """
            INSERT OR REPLACE INTO open_positions
            (symbol, entry_price, stop_price, initial_stop_price, lowest_price, atr14,
             notional_usd, qty, leverage, margin_usd, opened_at, opened_bar_ms,
             entry_vol_rank, entry_vol_ratio, entry_tbr,
             funding_pnl_usd, last_mark_price, unrealized_pnl_usd, sl_order_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                pos.symbol,
                pos.entry_price,
                pos.stop_price,
                pos.initial_stop_price,
                pos.lowest_price,
                pos.atr14,
                pos.notional_usd,
                pos.qty,
                pos.leverage,
                pos.margin_usd,
                pos.opened_at,
                pos.opened_bar_ms,
                pos.entry_vol_rank,
                pos.entry_vol_ratio,
                pos.entry_tbr,
                pos.funding_pnl_usd,
                pos.last_mark_price,
                pos.unrealized_pnl_usd,
                pos.sl_order_id,
            ),
        )
        db.commit()


def close_position_and_record(
    pos: OpenPosition,
    *,
    exit_price: float,
    closed_at: str,
    hold_hours: float,
    taker_fee_rate: float,
    reason: str,
    path: Path = DB_PATH,
) -> float:
    gross = (pos.entry_price - exit_price) * pos.qty
    fee = (pos.entry_price + exit_price) * pos.qty * taker_fee_rate
    net = gross + pos.funding_pnl_usd - fee
    net_pct = net / pos.notional_usd if pos.notional_usd > 0 else 0.0

    with closing(open_db(path)) as db:
        db.execute("DELETE FROM open_positions WHERE symbol = ?", (pos.symbol,))
        db.execute(
            """
            INSERT INTO closed_trades
            (symbol, entry_price, exit_price, notional_usd, qty, opened_at, closed_at,
             hold_hours, gross_pnl_usd, funding_pnl_usd, fee_usd, net_pnl_usd, net_pnl_pct,
             reason, entry_vol_ratio, entry_tbr)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                pos.symbol,
                pos.entry_price,
                exit_price,
                pos.notional_usd,
                pos.qty,
                pos.opened_at,
                closed_at,
                hold_hours,
                gross,
                pos.funding_pnl_usd,
                fee,
                net,
                net_pct,
                reason,
                pos.entry_vol_ratio,
                pos.entry_tbr,
            ),
        )
        db.commit()
    return net


def get_realized_summary(path: Path = DB_PATH) -> dict[str, float]:
    with closing(open_db(path)) as db:
        row = db.execute(
            """
            SELECT
                COUNT(*) AS cnt,
                COALESCE(SUM(CASE WHEN net_pnl_usd > 0 THEN 1 ELSE 0 END), 0) AS wins,
                COALESCE(SUM(CASE WHEN net_pnl_usd > 0 THEN net_pnl_usd ELSE 0.0 END), 0.0) AS win_sum,
                COALESCE(SUM(CASE WHEN net_pnl_usd < 0 THEN -net_pnl_usd ELSE 0.0 END), 0.0) AS loss_sum,
                COALESCE(SUM(gross_pnl_usd), 0.0) AS gross,
                COALESCE(SUM(funding_pnl_usd), 0.0) AS funding,
                COALESCE(SUM(fee_usd), 0.0) AS fee,
                COALESCE(SUM(net_pnl_usd), 0.0) AS net
            FROM closed_trades
            """
        ).fetchone()
    win_sum = float(row["win_sum"])
    loss_sum = float(row["loss_sum"])
    pf = (win_sum / loss_sum) if loss_sum > 1e-12 else (99.0 if win_sum > 0 else 0.0)
    return {
        "count": float(row["cnt"]),
        "wins": float(row["wins"]),
        "pf": pf,
        "gross": float(row["gross"]),
        "funding": float(row["funding"]),
        "fee": float(row["fee"]),
        "net": float(row["net"]),
    }


def record_scan_log(
    *,
    run_at: str,
    hour_key: str,
    pool_size: int,
    vol_gate_allow: bool,
    vol_gate_source: str,
    vol_gate_reason: str,
    dvol: float | None,
    rv7: float | None,
    signals_found: int,
    opened_count: int,
    closed_count: int,
    open_count: int,
    opened_detail: str,
    closed_detail: str,
    signal_detail: str,
    realized_pnl_usd: float,
    unrealized_pnl_usd: float,
    equity_usd: float,
    path: Path = DB_PATH,
) -> None:
    with closing(open_db(path)) as db:
        db.execute(
            """
            INSERT INTO scan_logs
            (run_at, hour_key, pool_size, vol_gate_allow, vol_gate_source, vol_gate_reason,
             dvol, rv7, signals_found, opened_count, closed_count, open_count,
             opened_detail, closed_detail, signal_detail,
             realized_pnl_usd, unrealized_pnl_usd, equity_usd)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_at,
                hour_key,
                pool_size,
                1 if vol_gate_allow else 0,
                vol_gate_source,
                vol_gate_reason,
                dvol,
                rv7,
                signals_found,
                opened_count,
                closed_count,
                open_count,
                opened_detail,
                closed_detail,
                signal_detail,
                realized_pnl_usd,
                unrealized_pnl_usd,
                equity_usd,
            ),
        )
        db.commit()


def get_state(key: str, default: str = "", path: Path = DB_PATH) -> str:
    with closing(open_db(path)) as db:
        row = db.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row else default


def set_state(key: str, value: str, path: Path = DB_PATH) -> None:
    with closing(open_db(path)) as db:
        db.execute("INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)", (key, value))
        db.commit()
