from __future__ import annotations

from collections import defaultdict
from typing import Collection, Iterable, Sequence

from app.domain.model import (
    CANONICAL_FAILED,
    CANONICAL_PENDING,
    CANONICAL_REVIEW,
    CANONICAL_SUCCEEDED,
    STATUS_FAILED,
    STATUS_PENDING,
    STATUS_SUCCEEDED,
    AdmissionResult,
    Delivery,
    NaiveRefund,
    Observation,
    Payment,
    PaymentReport,
    RefundComparison,
    RefundIntent,
    RefundState,
    reserved_paise,
)
from app.domain.naive import run_naive

REASON_TERMINAL_CONFLICT = "terminal_conflict"
REASON_AMOUNT_MISMATCH = "amount_mismatch"
REASON_CURRENCY_MISMATCH = "currency_mismatch"
REASON_EVENT_IDENTITY_CONFLICT = "event_identity_conflict"
REASON_ORIGINAL_UNSETTLED = "original_unsettled"


def admit(
    payment: Payment,
    intents: Sequence[RefundIntent],
    candidate: RefundIntent,
    deliveries: Sequence[Delivery] = (),
) -> AdmissionResult:
    """Admit a refund intent, or refuse it before the provider is ever asked.

    The cap is checked here, at admission, not when a credit is posted. By the
    time a success arrives the provider has already moved the money, so a check
    at credit time can only report an over-refund, never prevent one.

    A failed refund keeps its money reserved. A retry takes over that reservation,
    so it needs no new capacity, but it needs proof that the original failed.
    """
    if candidate.payment_id != payment.payment_id:
        return AdmissionResult(False, "unknown_payment", tuple(intents))

    for existing in intents:
        if existing.refund_id != candidate.refund_id:
            continue
        if existing == candidate:
            return AdmissionResult(True, "already_admitted", tuple(intents))
        return AdmissionResult(False, "refund_id_conflict", tuple(intents))

    if candidate.retry_of is not None:
        refusal = _retry_refusal(payment, intents, candidate, deliveries)
        if refusal is not None:
            return AdmissionResult(False, refusal, tuple(intents))
    else:
        reserved = reserved_paise(
            [i for i in intents if i.payment_id == payment.payment_id]
        )
        if reserved + candidate.amount_paise > payment.captured_paise:
            return AdmissionResult(False, "over_refund", tuple(intents))

    return AdmissionResult(True, "accepted", tuple(intents) + (candidate,))


def _retry_refusal(
    payment: Payment,
    intents: Sequence[RefundIntent],
    retry: RefundIntent,
    deliveries: Sequence[Delivery],
) -> str | None:
    """Why this retry is unsafe, or None when it is safe."""
    original = next(
        (
            intent
            for intent in intents
            if intent.refund_id == retry.retry_of
            and intent.payment_id == payment.payment_id
        ),
        None,
    )
    if original is None:
        return "unknown_original"
    if (retry.amount_paise, retry.currency) != (
        original.amount_paise,
        original.currency,
    ):
        return "retry_amount_mismatch"
    if any(intent.retry_of == original.refund_id for intent in intents):
        return "already_retried"

    state = evaluate(payment, intents, deliveries).row(original.refund_id)
    if state.protected_status != CANONICAL_FAILED:
        return "original_not_failed"

    # A failed notification alone is not enough: we must have asked, and the latest
    # answer must be "failed". Order is safe to use here because these are our own
    # questions, recorded in the order we asked them.
    answers = [
        delivery.observation.status
        for delivery in deliveries
        if delivery.origin == "lookup" and delivery.refund_id == original.refund_id
    ]
    if not answers or answers[-1] != STATUS_FAILED:
        return "failure_not_confirmed"
    return None


def hold_unsafe_retries(
    intents: Sequence[RefundIntent],
    states: dict[str, RefundState],
) -> dict[str, RefundState]:
    """Send a retry to review when any refund before it is no longer failed.

    If the original worked after all, the customer may have been paid twice. Neither
    refund is counted until a person has looked.
    """
    by_id = {intent.refund_id: intent for intent in intents}
    held = dict(states)
    for intent in intents:
        original = intent.retry_of
        while original is not None:
            if states[original].status != CANONICAL_FAILED:
                held[intent.refund_id] = RefundState(
                    refund_id=intent.refund_id,
                    status=CANONICAL_REVIEW,
                    confirmed_paise=0,
                    review_paise=intent.amount_paise,
                    reasons=tuple(
                        sorted(
                            {*states[intent.refund_id].reasons, REASON_ORIGINAL_UNSETTLED}
                        )
                    ),
                )
                break
            original = by_id[original].retry_of
    return held


def _claims(observations: Iterable[Observation]) -> dict[str, set[tuple[str, str, int, str]]]:
    claims: dict[str, set[tuple[str, str, int, str]]] = defaultdict(set)
    for observation in observations:
        claims[observation.event_id].add(
            (
                observation.refund_id,
                observation.status,
                observation.amount_paise,
                observation.currency,
            )
        )
    return claims


def conflicted_event_ids(observations: Iterable[Observation]) -> frozenset[str]:
    """Event ids that carry more than one claim.

    A provider event id is one fact. If the same id describes two different refunds,
    or two different payloads for one refund, the identity cannot be trusted. Every
    refund it touches goes under review rather than being counted.
    """
    return frozenset(
        event_id
        for event_id, claims in _claims(observations).items()
        if len(claims) > 1
    )


