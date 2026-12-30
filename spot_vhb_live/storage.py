"""事务型 SQLite 状态存储（与旧 spot_VHB.state.sqlite3 100% 兼容）。"""

from __future__ import annotations

from contextlib import contextmanager
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from typing import Any

from .strategy import dec


class StateStore:
    """持仓状态、待核对意图与交易所订单去重在同一事务内原子提交。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS positions(
                    account TEXT,
                    coin TEXT,
                    payload TEXT,
                    PRIMARY KEY(account, coin)
                );
                CREATE TABLE IF NOT EXISTS pending(
                    account TEXT,
                    coin TEXT,
                    payload TEXT,
                    PRIMARY KEY(account, coin)
                );
                CREATE TABLE IF NOT EXISTS events(
                    id INTEGER PRIMARY KEY,
                    account TEXT,
                    coin TEXT,
                    kind TEXT,
                    payload TEXT,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS executions(
                    account TEXT,
                    coin TEXT,
                    order_id TEXT,
                    PRIMARY KEY(account, coin, order_id)
                );
                """
            )

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        try:
            db.execute("PRAGMA synchronous=FULL")
            with db:
                yield db
        finally:
            db.close()

    def read(self, account: str, coin: str, table: str = "positions") -> dict[str, Any] | None:
        if table not in ("positions", "pending"):
            raise ValueError("Invalid state table")
        with self.connect() as db:
            row = db.execute(
                f"SELECT payload FROM {table} WHERE account=? AND coin=?",
                (account, coin),
            ).fetchone()
        return json.loads(row[0]) if row else None

    def list_positions(self, account: str | None = None) -> list[tuple[str, str, dict[str, Any]]]:
        with self.connect() as db:
            if account is None:
                rows = db.execute(
                    "SELECT account, coin, payload FROM positions ORDER BY account, coin"
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT account, coin, payload FROM positions WHERE account=? ORDER BY coin",
                    (account,),
                ).fetchall()
        return [(acc, coin, json.loads(payload)) for acc, coin, payload in rows]

    def list_pending(self, account: str | None = None) -> list[tuple[str, str, dict[str, Any]]]:
        with self.connect() as db:
            if account is None:
                rows = db.execute(
                    "SELECT account, coin, payload FROM pending ORDER BY account, coin"
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT account, coin, payload FROM pending WHERE account=? ORDER BY coin",
                    (account,),
                ).fetchall()
        return [(acc, coin, json.loads(payload)) for acc, coin, payload in rows]

    def list_recent_events(
        self,
        account: str | None = None,
        limit: int = 15,
    ) -> list[dict[str, Any]]:
        with self.connect() as db:
            if account is None:
                rows = db.execute(
                    "SELECT id, account, coin, kind, payload, created_at FROM events ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT id, account, coin, kind, payload, created_at FROM events "
                    "WHERE account=? ORDER BY id DESC LIMIT ?",
                    (account, limit),
                ).fetchall()
        return [
            {
                "id": row[0],
                "account": row[1],
                "coin": row[2],
                "kind": row[3],
                "payload": json.loads(row[4]),
                "created_at": row[5],
            }
            for row in rows
        ]

    def save(self, account: str, coin: str, state: dict[str, Any], event: str | None = None) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO positions VALUES(?, ?, ?)",
                (account, coin, json.dumps(state)),
            )
            if event:
                db.execute(
                    "INSERT INTO events(account, coin, kind, payload) VALUES(?, ?, ?, ?)",
                    (account, coin, event, json.dumps(state)),
                )

    def account_cash(self, account: str) -> Decimal:
        with self.connect() as db:
            rows = db.execute(
                "SELECT payload FROM positions WHERE account=?",
                (account,),
            ).fetchall()
        return sum((dec(json.loads(row[0])["cash"]) for row in rows), Decimal(0))

    def prepare(self, account: str, coin: str, pending: dict[str, Any]) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT INTO pending VALUES(?, ?, ?)",
                (account, coin, json.dumps(pending)),
            )

    def reject(self, account: str, coin: str, pending: dict[str, Any], response: dict[str, Any]) -> None:
        """仅在交易所明确校验拒绝（确定未成交）时调用。"""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT payload FROM positions WHERE account=? AND coin=?",
                (account, coin),
            ).fetchone()
            state = json.loads(row[0])
            state["lastSignal"] = pending["signal"]
            db.execute(
                "UPDATE positions SET payload=? WHERE account=? AND coin=?",
                (json.dumps(state), account, coin),
            )
            db.execute(
                "INSERT INTO events(account, coin, kind, payload) VALUES(?, ?, ?, ?)",
                (account, coin, "rejected", json.dumps({"proposal": pending, "response": response})),
            )
            db.execute("DELETE FROM pending WHERE account=? AND coin=?", (account, coin))

    def finish(
        self,
        account: str,
        coin: str,
        state: dict[str, Any],
        order: dict[str, Any],
        pending: dict[str, Any],
    ) -> bool:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            key = (account, coin, str(order["orderId"]))
            if db.execute(
                "SELECT 1 FROM executions WHERE account=? AND coin=? AND order_id=?",
                key,
            ).fetchone():
                db.execute("DELETE FROM pending WHERE account=? AND coin=?", (account, coin))
                return False
            db.execute("INSERT INTO executions VALUES(?, ?, ?)", key)
            db.execute(
                "INSERT OR REPLACE INTO positions VALUES(?, ?, ?)",
                (account, coin, json.dumps(state)),
            )
            db.execute(
                "INSERT INTO events(account, coin, kind, payload) VALUES(?, ?, ?, ?)",
                (account, coin, "fill", json.dumps({"order": order, "proposal": pending})),
            )
            db.execute("DELETE FROM pending WHERE account=? AND coin=?", (account, coin))
        return True
