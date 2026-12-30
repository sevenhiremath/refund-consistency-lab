"""Demo stores. Each visitor gets a private one with sample orders in it.

The refund engine is the real one. Only the payment provider is pretend: it writes down
what it would have paid and moves no money.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone

from app.desk_store import DeskStore, new_refund_id
from app.domain.model import Delivery, Observation, RefundIntent
from app.provider import Answer, NoAnswer
from app.sender import MAX_TRIES, reference
from app.store import DEMO_STORE

NAME, EMAIL = "Kaaya Home", "hello@kaaya.example"
INDIA = timezone(timedelta(hours=5, minutes=30))
KEEP = 300

# Order, customer, item, rupees, days ago, time, and what the provider said and when.
SENT = (
    ("#2044", "Fatima Shaikh", "Cotton bedsheet, double", 2250, 1, "17:20", [("17:20", "pending")]),
    ("#2039", "Dev Malhotra", "Jute basket", 899, 1, "10:02", [("10:02", "pending")]),
    ("#2041", "Meera Nair", "Block print kurta, M", 1499, 2, "16:12",
     [("16:13", "failed"), ("18:40", "succeeded")]),
    ("#2036", "Arjun Rao", "Brass diya, set of 2", 640, 3, "11:05", []),
    ("#2030", "Kavya Reddy", "Hand woven rug, small", 3400, 4, "12:31", [("12:31", "succeeded")]),
    ("#2027", "Rohan Das", "Clay mug, set of 2", 560, 6, "15:48", [("15:49", "succeeded")]),
    ("#2019", "Sana Qureshi", "Table runner", 1180, 8, "09:40", [("09:41", "failed")]),
    ("#2015", "Ishaan Patil", "Cushion covers, set of 4", 1950, 11, "18:15", [("18:15", "succeeded")]),
    ("#2008", "Leela Thomas", "Incense holder", 725, 15, "13:07", [("13:08", "succeeded")]),
)
NOT_REFUNDED = (
    ("#2045", "Farhan Ali", "Coir doormat", 450, 1, "19:30"),
    ("#2046", "Anita Kulkarni", "Linen table cloth", 2799, 1, "20:10"),
    ("#2047", "Nikhil Bose", "Terracotta planter", 1299, 1, "21:45"),
)


class DemoProvider:
    """Pays everything it is asked to, once. It keeps its books in the database."""

    def __init__(self, store: DeskStore) -> None:
        self._db = store.db

    def pay(self, reference: str, amount_paise: int) -> Answer:
        with self._db.write() as conn:
            _write_down(conn, reference, "succeeded", amount_paise)
        return self.look_up(reference)

    def look_up(self, reference: str) -> Answer | None:
        with self._db.read() as conn:
            row = conn.execute(
                "SELECT status, amount_paise FROM demo_payouts WHERE reference = ?", (reference,)
            ).fetchone()
        if row is None:
            return None
        if row["status"] == "silent":
            raise NoAnswer("the demo provider stays silent about this one")
        return Answer(row["status"], row["amount_paise"])


def _write_down(conn, reference: str, status: str, amount_paise: int) -> None:
    conn.execute(
        """
        INSERT INTO demo_payouts (reference, run_id, status, amount_paise)
        VALUES (?, ?, ?, ?) ON CONFLICT (reference) DO NOTHING
        """,
        (reference, reference.partition(":")[0], status, amount_paise),
    )


def moment(days: int, clock: str) -> str:
    """A time in India some days ago, the way the database stores it."""
    day = datetime.now(INDIA).date() - timedelta(days=days)
    local = datetime.combine(day, time.fromisoformat(clock), INDIA)
    return local.astimezone(timezone.utc).isoformat(timespec="seconds")


def open_store(store: DeskStore) -> str:
    """A new demo store, filled in one go."""
    with store.db.write() as conn:
        store_id = store._add_demo_store(conn, NAME, EMAIL)
        shop = {"store_id": store_id, "kind": DEMO_STORE}
        for number, customer, item, rupees, days, clock in NOT_REFUNDED:
            store._add_order(
                conn, shop, number, customer, item, rupees * 100, at=moment(days, clock)
            )
        for number, customer, item, rupees, days, clock, answers in SENT:
            paise, sent = rupees * 100, moment(days, clock)
            run_id = store._add_order(conn, shop, number, customer, item, paise, at=sent)
            refund_id = new_refund_id()
            store._add_refund(
                conn, run_id, RefundIntent(refund_id, "pay", paise), "", None, at=sent
            )
            for count, (when, status) in enumerate(answers, 1):
                name = "send:%s:%d" % (refund_id, count)
                claim = Observation(name, refund_id, status, paise)
                store._ingest(
                    conn, run_id, "desk", Delivery(name, claim, "lookup"), at=moment(days, when)
                )
            # The unclear ones stay unclear, so there is something for a person to do.
            unclear = len(answers) != 1
            _write_down(
                conn, reference(run_id, refund_id), "silent" if unclear else answers[0][1], paise
            )
            conn.execute(
                "INSERT INTO sends (run_id, refund_id, state, tries, next_try_at)"
                " VALUES (?, ?, ?, ?, 0)",
                (run_id, refund_id, "done" if answers else "stuck", 1 if answers else MAX_TRIES),
            )
            if not answers:
                store._add_finding(
                    conn, run_id, "send_stuck:" + refund_id, "send_stuck", refund_id=refund_id,
                    event_id=None, detail="no usable answer after %d tries" % MAX_TRIES,
                    at=moment(days, "11:31"),
                )
    store.forget_old_demo_stores(KEEP)
    return store_id