def classify(
    intent: RefundIntent,
    observations: Iterable[Observation],
    run_conflicts: Collection[str] = (),
) -> RefundState:
    """Derive one refund's state from the *set* of evidence for it.

    Arrival order is never an input. Pending cannot supersede a terminal outcome,
    and two contradictory terminal outcomes stay unresolved rather than being
    settled by whichever arrived last.

    ``run_conflicts`` carries event ids already found to be conflicted elsewhere in
    the run. A collision that spans two refunds cannot be seen from one refund's
    evidence, so the caller supplies it.
    """
    by_event: dict[str, list[Observation]] = defaultdict(list)
    observed: list[Observation] = []
    for observation in observations:
        if observation.refund_id != intent.refund_id:
            raise ValueError(
                "observation for %s passed to %s"
                % (observation.refund_id, intent.refund_id)
            )
        by_event[observation.event_id].append(observation)
        observed.append(observation)

    # One event id carrying two different claims means the provider identity is
    # unreliable. Do not pick whichever variant arrived first.
    conflicts = set(run_conflicts) | conflicted_event_ids(observed)
    if any(observation.event_id in conflicts for observation in observed):
        return RefundState(
            refund_id=intent.refund_id,
            status=CANONICAL_REVIEW,
            confirmed_paise=0,
            review_paise=intent.amount_paise,
            reasons=(REASON_EVENT_IDENTITY_CONFLICT,),
        )

    unique = [variants[0] for variants in by_event.values()]

    mismatches = []
    if any(obs.amount_paise != intent.amount_paise for obs in unique):
        mismatches.append(REASON_AMOUNT_MISMATCH)
    if any(obs.currency != intent.currency for obs in unique):
        mismatches.append(REASON_CURRENCY_MISMATCH)
    if mismatches:
        return RefundState(
            refund_id=intent.refund_id,
            status=CANONICAL_REVIEW,
            confirmed_paise=0,
            review_paise=intent.amount_paise,
            reasons=tuple(sorted(mismatches)),
        )

    statuses = {obs.status for obs in unique}

    if STATUS_SUCCEEDED in statuses and STATUS_FAILED in statuses:
        return RefundState(
            refund_id=intent.refund_id,
            status=CANONICAL_REVIEW,
            confirmed_paise=0,
            review_paise=intent.amount_paise,
            reasons=(REASON_TERMINAL_CONFLICT,),
        )

    if STATUS_SUCCEEDED in statuses:
        return RefundState(
            refund_id=intent.refund_id,
            status=CANONICAL_SUCCEEDED,
            confirmed_paise=intent.amount_paise,
            review_paise=0,
        )

    if STATUS_FAILED in statuses:
        return RefundState(
            refund_id=intent.refund_id,
            status=CANONICAL_FAILED,
            confirmed_paise=0,
            review_paise=0,
        )

    return RefundState(
        refund_id=intent.refund_id,
        status=CANONICAL_PENDING,
        confirmed_paise=0,
        review_paise=0,
    )


def evaluate(
    payment: Payment,
    intents: Sequence[RefundIntent],
    deliveries: Sequence[Delivery],
) -> PaymentReport:
    """Run both processors over the same deliveries and return one report."""
    scoped = tuple(
        sorted(
            (intent for intent in intents if intent.payment_id == payment.payment_id),
            key=lambda intent: intent.refund_id,
        )
    )
    scoped_ids = {intent.refund_id for intent in scoped}

    observations: dict[str, list[Observation]] = defaultdict(list)
    all_observations: list[Observation] = []
    for delivery in deliveries:
        observations[delivery.refund_id].append(delivery.observation)
        all_observations.append(delivery.observation)

    # Event identity is a run-level property: the same id used for two refunds is
    # invisible from inside either refund, so it is computed once here. Evidence for
    # unadmitted refunds is excluded so it cannot move a valid total.
    admitted_observations = [
        observation
        for observation in all_observations
        if observation.refund_id in scoped_ids
    ]
    run_conflicts = conflicted_event_ids(admitted_observations)

    naive = run_naive(scoped, deliveries)

    states = hold_unsafe_retries(
        scoped,
        {
            intent.refund_id: classify(
                intent, observations.get(intent.refund_id, ()), run_conflicts
            )
            for intent in scoped
        },
    )

    rows = []
    for intent in scoped:
        state = states[intent.refund_id]
        naive_state = naive.get(
            intent.refund_id,
            NaiveRefund(intent.refund_id, STATUS_PENDING, 0),
        )
        rows.append(
            RefundComparison(
                refund_id=intent.refund_id,
                amount_paise=intent.amount_paise,
                protected_status=state.status,
                protected_confirmed_paise=state.confirmed_paise,
                protected_review_paise=state.review_paise,
                naive_status=naive_state.status,
                naive_total_paise=naive_state.total_paise,
                reasons=state.reasons,
                retry_of=intent.retry_of,
            )
        )

    # Evidence for refunds that were never admitted is kept, not dropped. It must
    # not move any total; surfacing it is the report's job.
    unmatched: list[Observation] = []
    seen: set[tuple[str, str, str, int, str]] = set()
    for observation in all_observations:
        if observation.refund_id in scoped_ids:
            continue
        key = (
            observation.event_id,
            observation.refund_id,
            observation.status,
            observation.amount_paise,
            observation.currency,
        )
        if key in seen:
            continue
        seen.add(key)
        unmatched.append(observation)
    unmatched.sort(key=lambda observation: (observation.refund_id, observation.event_id))

    return PaymentReport(
        payment_id=payment.payment_id,
        captured_paise=payment.captured_paise,
        admitted_paise=reserved_paise(scoped),
        protected_confirmed_paise=sum(row.protected_confirmed_paise for row in rows),
        protected_review_paise=sum(row.protected_review_paise for row in rows),
        naive_total_paise=sum(row.naive_total_paise for row in rows),
        rows=tuple(rows),
        unmatched=tuple(unmatched),
    )