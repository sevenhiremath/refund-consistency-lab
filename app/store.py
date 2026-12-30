from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.db import open_database
from app.domain.model import (
    CANONICAL_PENDING,
    CANONICAL_REVIEW,
    Decision,
    Delivery,
    Observation,
    Payment,
    PaymentResult,
    RefundIntent,
)
from app.domain.rules import AdmissionResult, admit, settle

SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS runs (
        run_id TEXT PRIMARY KEY,
        provider TEXT NOT NULL,
        created_at TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'demo'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS payments (
        run_id TEXT NOT NULL,
        payment_id TEXT NOT NULL,
        captured_paise BIGINT NOT NULL CHECK (captured_paise > 0),
        currency TEXT NOT NULL,
        PRIMARY KEY (run_id, payment_id),
        FOREIGN KEY (run_id) REFERENCES runs (run_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS refund_intents (
        run_id TEXT NOT NULL,
        refund_id TEXT NOT NULL,
        payment_id TEXT NOT NULL,
        amount_paise BIGINT NOT NULL CHECK (amount_paise > 0),
        currency TEXT NOT NULL,
        retry_of TEXT,
        PRIMARY KEY (run_id, refund_id),
        FOREIGN KEY (run_id) REFERENCES runs (run_id),
        FOREIGN KEY (run_id, payment_id) REFERENCES payments (run_id, payment_id)
    )
    """,
    # One row per delivery attempt. Duplicates and conflicting payloads stay.
    """
    CREATE TABLE IF NOT EXISTS deliveries (
        run_id TEXT NOT NULL,
        provider TEXT NOT NULL,
        seq BIGINT NOT NULL,
        attempt_id TEXT NOT NULL,
        event_id TEXT NOT NULL,
        refund_id TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('pending', 'succeeded', 'failed')),
        amount_paise BIGINT NOT NULL CHECK (amount_paise > 0),
        currency TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT 'webhook' CHECK (source IN ('webhook', 'lookup')),
        accepted INTEGER NOT NULL CHECK (accepted IN (0, 1)),
        conflict INTEGER NOT NULL DEFAULT 0 CHECK (conflict IN (0, 1)),
        outcome TEXT NOT NULL,
        received_at TEXT NOT NULL,
        PRIMARY KEY (run_id, provider, attempt_id),
        UNIQUE (run_id, provider, seq),
        FOREIGN KEY (run_id) REFERENCES runs (run_id)
    )
    """,
    # At most one accepted claim per provider event in a run.
    """
    CREATE UNIQUE INDEX IF NOT EXISTS ux_deliveries_accepted_event
        ON deliveries (run_id, provider, event_id)
        WHERE accepted = 1
    """,
    """
    CREATE TABLE IF NOT EXISTS findings (
        run_id TEXT NOT NULL,
        finding_key TEXT NOT NULL,
        kind TEXT NOT NULL,
        refund_id TEXT,
        event_id TEXT,
        detail TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (run_id, finding_key),
        FOREIGN KEY (run_id) REFERENCES runs (run_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS refund_states (
        run_id TEXT NOT NULL,
        refund_id TEXT NOT NULL,
        status TEXT NOT NULL,
        confirmed_paise BIGINT NOT NULL,
        review_paise BIGINT NOT NULL,
        reasons TEXT NOT NULL,
        PRIMARY KEY (run_id, refund_id),
        FOREIGN KEY (run_id, refund_id) REFERENCES refund_intents (run_id, refund_id)
    )
    """,
    # The smallest set of claims that still gives the right answer. The deliveries
    # table keeps everything; this one stays small however often a message repeats.
    """
    CREATE TABLE IF NOT EXISTS evidence (
        run_id TEXT NOT NULL,
        event_id TEXT NOT NULL,
        refund_id TEXT NOT NULL,
        status TEXT NOT NULL,
        amount_paise BIGINT NOT NULL,
        currency TEXT NOT NULL,
        PRIMARY KEY (run_id, refund_id, status, amount_paise, currency, event_id),
        FOREIGN KEY (run_id) REFERENCES runs (run_id)
    )
    """,
    # One row per refund that this app sends itself. "tries" goes up, and is committed,
    # before the provider is asked. That is how a crash is noticed later.
    """
    CREATE TABLE IF NOT EXISTS sends (
        run_id TEXT NOT NULL,
        refund_id TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('open', 'done', 'stuck', 'cancelled')),
        tries BIGINT NOT NULL DEFAULT 0,
        next_try_at DOUBLE PRECISION NOT NULL,
        PRIMARY KEY (run_id, refund_id),
        FOREIGN KEY (run_id, refund_id) REFERENCES refund_intents (run_id, refund_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_sends_open ON sends (next_try_at) WHERE state = 'open'
    """,
    # What people decided. Rows are only ever added, so the history stays.
    """
    CREATE TABLE IF NOT EXISTS decisions (
        run_id TEXT NOT NULL,
        refund_id TEXT NOT NULL,
        seq BIGINT NOT NULL,
        verdict TEXT NOT NULL CHECK (verdict IN ('paid', 'not_paid')),
        reviewer TEXT NOT NULL,
        reason TEXT NOT NULL,
        seen TEXT NOT NULL,
        decided_at TEXT NOT NULL,
        PRIMARY KEY (run_id, refund_id, seq),
        FOREIGN KEY (run_id, refund_id) REFERENCES refund_intents (run_id, refund_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_refund_states_review
        ON refund_states (run_id) WHERE status = 'review'
    """,
    # Scheduler bookkeeping. The cursor advances in the same transaction as the
    # delivery it consumed, so a failed step does not eat a scheduled delivery.
    """
    CREATE TABLE IF NOT EXISTS run_state (
        run_id TEXT PRIMARY KEY,
        cursor BIGINT NOT NULL DEFAULT 0,
        tick BIGINT NOT NULL DEFAULT 0,
        action_seq BIGINT NOT NULL DEFAULT 0,
        fixture_name TEXT NOT NULL DEFAULT '',
        fixture_sha TEXT NOT NULL DEFAULT '',
        fixture_text TEXT NOT NULL DEFAULT '',
        FOREIGN KEY (run_id) REFERENCES runs (run_id)
    )
    """,
    # One ordered log for every logical action: a delivery or a provider lookup.
    # Replay follows this order, so timing and sequence are both reproducible.
    """
    CREATE TABLE IF NOT EXISTS run_actions (
        run_id TEXT NOT NULL,
        seq BIGINT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('delivery', 'lookup')),
        tick BIGINT NOT NULL,
        cursor BIGINT,
        subject TEXT NOT NULL,
        event_id TEXT,
        outcome TEXT NOT NULL,
        PRIMARY KEY (run_id, seq),
        FOREIGN KEY (run_id) REFERENCES runs (run_id)
    )
    """,
)

UPSERT_REFUND_STATE = """
    INSERT INTO refund_states (run_id, refund_id, status, confirmed_paise, review_paise, reasons)
    VALUES (?, ?, ?, ?, ?, ?)
    ON CONFLICT (run_id, refund_id) DO UPDATE SET
        status = excluded.status,
        confirmed_paise = excluded.confirmed_paise,
        review_paise = excluded.review_paise,
        reasons = excluded.reasons
"""


@dataclass(frozen=True)
class IngestResult:
    event_id: str
    outcome: str
    recorded: bool


@dataclass(frozen=True)
class SendJob:
    """One refund the sender now owns for a while."""

    run_id: str
    refund_id: str
    amount_paise: int
    tries: int
    # False when new evidence means paying could be wrong. Looking up is still fine.
    may_pay: bool


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# What a workspace is for. The real provider is only ever asked about REAL ones.
REAL = "integration"
DEMO_STORE = "demo_store"


class Store:
    """Saves deliveries, evidence and results for every workspace.

    Every write takes the workspace lock before its first read. That is what makes
    "check, then insert" safe when two requests arrive together.
    """

    def __init__(self, target: Path | str) -> None:
        self.target = target
        self.db = open_database(target)

    def initialize(self) -> None:
        self.db.initialize(SCHEMA)
        # After the upgrade, because an older table has no retry_of column. The rules
        # already refuse a second retry. The database refuses it too.
        self.db.initialize(
            (
                """
                CREATE UNIQUE INDEX IF NOT EXISTS ux_refund_intents_retry_of
                    ON refund_intents (run_id, retry_of)
                    WHERE retry_of IS NOT NULL
                """,
            )
        )

    def close(self) -> None:
        self.db.close()

    # -- setup -----------------------------------------------------------

    def _insert_run(
        self, conn: Any, run_id: str, provider: str, kind: str, at: str = ""
    ) -> None:
        conn.execute(
            """
            INSERT INTO runs (run_id, provider, created_at, kind)
            VALUES (?, ?, ?, ?)
            """,
            (run_id, provider, at or _now(), kind),
        )

    def _insert_run_state(self, conn: Any, run_id: str, **fixture) -> None:
        conn.execute(
            """
            INSERT INTO run_state
                (run_id, cursor, tick, fixture_name, fixture_sha, fixture_text)
            VALUES (?, 0, 0, ?, ?, ?)
            """,
            (
                run_id,
                fixture.get("fixture_name", ""),
                fixture.get("fixture_sha", ""),
                fixture.get("fixture_text", ""),
            ),
        )

    def _insert_payment(
        self, conn: Any, run_id: str, payment: Payment
    ) -> None:
        conn.execute(
            """
            INSERT INTO payments (run_id, payment_id, captured_paise, currency)
            VALUES (?, ?, ?, ?)
            """,
            (run_id, payment.payment_id, payment.captured_paise, payment.currency),
        )

    def create_run(
        self,
        run_id: str,
        provider: str,
        *,
        fixture_name: str = "",
        fixture_sha: str = "",
        fixture_text: str = "",
        kind: str = "demo",
    ) -> None:
        with self.db.write(run_id) as conn:
            self._insert_run(conn, run_id, provider, kind)
            self._insert_run_state(
                conn,
                run_id,
                fixture_name=fixture_name,
                fixture_sha=fixture_sha,
                fixture_text=fixture_text,
            )

    def add_payment(self, run_id: str, payment: Payment) -> None:
        with self.db.write(run_id) as conn:
            self._insert_payment(conn, run_id, payment)

    def create_workspace(
        self, run_id: str, provider: str, payment: Payment
    ) -> None:
        """A fixture free workspace and its payment in one transaction.

        create_run and add_payment each open their own transaction, which is fine for
        a demo that only ever adds fixture data. An integration workspace must never
        exist without its payment, so both rows commit together or neither does.
        """
        with self.db.write(run_id) as conn:
            self._insert_run(conn, run_id, provider, REAL)
            self._insert_run_state(conn, run_id)
            self._insert_payment(conn, run_id, payment)

    def run_info(self, run_id: str) -> dict:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT run_id, provider, kind FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        if row is None:
            raise ValueError("unknown run %r" % (run_id,))
        return dict(row)

    def run_kind(self, run_id: str) -> str:
        return self.run_info(run_id)["kind"]

    def event_delivery_count(self, run_id: str, event_id: str) -> int:
        """How many deliveries of one provider event have been recorded."""
        with self.db.read() as conn:
            return conn.execute(
                "SELECT COUNT(*) AS n FROM deliveries WHERE run_id = ? AND event_id = ?",
                (run_id, event_id),
            ).fetchone()["n"]

    def refund_exists(self, run_id: str, refund_id: str) -> bool:
        with self.db.read() as conn:
            return (
                conn.execute(
                    "SELECT 1 FROM refund_intents WHERE run_id = ? AND refund_id = ?",
                    (run_id, refund_id),
                ).fetchone()
                is not None
            )

    def run_payments(self, run_id: str) -> tuple[Payment, ...]:
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT payment_id, captured_paise, currency
                FROM payments WHERE run_id = ? ORDER BY payment_id
                """,
                (run_id,),
            ).fetchall()
            return tuple(
                Payment(row["payment_id"], row["captured_paise"], row["currency"])
                for row in rows
            )

    # -- admission -------------------------------------------------------

    def admit(
        self,
        run_id: str,
        refund: RefundIntent,
        max_refunds: int | None = None,
        send_at: float | None = None,
    ) -> AdmissionResult:
        """Admit a refund inside one write transaction.

        The cap check and the insert share the transaction and the transaction holds
        the write lock first, so two concurrent requests cannot both read 400 of
        1000 and both admit 600.

        The refund count limit is checked here too, inside the same transaction and
        before the insert. Checking it in the caller would let two concurrent
        registrations both pass and leave the workspace one over the limit. An
        identical retry is still admitted, because the domain returns
        ``already_admitted`` before the count is considered.

        With ``send_at`` the refund is also queued for sending, in the same
        transaction. Only a new refund is ever queued. Repeating an old request cannot
        start a payment, because the caller may have sent that refund already.
        """
        with self.db.write(run_id) as conn:
            return self._admit(conn, run_id, refund, max_refunds, send_at)

    def _admit(
        self,
        conn: Any,
        run_id: str,
        refund: RefundIntent,
        max_refunds: int | None = None,
        send_at: float | None = None,
    ) -> AdmissionResult:
        row = conn.execute(
            "SELECT captured_paise, currency FROM payments WHERE run_id = ? AND payment_id = ?",
            (run_id, refund.payment_id),
        ).fetchone()
        if row is None:
            return AdmissionResult(False, "unknown_payment", ())

        payment = Payment(refund.payment_id, row["captured_paise"], row["currency"])
        intents = self._intents(conn, run_id)
        # A retry is judged on the evidence as it stands under the write lock, so
        # a late success cannot slip in between the check and the insert.
        deliveries = self._deliveries(conn, run_id) if refund.retry_of else ()
        decisions = self._decisions(conn, run_id) if refund.retry_of else ()
        result = admit(payment, intents, refund, deliveries, decisions)

        if result.accepted and result.reason == "accepted":
            existing = len(
                [i for i in intents if i.payment_id == payment.payment_id]
            )
            if max_refunds is not None and existing >= max_refunds:
                return AdmissionResult(
                    False, "refund_limit_reached", tuple(intents)
                )
            conn.execute(
                """
                INSERT INTO refund_intents
                    (run_id, refund_id, payment_id, amount_paise, currency, retry_of)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    refund.refund_id,
                    refund.payment_id,
                    refund.amount_paise,
                    refund.currency,
                    refund.retry_of,
                ),
            )
            # An admitted refund has a result from the moment it exists, so a
            # refund with no notifications still reads as pending rather than
            # missing.
            self._apply_projections(conn, run_id)
            if send_at is not None:
                conn.execute(
                    """
                    INSERT INTO sends (run_id, refund_id, state, next_try_at)
                    VALUES (?, ?, 'open', ?)
                    """,
                    (run_id, refund.refund_id, send_at),
                )
        return result

    # -- sending ---------------------------------------------------------

    def claim_send(
        self, now: float, hold_until: float, kind: str = REAL
    ) -> SendJob | None:
        """Take the next refund that is due and save that we are about to ask.

        The evidence is read again here. A retry may have been approved an hour ago, and
        its original may have worked since. Then the retry waits instead of paying.

        Only workspaces of this ``kind`` are looked at, so a real provider is never asked
        to pay a demo refund.
        """
        while True:
            with self.db.read() as conn:
                due = conn.execute(
                    """
                    SELECT s.run_id, s.refund_id FROM sends s
                    JOIN runs r ON r.run_id = s.run_id AND r.kind = ?
                    WHERE s.state = 'open' AND s.next_try_at <= ?
                    ORDER BY s.next_try_at LIMIT 1
                    """,
                    (kind, now),
                ).fetchone()
            if due is None:
                return None
            run_id, refund_id = due["run_id"], due["refund_id"]
            with self.db.write(run_id) as conn:
                row = conn.execute(
                    """
                    SELECT s.tries, i.amount_paise, r.status
                    FROM sends s
                    JOIN refund_intents i
                        ON i.run_id = s.run_id AND i.refund_id = s.refund_id
                    JOIN refund_states r
                        ON r.run_id = s.run_id AND r.refund_id = s.refund_id
                    WHERE s.run_id = ? AND s.refund_id = ?
                        AND s.state = 'open' AND s.next_try_at <= ?
                    """,
                    (run_id, refund_id, now),
                ).fetchone()
                if row is None:
                    continue  # another sender took it first
                if row["tries"] == 0 and row["status"] != CANONICAL_PENDING:
                    # Never sent, and no longer safe to send. In review it waits for a
                    # person. Already settled, there is nothing left to send.
                    waiting = row["status"] == CANONICAL_REVIEW
                    self._set_send(
                        conn, run_id, refund_id, "open" if waiting else "cancelled", 0, hold_until
                    )
                    continue
                tries = row["tries"] + 1
                self._set_send(conn, run_id, refund_id, "open", tries, hold_until)
                return SendJob(
                    run_id,
                    refund_id,
                    row["amount_paise"],
                    tries,
                    may_pay=row["status"] == CANONICAL_PENDING,
                )

    def postpone_send(self, job: SendJob, until: float) -> None:
        with self.db.write(job.run_id) as conn:
            conn.execute(
                """
                UPDATE sends SET next_try_at = ?
                WHERE run_id = ? AND refund_id = ? AND state = 'open' AND tries = ?
                """,
                (until, job.run_id, job.refund_id, job.tries),
            )

    def give_up_send(self, job: SendJob, why: str) -> None:
        """Stop trying and leave a finding, so a person sees it."""
        with self.db.write(job.run_id) as conn:
            changed = conn.execute(
                """
                UPDATE sends SET state = 'stuck'
                WHERE run_id = ? AND refund_id = ? AND state = 'open' AND tries = ?
                """,
                (job.run_id, job.refund_id, job.tries),
            ).rowcount
            if changed:
                self._add_finding(
                    conn,
                    job.run_id,
                    "send_stuck:%s" % job.refund_id,
                    "send_stuck",
                    refund_id=job.refund_id,
                    event_id=None,
                    detail="no usable answer after %d tries, last: %s" % (job.tries, why),
                )

    def save_answer(
        self,
        run_id: str,
        refund_id: str,
        name: str,
        status: str,
        amount_paise: int,
        *,
        finish_send: bool = False,
    ) -> IngestResult:
        """Record what the provider told us directly, and close the send with it."""
        provider = self.run_info(run_id)["provider"]
        claim = Observation(name, refund_id, status, amount_paise)
        with self.db.write(run_id) as conn:
            result = self._ingest(conn, run_id, provider, Delivery(name, claim, "lookup"))
            if finish_send:
                conn.execute(
                    "UPDATE sends SET state = 'done' WHERE run_id = ? AND refund_id = ?",
                    (run_id, refund_id),
                )
            return result

    def _set_send(
        self, conn: Any, run_id: str, refund_id: str, state: str, tries: int, until: float
    ) -> None:
        conn.execute(
            """
            UPDATE sends SET state = ?, tries = ?, next_try_at = ?
            WHERE run_id = ? AND refund_id = ?
            """,
            (state, tries, until, run_id, refund_id),
        )

    def send_states(self, run_id: str) -> dict[str, str]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT refund_id, state FROM sends WHERE run_id = ?", (run_id,)
            ).fetchall()
        return {row["refund_id"]: row["state"] for row in rows}

    # -- decisions by a person --------------------------------------------

    def decide(self, run_id: str, payment_id: str, decision: Decision) -> str:
        """Save a person's decision, or say why it cannot be saved.

        Returns "saved", "not_waiting" when nobody needs to decide this refund, or
        "evidence_changed" when something new arrived after they opened the page.
        """
        with self.db.write(run_id) as conn:
            payment = self._payment(conn, run_id, payment_id)
            row = self._settle(conn, run_id, payment).row(decision.refund_id)
            sending = conn.execute(
                "SELECT state FROM sends WHERE run_id = ? AND refund_id = ?",
                (run_id, decision.refund_id),
            ).fetchone()
            stuck = sending is not None and sending["state"] == "stuck"
            if row.status != CANONICAL_REVIEW and not (
                stuck and row.status == CANONICAL_PENDING
            ):
                return "not_waiting"
            if row.mark != decision.seen:
                return "evidence_changed"
            seq = conn.execute(
                """
                SELECT COALESCE(MAX(seq), 0) + 1 AS next FROM decisions
                WHERE run_id = ? AND refund_id = ?
                """,
                (run_id, decision.refund_id),
            ).fetchone()["next"]
            conn.execute(
                """
                INSERT INTO decisions
                    (run_id, refund_id, seq, verdict, reviewer, reason, seen, decided_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    decision.refund_id,
                    seq,
                    decision.verdict,
                    decision.reviewer,
                    decision.reason,
                    decision.seen,
                    _now(),
                ),
            )
            # The person has answered for this refund, so the app must not pay it now.
            conn.execute(
                """
                UPDATE sends SET state = 'cancelled'
                WHERE run_id = ? AND refund_id = ? AND state IN ('open', 'stuck')
                """,
                (run_id, decision.refund_id),
            )
            self._apply_projections(conn, run_id)
            return "saved"

    def waiting_for_a_person(self, limit: int = 100) -> tuple[dict, ...]:
        """Every real refund somebody has to look at, oldest workspace first."""
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT s.run_id, s.refund_id, s.status, s.reasons, i.payment_id,
                       i.amount_paise, q.state AS send
                FROM refund_states s
                JOIN runs r ON r.run_id = s.run_id AND r.kind = 'integration'
                JOIN refund_intents i
                    ON i.run_id = s.run_id AND i.refund_id = s.refund_id
                LEFT JOIN sends q ON q.run_id = s.run_id AND q.refund_id = s.refund_id
                WHERE s.status = 'review' OR (q.state = 'stuck' AND s.status = 'pending')
                ORDER BY r.created_at, s.run_id, s.refund_id
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return tuple(dict(row) for row in rows)

    def what_was_said(self, run_id: str, refund_id: str) -> tuple[dict, ...]:
        """Each different message about a refund, and how many times it arrived."""
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT event_id, status, amount_paise, currency, source,
                       COUNT(*) AS times, MIN(received_at) AS first_at, MIN(seq) AS first_seq
                FROM deliveries WHERE run_id = ? AND refund_id = ?
                GROUP BY event_id, status, amount_paise, currency, source
                ORDER BY first_seq LIMIT 100
                """,
                (run_id, refund_id),
            ).fetchall()
            return tuple(dict(row) for row in rows)

    def decision_history(self, run_id: str, refund_id: str) -> tuple[dict, ...]:
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT verdict, reviewer, reason, decided_at FROM decisions
                WHERE run_id = ? AND refund_id = ? ORDER BY seq
                """,
                (run_id, refund_id),
            ).fetchall()
            return tuple(dict(row) for row in rows)

    # -- delivery processing ---------------------------------------------

    def ingest(self, run_id: str, provider: str, delivery: Delivery) -> IngestResult:
        """Record one delivery and its result in a single transaction.

        Either the delivery row, its findings and both projections commit, or none
        of them do and the caller can retry with the same identities.
        """
        with self.db.write(run_id) as conn:
            return self._ingest(conn, run_id, provider, delivery)

    def _ingest(
        self,
        conn: Any,
        run_id: str,
        provider: str,
        delivery: Delivery,
        at: str = "",
    ) -> IngestResult:
        run = conn.execute(
            "SELECT provider FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        if run is None:
            raise ValueError("unknown run %r" % (run_id,))
        if run["provider"] != provider:
            raise ValueError(
                "provider %r does not belong to run %r" % (provider, run_id)
            )

        observation = delivery.observation

        # Transport retry: the same attempt id is the same delivery. Return what was
        # recorded and change nothing, so the naive side does not count it twice.
        # The claim is compared first: an attempt id reused with different content is
        # not a retry, and treating it as one would drop evidence silently.
        recorded = conn.execute(
            """
            SELECT attempt_id, event_id, refund_id, status, amount_paise, currency,
                   outcome
            FROM deliveries
            WHERE run_id = ? AND provider = ? AND attempt_id = ?
            """,
            (run_id, provider, delivery.attempt_id),
        ).fetchone()
        if recorded is not None:
            stored_claim = (
                recorded["event_id"],
                recorded["refund_id"],
                recorded["status"],
                recorded["amount_paise"],
                recorded["currency"],
            )
            incoming_claim = (
                observation.event_id,
                observation.refund_id,
                observation.status,
                observation.amount_paise,
                observation.currency,
            )
            if incoming_claim == stored_claim:
                return IngestResult(
                    observation.event_id, recorded["outcome"], recorded=False
                )
            # Same attempt id, different claim. The original row is left untouched,
            # the incoming claim is kept as finding evidence, and neither projection
            # sees it, so no total moves.
            #
            # The key carries the claim itself, so a second, different conflict gets
            # its own finding instead of overwriting the first. Repeating an
            # identical claim produces the same key and stays idempotent.
            claim_digest = hashlib.sha256(repr(incoming_claim).encode("utf-8")).hexdigest()[:12]
            self._add_finding(
                conn,
                run_id,
                "attempt_conflict:%s:%s" % (delivery.attempt_id, claim_digest),
                "attempt_identity_conflict",
                refund_id=observation.refund_id,
                event_id=observation.event_id,
                detail="attempt id %s reused with a different claim: stored %r, received %r"
                % (delivery.attempt_id, stored_claim, incoming_claim),
            )
            return IngestResult(
                observation.event_id, "attempt_conflict", recorded=True
            )

        accepted_row = conn.execute(
            """
            SELECT attempt_id, refund_id, status, amount_paise, currency
            FROM deliveries
            WHERE run_id = ? AND provider = ? AND event_id = ? AND accepted = 1
            """,
            (run_id, provider, observation.event_id),
        ).fetchone()

        conflict = 0
        if accepted_row is None:
            accepted = 1
            event_outcome = "accepted"
        else:
            same_claim = (
                accepted_row["refund_id"] == observation.refund_id
                and accepted_row["status"] == observation.status
                and accepted_row["amount_paise"] == observation.amount_paise
                and accepted_row["currency"] == observation.currency
            )
            accepted = 0
            if same_claim:
                event_outcome = "duplicate_event"
            else:
                # Keep both payloads: this row holds the variant, the accepted row
                # keeps the original, and both are marked conflicted.
                event_outcome = "conflicting_payload"
                conflict = 1
                conn.execute(
                    """
                    UPDATE deliveries SET conflict = 1
                    WHERE run_id = ? AND provider = ? AND event_id = ? AND accepted = 1
                    """,
                    (run_id, provider, observation.event_id),
                )

        refund_known = (
            conn.execute(
                "SELECT 1 FROM refund_intents WHERE run_id = ? AND refund_id = ?",
                (run_id, observation.refund_id),
            ).fetchone()
            is not None
        )
        outcome = event_outcome if refund_known else "unknown_refund"

        seq = conn.execute(
            """
            SELECT COALESCE(MAX(seq), 0) + 1 AS next
            FROM deliveries WHERE run_id = ? AND provider = ?
            """,
            (run_id, provider),
        ).fetchone()["next"]

        conn.execute(
            """
            INSERT INTO deliveries (
                run_id, provider, seq, attempt_id, event_id, refund_id,
                status, amount_paise, currency, source, accepted, conflict, outcome, received_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                provider,
                seq,
                delivery.attempt_id,
                observation.event_id,
                observation.refund_id,
                observation.status,
                observation.amount_paise,
                observation.currency,
                delivery.origin,
                accepted,
                conflict,
                outcome,
                at or _now(),
            ),
        )

        if accepted:
            self._keep_evidence(conn, run_id, observation, refund_known)
        elif conflict:
            # The event contradicts itself, so both of its claims now matter, even if
            # the first one was left out earlier as nothing new.
            first = Observation(
                observation.event_id,
                accepted_row["refund_id"],
                accepted_row["status"],
                accepted_row["amount_paise"],
                accepted_row["currency"],
            )
            self._insert_evidence(conn, run_id, first)
            self._insert_evidence(conn, run_id, observation)

        if not refund_known:
            self._add_finding(
                conn,
                run_id,
                "unknown_refund:%s" % observation.refund_id,
                "unknown_refund",
                refund_id=observation.refund_id,
                event_id=observation.event_id,
                detail="delivery for a refund that was never admitted",
            )
        if conflict:
            self._add_finding(
                conn,
                run_id,
                "event_conflict:%s" % observation.event_id,
                "event_identity_conflict",
                refund_id=None,
                event_id=observation.event_id,
                detail="one event id carried different claims",
            )

        if accepted or conflict:
            # A plain repeat adds no evidence, so the results cannot change.
            self._apply_projections(conn, run_id)
        return IngestResult(observation.event_id, outcome, recorded=True)

    def _keep_evidence(
        self, conn: Any, run_id: str, claim: Observation, refund_known: bool
    ) -> None:
        """Keep a claim only if it says something new about its refund.

        The rules look at which things were said, not how often. Ten different events
        that all say "R1 succeeded with 300" give the same answer as one, so one is
        kept. This is what stops a long history from slowing every new delivery down.
        """
        if refund_known:
            seen = conn.execute(
                """
                SELECT 1 FROM evidence
                WHERE run_id = ? AND refund_id = ? AND status = ?
                    AND amount_paise = ? AND currency = ?
                LIMIT 1
                """,
                (run_id, claim.refund_id, claim.status, claim.amount_paise, claim.currency),
            ).fetchone()
            if seen is not None:
                return
        self._insert_evidence(conn, run_id, claim)

    def _insert_evidence(self, conn: Any, run_id: str, claim: Observation) -> None:
        conn.execute(
            """
            INSERT INTO evidence
                (run_id, event_id, refund_id, status, amount_paise, currency)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT DO NOTHING
            """,
            (
                run_id,
                claim.event_id,
                claim.refund_id,
                claim.status,
                claim.amount_paise,
                claim.currency,
            ),
        )

    def _add_finding(
        self,
        conn: Any,
        run_id: str,
        key: str,
        kind: str,
        *,
        refund_id: str | None,
        event_id: str | None,
        detail: str,
        at: str = "",
    ) -> None:
        conn.execute(
            """
            INSERT INTO findings
                (run_id, finding_key, kind, refund_id, event_id, detail, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (run_id, finding_key) DO UPDATE SET
                kind = excluded.kind,
                detail = excluded.detail
            """,
            (run_id, key, kind, refund_id, event_id, detail, at or _now()),
        )

    def _apply_projections(self, conn: Any, run_id: str) -> None:
        """Save the results that changed, inside the caller's transaction."""
        stored = {
            row["refund_id"]: (
                row["status"],
                row["confirmed_paise"],
                row["review_paise"],
                row["reasons"],
            )
            for row in conn.execute(
                "SELECT * FROM refund_states WHERE run_id = ?", (run_id,)
            ).fetchall()
        }
        for payment in self._payments(conn, run_id):
            for row in self._settle(conn, run_id, payment).rows:
                values = (
                    row.status,
                    row.confirmed_paise,
                    row.review_paise,
                    ",".join(row.reasons),
                )
                if stored.get(row.refund_id) != values:
                    conn.execute(UPSERT_REFUND_STATE, (run_id, row.refund_id, *values))

    def run_state(self, run_id: str) -> dict:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM run_state WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row is None:
                raise ValueError("unknown run %r" % (run_id,))
            return dict(row)

    # -- reads -----------------------------------------------------------

    def result(self, run_id: str, payment_id: str) -> PaymentResult:
        with self.db.read() as conn:
            return self._settle(conn, run_id, self._payment(conn, run_id, payment_id))

    def _settle(self, conn: Any, run_id: str, payment: Payment) -> PaymentResult:
        return settle(
            payment,
            self._intents(conn, run_id),
            self._evidence(conn, run_id),
            self._decisions(conn, run_id),
        )

    def refund_states(self, run_id: str) -> dict[str, dict]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM refund_states WHERE run_id = ? ORDER BY refund_id",
                (run_id,),
            ).fetchall()
            return {row["refund_id"]: dict(row) for row in rows}

    def finding_keys(self, run_id: str) -> tuple[str, ...]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT finding_key FROM findings WHERE run_id = ? ORDER BY finding_key",
                (run_id,),
            ).fetchall()
            return tuple(row["finding_key"] for row in rows)

    def findings(self, run_id: str) -> tuple[dict, ...]:
        """Full finding rows, including the retained evidence in detail."""
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT finding_key, kind, refund_id, event_id, detail, created_at
                FROM findings WHERE run_id = ? ORDER BY finding_key
                """,
                (run_id,),
            ).fetchall()
            return tuple(dict(row) for row in rows)

    def refund_count(self, run_id: str) -> int:
        with self.db.read() as conn:
            return conn.execute(
                "SELECT COUNT(*) AS n FROM refund_intents WHERE run_id = ?", (run_id,)
            ).fetchone()["n"]

    # -- row mapping -----------------------------------------------------

    def _payments(self, conn: Any, run_id: str) -> tuple[Payment, ...]:
        rows = conn.execute(
            "SELECT payment_id, captured_paise, currency FROM payments WHERE run_id = ?",
            (run_id,),
        ).fetchall()
        return tuple(
            Payment(row["payment_id"], row["captured_paise"], row["currency"])
            for row in rows
        )

    def _payment(self, conn: Any, run_id: str, payment_id: str) -> Payment:
        for payment in self._payments(conn, run_id):
            if payment.payment_id == payment_id:
                return payment
        raise ValueError("unknown payment %r" % (payment_id,))

    def _decisions(self, conn: Any, run_id: str) -> tuple[Decision, ...]:
        rows = conn.execute(
            """
            SELECT refund_id, verdict, reviewer, reason, seen
            FROM decisions WHERE run_id = ? ORDER BY refund_id, seq
            """,
            (run_id,),
        ).fetchall()
        return tuple(Decision(**dict(row)) for row in rows)

    def _evidence(self, conn: Any, run_id: str) -> tuple[Observation, ...]:
        rows = conn.execute(
            """
            SELECT event_id, refund_id, status, amount_paise, currency
            FROM evidence WHERE run_id = ?
            """,
            (run_id,),
        ).fetchall()
        return tuple(
            Observation(
                row["event_id"],
                row["refund_id"],
                row["status"],
                row["amount_paise"],
                row["currency"],
            )
            for row in rows
        )

    def _intents(
        self, conn: Any, run_id: str
    ) -> tuple[RefundIntent, ...]:
        rows = conn.execute(
            """
            SELECT refund_id, payment_id, amount_paise, currency, retry_of
            FROM refund_intents WHERE run_id = ? ORDER BY refund_id
            """,
            (run_id,),
        ).fetchall()
        return tuple(
            RefundIntent(
                row["refund_id"],
                row["payment_id"],
                row["amount_paise"],
                row["currency"],
                row["retry_of"],
            )
            for row in rows
        )

    def _deliveries(
        self, conn: Any, run_id: str
    ) -> tuple[Delivery, ...]:
        rows = conn.execute(
            """
            SELECT attempt_id, event_id, refund_id, status, amount_paise, currency, source
            FROM deliveries WHERE run_id = ? ORDER BY seq
            """,
            (run_id,),
        ).fetchall()
        return tuple(
            Delivery(
                row["attempt_id"],
                Observation(
                    row["event_id"],
                    row["refund_id"],
                    row["status"],
                    row["amount_paise"],
                    row["currency"],
                ),
                row["source"],
            )
            for row in rows
        )