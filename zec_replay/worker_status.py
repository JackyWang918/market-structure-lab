"""Process-independent status for the hourly monitor."""

import sqlite3
from pathlib import Path


def worker_lock_path(ledger: Path) -> Path:
    return ledger.with_name(f"{ledger.name}.worker")


def acquire_worker_lock(ledger: Path, *, create: bool) -> sqlite3.Connection | None:
    path = worker_lock_path(ledger).resolve()
    conn = sqlite3.connect(f"{path.as_uri()}?mode={'rwc' if create else 'rw'}", uri=True, timeout=1 if create else 0)
    try:
        # Reserve the separate worker file without locking the actual trading ledger.
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.Error as exc:
        conn.close()
        if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_BUSY:
            return None
        raise
    return conn


def worker_running(ledger: Path) -> bool:
    if not worker_lock_path(ledger).is_file():
        return False
    conn = acquire_worker_lock(ledger, create=False)
    if conn is None:
        return True
    conn.close()
    return False
