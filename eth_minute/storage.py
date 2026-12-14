import os
import sqlite3
from pathlib import Path

from .candles import MINUTE_MS
from .order_book import MAX_GAP_MS

DATA_DIR = Path(__file__).parent / "data"
CANDLE_SCHEMA = """
    open_time_ms INTEGER NOT NULL,
    open TEXT NOT NULL, high TEXT NOT NULL, low TEXT NOT NULL, close TEXT NOT NULL,
    volume_eth TEXT NOT NULL, volume_usdt TEXT NOT NULL, trade_count INTEGER NOT NULL,
    taker_buy_eth TEXT NOT NULL, taker_buy_usdt TEXT NOT NULL,
    taker_sell_eth TEXT NOT NULL, taker_sell_usdt TEXT NOT NULL
"""


def database_path() -> Path:
    return Path(os.environ.get("ETH_MINUTE_DB", DATA_DIR / "live.sqlite3"))


def open_database(path: Path, *, read_only: bool = False) -> sqlite3.Connection:
    if read_only:
        db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(path, timeout=15)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(f"""
                CREATE TABLE IF NOT EXISTS candles ({CANDLE_SCHEMA}, PRIMARY KEY (open_time_ms));
                CREATE TABLE IF NOT EXISTS current_candle (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1), event_time_ms INTEGER NOT NULL,
                    {CANDLE_SCHEMA}
                );
                CREATE TABLE IF NOT EXISTS book_samples (
                    bucket_ms INTEGER PRIMARY KEY, timestamp_ms INTEGER NOT NULL, session TEXT NOT NULL,
                    update_id INTEGER NOT NULL, levels_json TEXT NOT NULL,
                    bid_depth_usdt REAL NOT NULL, ask_depth_usdt REAL NOT NULL,
                    spread_bps REAL NOT NULL, depth_imbalance REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS trade_seconds (
                    bucket_ms INTEGER PRIMARY KEY,
                    taker_buy_usdt TEXT NOT NULL, taker_sell_usdt TEXT NOT NULL
                );
            """)
        except sqlite3.Error:
            db.close()
            raise
    db.row_factory = sqlite3.Row
    return db


def candle_window(db: sqlite3.Connection, minute: int, limit: int) -> list[sqlite3.Row]:
    rows = db.execute("SELECT * FROM candles WHERE open_time_ms <= ? ORDER BY open_time_ms DESC LIMIT ?",
                      (minute, limit)).fetchall()
    return rows[::-1]


def book_window(db: sqlite3.Connection, minute: int) -> list[sqlite3.Row]:
    return db.execute("""
        SELECT timestamp_ms, session, bid_depth_usdt, ask_depth_usdt, spread_bps, depth_imbalance, levels_json
        FROM book_samples WHERE bucket_ms BETWEEN ? AND ? ORDER BY bucket_ms
    """, (minute - MAX_GAP_MS, minute + MINUTE_MS + MAX_GAP_MS)).fetchall()


def book_summary_rows(rows: list[sqlite3.Row]) -> list[tuple]:
    return [tuple(row)[:-1] for row in rows]


def book_range(db: sqlite3.Connection, start: int, end: int) -> list[tuple]:
    return [tuple(row) for row in db.execute("""
        SELECT timestamp_ms, session, bid_depth_usdt, ask_depth_usdt, spread_bps, depth_imbalance
        FROM book_samples WHERE bucket_ms BETWEEN ? AND ? ORDER BY bucket_ms
    """, (start - MAX_GAP_MS, end + MAX_GAP_MS))]


def second_trades(db: sqlite3.Connection, minute: int) -> list[sqlite3.Row]:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'trade_seconds'").fetchone():
        return []
    return db.execute("SELECT * FROM trade_seconds WHERE bucket_ms >= ? AND bucket_ms < ? ORDER BY bucket_ms",
                      (minute, minute + MINUTE_MS)).fetchall()
