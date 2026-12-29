"""The demo's side by side view: the real rules next to the naive version."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from app.domain.model import Delivery, Observation, Payment, RefundIntent
from app.domain.rules import settle
from app.sim.naive import run_naive


@dataclass(frozen=True)
class RefundComparison:
    refund_id: str
    amount_paise: int
    protected_status: str
    protected_confirmed_paise: int
    protected_review_paise: int
    naive_status: str
    naive_total_paise: int
    reasons: tuple[str, ...] = ()
    retry_of: str | None = None


@dataclass(frozen=True)
class PaymentReport:
    payment_id: str
    captured_paise: int
    admitted_paise: int
    protected_confirmed_paise: int
    protected_review_paise: int
    naive_total_paise: int
    rows: tuple[RefundComparison, ...]
    unmatched: tuple[Observation, ...] = ()

    def row(self, refund_id: str) -> RefundComparison:
        for row in self.rows:
            if row.refund_id == refund_id:
                return row
        raise KeyError(refund_id)


def compare(
    payment: Payment,
    intents: Sequence[RefundIntent],
    deliveries: Sequence[Delivery],
) -> PaymentReport:
    """Give both versions the same deliveries and return one report.

    The naive version counts arrivals, so it needs the full history. The real rules
    only need the evidence.
    """
    result = settle(payment, intents, [delivery.observation for delivery in deliveries])
    scoped = [intent for intent in intents if intent.payment_id == payment.payment_id]
    naive = run_naive(scoped, deliveries)
    rows = tuple(
        RefundComparison(
            refund_id=row.refund_id,
            amount_paise=row.amount_paise,
            protected_status=row.status,
            protected_confirmed_paise=row.confirmed_paise,
            protected_review_paise=row.review_paise,
            naive_status=naive[row.refund_id].status,
            naive_total_paise=naive[row.refund_id].total_paise,
            reasons=row.reasons,
            retry_of=row.retry_of,
        )
        for row in result.rows
    )
    return PaymentReport(
        payment_id=result.payment_id,
        captured_paise=result.captured_paise,
        admitted_paise=result.admitted_paise,
        protected_confirmed_paise=result.confirmed_paise,
        protected_review_paise=result.review_paise,
        naive_total_paise=sum(row.naive_total_paise for row in rows),
        rows=rows,
        unmatched=result.unmatched,
    )
