"""Stores, orders and tracking links, saved next to the refund engine's own tables.

An order is one payment, so each order gets its own workspace. Everything about paying,
retrying and reviewing is still done by ``Store``. This file only adds who and what.
"""

from __future__ import annotations

import secrets
import uuid
from typing import Any

from app.domain.model import Payment, RefundIntent
from app.domain.rules import AdmissionResult
from app.integration import MAX_REFUNDS_PER_WORKSPACE
from app.store import DEMO_STORE, REAL, Store, _now

# The one store of a real server. Demo stores get a random ID instead.
MAIN_STORE = "main"

SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS stores (
        store_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        email TEXT NOT NULL,
        kind TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS orders (
        run_id TEXT PRIMARY KEY,
        store_id TEXT NOT NULL,
        number TEXT NOT NULL,
        customer TEXT NOT NULL,
        item TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE (store_id, number),
        FOREIGN KEY (run_id) REFERENCES runs (run_id),
        FOREIGN KEY (store_id) REFERENCES stores (store_id)
    )
    """,
    # A refund sent from the desk. Its ID cannot be guessed, because it is also the
    # address of the page the customer sees.
    """
    CREATE TABLE IF NOT EXISTS desk_refunds (
        refund_id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL,
        note TEXT NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY (run_id) REFERENCES orders (run_id),
        FOREIGN KEY (run_id, refund_id) REFERENCES refund_intents (run_id, refund_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_desk_refunds_order ON desk_refunds (run_id)",
    # The demo provider's own books. It moves no real money.
    """
    CREATE TABLE IF NOT EXISTS demo_payouts (
        reference TEXT PRIMARY KEY,
        run_id TEXT NOT NULL,
        status TEXT NOT NULL,
        amount_paise BIGINT NOT NULL
    )
    """,
)

# Every table that holds rows for a workspace, children first.
WORKSPACE_TABLES = (
    "demo_payouts", "desk_refunds", "orders", "decisions", "sends", "refund_states",
    "findings", "evidence", "deliveries", "refund_intents", "payments", "runs",
)

NEEDS_A_PERSON = "(s.status = 'review' OR (s.status = 'pending' AND q.state = 'stuck'))"

REFUNDS = """
    SELECT d.refund_id, d.run_id, d.note, d.created_at, o.store_id, o.number, o.customer,
           o.item, i.amount_paise, i.retry_of, s.status, s.reasons, q.state AS send,
           (SELECT n.refund_id FROM refund_intents n
            WHERE n.run_id = d.run_id AND n.retry_of = d.refund_id) AS retried_as
    FROM orders o
    JOIN desk_refunds d ON d.run_id = o.run_id
    JOIN refund_intents i ON i.run_id = d.run_id AND i.refund_id = d.refund_id
    JOIN refund_states s ON s.run_id = d.run_id AND s.refund_id = d.refund_id
    LEFT JOIN sends q ON q.run_id = d.run_id AND q.refund_id = d.refund_id
"""


def new_refund_id() -> str:
    return "rf_" + secrets.token_urlsafe(16)


class OrderExists(Exception):
    pass


class DeskStore(Store):
    def initialize(self) -> None:
        super().initialize()
        self.db.initialize(SCHEMA)

    # -- stores ----------------------------------------------------------

    def save_main_store(self, name: str, email: str) -> None:
        with self.db.write() as conn:
            conn.execute(
                """
                INSERT INTO stores (store_id, name, email, kind, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (store_id) DO UPDATE SET name = excluded.name, email = excluded.email
                """,
                (MAIN_STORE, name, email, REAL, _now()),
            )

    def _add_demo_store(self, conn: Any, name: str, email: str) -> str:
        store_id = secrets.token_urlsafe(24)
        conn.execute(
            "INSERT INTO stores (store_id, name, email, kind, created_at) VALUES (?, ?, ?, ?, ?)",
            (store_id, name, email, DEMO_STORE, _now()),
        )
        return store_id

    def shop(self, store_id: str) -> dict | None:
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM stores WHERE store_id = ?", (store_id,)).fetchone()
            return dict(row) if row else None

    def forget_old_demo_stores(self, keep: int) -> None:
        """Delete demo stores beyond the newest ``keep``. Real stores are never touched."""
        with self.db.read() as conn:
            old = conn.execute(
                "SELECT store_id FROM stores WHERE kind = ? ORDER BY created_at DESC, store_id"
                " LIMIT 20 OFFSET ?",
                (DEMO_STORE, keep),
            ).fetchall()
        for row in old:
            with self.db.write() as conn:
                runs = conn.execute(
                    "SELECT run_id FROM orders WHERE store_id = ?", (row["store_id"],)
                ).fetchall()
                for table in WORKSPACE_TABLES:
                    for run in runs:
                        conn.execute("DELETE FROM %s WHERE run_id = ?" % table, (run["run_id"],))
                conn.execute("DELETE FROM stores WHERE store_id = ?", (row["store_id"],))

    # -- orders ----------------------------------------------------------

    def add_order(
        self, shop: dict, number: str, customer: str, item: str, paid: int, payment_id: str = ""
    ) -> str:
        with self.db.write() as conn:
            return self._add_order(conn, shop, number, customer, item, paid, payment_id)

    def _add_order(
        self, conn: Any, shop: dict, number: str, customer: str, item: str, paid: int,
        payment_id: str = "", at: str = "",
    ) -> str:
        """The order, its workspace and its payment, all or nothing."""
        run_id = "ws_" + uuid.uuid4().hex[:12]
        self._insert_run(conn, run_id, "desk", shop["kind"], at)
        self._insert_payment(conn, run_id, Payment(payment_id or "pay", paid))
        added = conn.execute(
            """
            INSERT INTO orders (run_id, store_id, number, customer, item, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (store_id, number) DO NOTHING
            """,
            (run_id, shop["store_id"], number, customer, item, at or _now()),
        ).rowcount
        if not added:
            raise OrderExists()
        return run_id

    def open_orders(self, store_id: str, limit: int = 200) -> list[dict]:
        """Orders with money left to refund, newest first."""
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT o.number, o.customer, o.item, MAX(p.captured_paise) AS paid,
                       COALESCE(SUM(i.amount_paise), 0) AS reserved
                FROM orders o
                JOIN payments p ON p.run_id = o.run_id
                LEFT JOIN refund_intents i ON i.run_id = o.run_id AND i.retry_of IS NULL
                WHERE o.store_id = ?
                GROUP BY o.run_id, o.number, o.customer, o.item, o.created_at
                HAVING MAX(p.captured_paise) > COALESCE(SUM(i.amount_paise), 0)
                ORDER BY o.created_at DESC, o.number DESC LIMIT ?
                """,
                (store_id, limit),
            ).fetchall()
        return [{**dict(row), "left": int(row["paid"] - row["reserved"])} for row in rows]

    def order(self, store_id: str, number: str) -> dict | None:
        with self.db.read() as conn:
            row = conn.execute(
                """
                SELECT o.*, p.payment_id FROM orders o JOIN payments p ON p.run_id = o.run_id
                WHERE o.store_id = ? AND o.number = ?
                """,
                (store_id, number),
            ).fetchone()
            return dict(row) if row else None

    # -- refunds ---------------------------------------------------------

    def send_refund(
        self, run_id: str, refund: RefundIntent, note: str, send_at: float
    ) -> AdmissionResult:
        """Accept a refund, queue it and give it a tracking page, all or nothing."""
        with self.db.write(run_id) as conn:
            return self._add_refund(conn, run_id, refund, note, send_at)

    def _add_refund(
        self, conn: Any, run_id: str, refund: RefundIntent, note: str,
        send_at: float | None, at: str = "",
    ) -> AdmissionResult:
        result = self._admit(conn, run_id, refund, MAX_REFUNDS_PER_WORKSPACE, send_at)
        if result.accepted and result.reason == "accepted":
            conn.execute(
                "INSERT INTO desk_refunds (refund_id, run_id, note, created_at)"
                " VALUES (?, ?, ?, ?)",
                (refund.refund_id, run_id, note, at or _now()),
            )
        return result

    def refund(self, refund_id: str) -> dict | None:
        with self.db.read() as conn:
            row = conn.execute(REFUNDS + "WHERE d.refund_id = ?", (refund_id,)).fetchone()
            return dict(row) if row else None

    def refunds(self, store_id: str, limit: int = 200) -> list[dict]:
        """The newest refunds. Any that need a person come first, so none is cut off."""
        with self.db.read() as conn:
            rows = conn.execute(
                REFUNDS + "WHERE o.store_id = ? ORDER BY CASE WHEN " + NEEDS_A_PERSON
                + " THEN 0 ELSE 1 END, d.created_at DESC, d.refund_id LIMIT ?",
                (store_id, limit),
            ).fetchall()
            return [dict(row) for row in rows]

    def totals(self, store_id: str) -> list[dict]:
        """How many refunds, and how much money, in each state."""
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT s.status, q.state AS send, COUNT(*) AS count, SUM(i.amount_paise) AS paise
                FROM orders o
                JOIN desk_refunds d ON d.run_id = o.run_id
                JOIN refund_intents i ON i.run_id = d.run_id AND i.refund_id = d.refund_id
                JOIN refund_states s ON s.run_id = d.run_id AND s.refund_id = d.refund_id
                LEFT JOIN sends q ON q.run_id = d.run_id AND q.refund_id = d.refund_id
                WHERE o.store_id = ? GROUP BY s.status, q.state
                """,
                (store_id,),
            ).fetchall()
            return [dict(row) for row in rows]
