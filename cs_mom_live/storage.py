"""方向 2 模拟运行 SQLite 持久化模块。"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import sqlite3

from .config import DB_PATH


@dataclass
class OpenLeg:
    symbol: str
    side: str
    entry_price: float
    stop_price: float
    notional_usd: float
    qty: float
    opened_at: str
    entry_mom_14d: float
    entry_vol_rank: int
    leverage: int = 10
    margin_usd: float = 10.0
    funding_pnl_usd: float = 0.0
    last_mark_price: float = 0.0
    unrealized_pnl_usd: float = 0.0
    entry_order_id: str = ""
    sl_order_id: str = ""


def open_db(path: Path = DB_PATH) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS open_legs (
            symbol TEXT PRIMARY KEY,
            side TEXT NOT NULL,
            entry_price REAL NOT NULL,
            stop_price REAL NOT NULL,
            notional_usd REAL NOT NULL,
            qty REAL NOT NULL,
            opened_at TEXT NOT NULL,
            entry_mom_14d REAL NOT NULL,
            entry_vol_rank INTEGER NOT NULL,
            leverage INTEGER NOT NULL DEFAULT 10,
            margin_usd REAL NOT NULL DEFAULT 10.0,
            funding_pnl_usd REAL NOT NULL DEFAULT 0.0,
            last_mark_price REAL NOT NULL DEFAULT 0.0,
            unrealized_pnl_usd REAL NOT NULL DEFAULT 0.0,
            entry_order_id TEXT NOT NULL DEFAULT '',
            sl_order_id TEXT NOT NULL DEFAULT ''
        )
        """
    )
    # 兼容平滑迁移：为旧库补齐 leverage / margin_usd / entry_order_id / sl_order_id 列
    existing_cols = {r["name"] for r in db.execute("PRAGMA table_info(open_legs)").fetchall()}
    if "leverage" not in existing_cols:
        db.execute("ALTER TABLE open_legs ADD COLUMN leverage INTEGER NOT NULL DEFAULT 10")
    if "margin_usd" not in existing_cols:
        db.execute("ALTER TABLE open_legs ADD COLUMN margin_usd REAL NOT NULL DEFAULT 10.0")
    if "entry_order_id" not in existing_cols:
        db.execute("ALTER TABLE open_legs ADD COLUMN entry_order_id TEXT NOT NULL DEFAULT ''")
    if "sl_order_id" not in existing_cols:
        db.execute("ALTER TABLE open_legs ADD COLUMN sl_order_id TEXT NOT NULL DEFAULT ''")
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS closed_trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            entry_price REAL NOT NULL,
            exit_price REAL NOT NULL,
            notional_usd REAL NOT NULL,
            qty REAL NOT NULL,
            opened_at TEXT NOT NULL,
            closed_at TEXT NOT NULL,
            gross_pnl_usd REAL NOT NULL,
            funding_pnl_usd REAL NOT NULL,
            fee_usd REAL NOT NULL,
            net_pnl_usd REAL NOT NULL,
            net_pnl_pct REAL NOT NULL,
            reason TEXT NOT NULL
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS rebalance_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_at TEXT NOT NULL,
            slot_key TEXT NOT NULL,
            pool_size INTEGER NOT NULL,
            opened_count INTEGER NOT NULL,
            closed_count INTEGER NOT NULL,
            held_count INTEGER NOT NULL,
            opened_detail TEXT NOT NULL,
            closed_detail TEXT NOT NULL,
            skipped_funding TEXT NOT NULL,
            realized_pnl_usd REAL NOT NULL,
            unrealized_pnl_usd REAL NOT NULL,
            total_pnl_usd REAL NOT NULL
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


