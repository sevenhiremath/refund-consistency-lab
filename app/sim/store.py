"""Storage for the demo lab: scheduled deliveries, simulated lookups and their log.

Everything here exists so a scenario can be stepped and replayed. The refund rules
and the real write path live in ``app.store`` and know nothing about ticks or cursors.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from app.domain.model import Delivery, Observation
from app.sim.compare import PaymentReport, compare
from app.store import Store


class StepConflict(Exception):
    """The caller's expected cursor is ahead of the stored cursor."""


class LookupStale(Exception):
    """A lookup result arrived after the run moved past the tick it describes.

    Raised inside the write transaction, so nothing is recorded. The provider query
    it came from is discarded rather than stored against the wrong moment.
    """


@dataclass(frozen=True)
class StepOutcome:
    cursor: int
    tick: int
    attempt_id: str | None
    event_id: str | None
    outcome: str
    applied: bool
    next_cursor: int


@dataclass(frozen=True)
class LookupRecord:
    refund_id: str
    tick: int
    outcome: str
    recorded: bool
    observation: Observation | None


class LabStore(Store):
    """The real store plus a schedule. Used by the demo only."""

    def report(self, run_id: str, payment_id: str) -> PaymentReport:
        """Both versions side by side. Reads the full history, unlike ``result``."""
        with self.db.read() as conn:
            return compare(
                self._payment(conn, run_id, payment_id),
                self._intents(conn, run_id),
                self._deliveries(conn, run_id),
            )

    # -- scheduled steps ------------------------------------------------

    def apply_step(
        self,
        run_id: str,
        provider: str,
        expected_cursor: int,
        schedule: Sequence[tuple[int, Delivery]],
    ) -> StepOutcome:
        """Apply exactly one scheduled delivery.

        A repeat of an already applied step returns the recorded outcome and changes
        nothing. The cursor and the delivery it consumed commit together, so a
        failure leaves the schedule where it was.
        """
        with self.db.write(run_id) as conn:
            cursor = self._cursor(conn, run_id)
            if expected_cursor > cursor:
                raise StepConflict(
                    "expected cursor %d is ahead of the run at %d"
                    % (expected_cursor, cursor)
                )
            if expected_cursor < cursor:
                row = conn.execute(
                    """
                    SELECT subject, tick, event_id, outcome FROM run_actions
                    WHERE run_id = ? AND kind = 'delivery' AND cursor = ?
                    """,
                    (run_id, expected_cursor),
                ).fetchone()
                if row is None:
                    raise StepConflict("no recorded step at cursor %d" % expected_cursor)
                return StepOutcome(
                    cursor=expected_cursor,
                    tick=row["tick"],
                    attempt_id=row["subject"],
                    event_id=row["event_id"],
                    outcome=row["outcome"],
                    applied=False,
                    next_cursor=cursor,
                )
            if cursor >= len(schedule):
                state = conn.execute(
                    "SELECT tick FROM run_state WHERE run_id = ?", (run_id,)
                ).fetchone()
                return StepOutcome(cursor, state["tick"], None, None, "finished", False, cursor)

            step = self._apply_one(conn, run_id, provider, cursor, schedule)
            return StepOutcome(
                cursor=step["cursor"],
                tick=step["tick"],
                attempt_id=step["attempt_id"],
                event_id=step["event_id"],
                outcome=step["outcome"],
                applied=True,
                next_cursor=cursor + 1,
            )

    def apply_remaining(
        self,
        run_id: str,
        provider: str,
        expected_cursor: int,
        schedule: Sequence[tuple[int, Delivery]],
    ) -> int:
        """Apply every remaining delivery in one transaction. Returns the cursor."""
        with self.db.write(run_id) as conn:
            cursor = self._cursor(conn, run_id)
            if expected_cursor > cursor:
                raise StepConflict(
                    "expected cursor %d is ahead of the run at %d"
                    % (expected_cursor, cursor)
                )
            if expected_cursor < cursor:
                return cursor
            while cursor < len(schedule):
                self._apply_one(conn, run_id, provider, cursor, schedule)
                cursor += 1
            return cursor

    def _cursor(self, conn: Any, run_id: str) -> int:
        row = conn.execute(
            "SELECT cursor FROM run_state WHERE run_id = ?", (run_id,)
        ).fetchone()
        if row is None:
            raise ValueError("unknown run %r" % (run_id,))
        return row["cursor"]

    def _apply_one(
        self,
        conn: Any,
        run_id: str,
        provider: str,
        index: int,
        schedule: Sequence[tuple[int, Delivery]],
    ) -> dict:
        tick, delivery = schedule[index]
        state = conn.execute(
            "SELECT tick FROM run_state WHERE run_id = ?", (run_id,)
        ).fetchone()
        if tick < state["tick"]:
            raise ValueError(
                "delivery at tick %d is before the run clock %d" % (tick, state["tick"])
            )
        result = self._ingest(conn, run_id, provider, delivery)
        self._add_action(
            conn,
            run_id,
            kind="delivery",
            tick=tick,
            cursor=index,
            subject=delivery.attempt_id,
            event_id=delivery.observation.event_id,
            outcome=result.outcome,
        )
        conn.execute(
            "UPDATE run_state SET cursor = ?, tick = ? WHERE run_id = ?",
            (index + 1, tick, run_id),
        )
        return {
            "cursor": index,
            "tick": tick,
            "attempt_id": delivery.attempt_id,
            "event_id": delivery.observation.event_id,
            "outcome": result.outcome,
        }

    def _add_action(
        self,
        conn: Any,
        run_id: str,
        *,
        kind: str,
        tick: int,
        cursor: int | None,
        subject: str,
        event_id: str | None,
        outcome: str,
    ) -> None:
        seq = conn.execute(
            "SELECT action_seq FROM run_state WHERE run_id = ?", (run_id,)
        ).fetchone()["action_seq"]
        conn.execute(
            """
            INSERT INTO run_actions
                (run_id, seq, kind, tick, cursor, subject, event_id, outcome)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (run_id, seq, kind, tick, cursor, subject, event_id, outcome),
        )
        conn.execute(
            "UPDATE run_state SET action_seq = ? WHERE run_id = ?",
            (seq + 1, run_id),
        )

    def record_lookup(
        self,
        run_id: str,
        provider: str,
        refund_id: str,
        tick: int,
        outcome: str,
        observation: Observation | None,
        schedule_ticks: Sequence[int] = (),
    ) -> LookupRecord:
        """Record one provider query and its evidence.

        A query at the same refund and tick is the same query. Repeating it returns
        the recorded outcome and adds nothing, so pressing reconcile twice cannot
        manufacture evidence.

        The clock is re-checked here, inside the write transaction. Callers validate
        before querying the provider, which happens outside the lock, so the run can
        move on in between. Applying a delivery between that check and this write
        used to leave an action whose tick was behind the run, which broke replay.
        A stale result is rejected before anything is written.
        """
        with self.db.write(run_id) as conn:
            state = conn.execute(
                "SELECT tick, cursor FROM run_state WHERE run_id = ?", (run_id,)
            ).fetchone()
            if state is None:
                raise ValueError("unknown run %r" % (run_id,))

            clock = state["tick"]
            cursor = state["cursor"]
            if tick < clock:
                raise LookupStale(
                    "lookup at tick %d is stale: the run reached tick %d before it "
                    "could be recorded" % (tick, clock)
                )
            if cursor < len(schedule_ticks):
                next_tick = schedule_ticks[cursor]
                if tick > next_tick:
                    raise LookupStale(
                        "lookup at tick %d is stale: the next unapplied delivery moved "
                        "to tick %d" % (tick, next_tick)
                    )

            existing = conn.execute(
                """
                SELECT outcome FROM run_actions
                WHERE run_id = ? AND kind = 'lookup' AND subject = ? AND tick = ?
                """,
                (run_id, refund_id, tick),
            ).fetchone()
            if existing is not None:
                return LookupRecord(
                    refund_id, tick, existing["outcome"], False, observation
                )

            if observation is not None:
                self._ingest(
                    conn,
                    run_id,
                    provider,
                    Delivery(
                        "lookup:%s:%d" % (refund_id, tick),
                        observation,
                        origin="lookup",
                    ),
                )
            else:
                # No evidence, so no observation. The refund keeps its last known
                # state and the failed query stays visible as a finding.
                self._add_finding(
                    conn,
                    run_id,
                    "lookup_%s:%s@%d" % (outcome, refund_id, tick),
                    "lookup_%s" % outcome,
                    refund_id=refund_id,
                    event_id=None,
                    detail="provider lookup returned %s at tick %d" % (outcome, tick),
                )

            self._add_action(
                conn,
                run_id,
                kind="lookup",
                tick=tick,
                cursor=None,
                subject=refund_id,
                event_id=observation.event_id if observation else None,
                outcome=outcome,
            )
            # A query is also a clock read, so it moves the logical clock forward.
            conn.execute(
                "UPDATE run_state SET tick = ? WHERE run_id = ? AND tick < ?",
                (tick, run_id, tick),
            )
            return LookupRecord(refund_id, tick, outcome, True, observation)

    def steps(self, run_id: str) -> tuple[dict, ...]:
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT cursor, tick, subject AS attempt_id, event_id, outcome
                FROM run_actions
                WHERE run_id = ? AND kind = 'delivery'
                ORDER BY cursor
                """,
                (run_id,),
            ).fetchall()
            return tuple(dict(row) for row in rows)

    def actions(self, run_id: str) -> tuple[dict, ...]:
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT seq, kind, tick, cursor, subject, event_id, outcome
                FROM run_actions
                WHERE run_id = ?
                ORDER BY seq
                """,
                (run_id,),
            ).fetchall()
            return tuple(dict(row) for row in rows)