def load_open_legs(path: Path = DB_PATH) -> dict[str, OpenLeg]:
    with closing(open_db(path)) as db:
        rows = db.execute("SELECT * FROM open_legs ORDER BY side, symbol").fetchall()
    return {
        r["symbol"]: OpenLeg(
            symbol=r["symbol"],
            side=r["side"],
            entry_price=float(r["entry_price"]),
            stop_price=float(r["stop_price"]),
            notional_usd=float(r["notional_usd"]),
            qty=float(r["qty"]),
            opened_at=r["opened_at"],
            entry_mom_14d=float(r["entry_mom_14d"]),
            entry_vol_rank=int(r["entry_vol_rank"]),
            leverage=int(r["leverage"]),
            margin_usd=float(r["margin_usd"]),
            funding_pnl_usd=float(r["funding_pnl_usd"]),
            last_mark_price=float(r["last_mark_price"]),
            unrealized_pnl_usd=float(r["unrealized_pnl_usd"]),
            entry_order_id=str(r["entry_order_id"] or ""),
            sl_order_id=str(r["sl_order_id"] or ""),
        )
        for r in rows
    }


def upsert_open_leg(leg: OpenLeg, path: Path = DB_PATH) -> None:
    with closing(open_db(path)) as db:
        db.execute(
            """
            INSERT OR REPLACE INTO open_legs
            (symbol, side, entry_price, stop_price, notional_usd, qty, opened_at,
             entry_mom_14d, entry_vol_rank, leverage, margin_usd,
             funding_pnl_usd, last_mark_price, unrealized_pnl_usd,
             entry_order_id, sl_order_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                leg.symbol, leg.side, leg.entry_price, leg.stop_price,
                leg.notional_usd, leg.qty, leg.opened_at,
                leg.entry_mom_14d, leg.entry_vol_rank, leg.leverage, leg.margin_usd,
                leg.funding_pnl_usd, leg.last_mark_price, leg.unrealized_pnl_usd,
                leg.entry_order_id, leg.sl_order_id,
            ),
        )
        db.commit()


def close_leg_and_record(
    leg: OpenLeg,
    exit_price: float,
    closed_at: str,
    taker_fee_rate: float,
    reason: str,
    path: Path = DB_PATH,
) -> float:
    gross = (exit_price - leg.entry_price) * leg.qty if leg.side == "LONG" else (leg.entry_price - exit_price) * leg.qty
    fee = (leg.entry_price + exit_price) * leg.qty * taker_fee_rate
    net = gross + leg.funding_pnl_usd - fee
    net_pct = net / leg.notional_usd if leg.notional_usd > 0 else 0.0

    with closing(open_db(path)) as db:
        db.execute("DELETE FROM open_legs WHERE symbol = ?", (leg.symbol,))
        db.execute(
            """
            INSERT INTO closed_trades
            (symbol, side, entry_price, exit_price, notional_usd, qty, opened_at, closed_at,
             gross_pnl_usd, funding_pnl_usd, fee_usd, net_pnl_usd, net_pnl_pct, reason)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                leg.symbol, leg.side, leg.entry_price, exit_price, leg.notional_usd, leg.qty,
                leg.opened_at, closed_at, gross, leg.funding_pnl_usd, fee, net, net_pct, reason,
            ),
        )
        db.commit()
    return net


def trim_leg_and_record(
    leg: OpenLeg,
    trim_qty: float,
    exit_price: float,
    closed_at: str,
    taker_fee_rate: float,
    reason: str = "PROFIT_TRIM_2X",
    new_sl_order_id: str | None = None,
    path: Path = DB_PATH,
) -> float:
    """多头利润抽离记账：按比例拆分已实现盈亏与资费写入 closed_trades，并缩减 open_legs 持仓数量至底仓。"""
    if trim_qty <= 0 or leg.qty <= 0:
        return 0.0
    actual_trim = min(trim_qty, leg.qty)
    ratio = actual_trim / leg.qty
    trim_cost_notional = leg.notional_usd * ratio
    trim_funding = leg.funding_pnl_usd * ratio
    gross = (exit_price - leg.entry_price) * actual_trim if leg.side == "LONG" else (leg.entry_price - exit_price) * actual_trim
    fee = (leg.entry_price + exit_price) * actual_trim * taker_fee_rate
    net = gross + trim_funding - fee
    net_pct = net / trim_cost_notional if trim_cost_notional > 0 else 0.0

    rem_qty = max(0.0, leg.qty - actual_trim)
    rem_notional = max(0.0, leg.notional_usd - trim_cost_notional)
    rem_margin = rem_notional / max(1, leg.leverage)
    rem_funding = leg.funding_pnl_usd - trim_funding
    rem_unreal = (exit_price - leg.entry_price) * rem_qty if leg.side == "LONG" else (leg.entry_price - exit_price) * rem_qty
    sl_oid = leg.sl_order_id if new_sl_order_id is None else new_sl_order_id

    with closing(open_db(path)) as db:
        db.execute(
            """
            INSERT INTO closed_trades
            (symbol, side, entry_price, exit_price, notional_usd, qty, opened_at, closed_at,
             gross_pnl_usd, funding_pnl_usd, fee_usd, net_pnl_usd, net_pnl_pct, reason)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                leg.symbol, leg.side, leg.entry_price, exit_price, trim_cost_notional, actual_trim,
                leg.opened_at, closed_at, gross, trim_funding, fee, net, net_pct, reason,
            ),
        )
        db.execute(
            """
            UPDATE open_legs
            SET notional_usd = ?, qty = ?, margin_usd = ?, funding_pnl_usd = ?,
                last_mark_price = ?, unrealized_pnl_usd = ?, sl_order_id = ?
            WHERE symbol = ?
            """,
            (rem_notional, rem_qty, rem_margin, rem_funding, exit_price, rem_unreal, sl_oid, leg.symbol),
        )
        db.commit()

    leg.notional_usd = rem_notional
    leg.qty = rem_qty
    leg.margin_usd = rem_margin
    leg.funding_pnl_usd = rem_funding
    leg.last_mark_price = exit_price
    leg.unrealized_pnl_usd = rem_unreal
    leg.sl_order_id = sl_oid
    return net


def get_realized_summary(path: Path = DB_PATH) -> dict[str, float]:
    with closing(open_db(path)) as db:
        row = db.execute(
            """
            SELECT
                COUNT(*) AS cnt,
                COALESCE(SUM(CASE WHEN net_pnl_usd > 0 THEN 1 ELSE 0 END), 0) AS wins,
                COALESCE(SUM(gross_pnl_usd), 0.0) AS gross,
                COALESCE(SUM(funding_pnl_usd), 0.0) AS funding,
                COALESCE(SUM(fee_usd), 0.0) AS fee,
                COALESCE(SUM(net_pnl_usd), 0.0) AS net
            FROM closed_trades
            """
        ).fetchone()
    return {
        "count": float(row["cnt"]),
        "wins": float(row["wins"]),
        "gross": float(row["gross"]),
        "funding": float(row["funding"]),
        "fee": float(row["fee"]),
        "net": float(row["net"]),
    }


def record_rebalance_log(
    run_at: str,
    slot_key: str,
    pool_size: int,
    opened_detail: str,
    closed_detail: str,
    opened_count: int,
    closed_count: int,
    held_count: int,
    skipped_funding: str,
    realized_pnl_usd: float,
    unrealized_pnl_usd: float,
    path: Path = DB_PATH,
) -> None:
    with closing(open_db(path)) as db:
        db.execute(
            """
            INSERT INTO rebalance_logs
            (run_at, slot_key, pool_size, opened_count, closed_count, held_count,
             opened_detail, closed_detail, skipped_funding,
             realized_pnl_usd, unrealized_pnl_usd, total_pnl_usd)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_at, slot_key, pool_size, opened_count, closed_count, held_count,
                opened_detail, closed_detail, skipped_funding,
                realized_pnl_usd, unrealized_pnl_usd, realized_pnl_usd + unrealized_pnl_usd,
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
