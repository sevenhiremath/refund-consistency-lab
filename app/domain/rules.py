from __future__ import annotations

import hashlib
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
    Decision,
    Delivery,
    Observation,
    Payment,
    PaymentResult,
    RefundIntent,
    RefundResult,
    RefundState,
    reserved_paise,
)

REASON_TERMINAL_CONFLICT = "terminal_conflict"
REASON_AMOUNT_MISMATCH = "amount_mismatch"
REASON_CURRENCY_MISMATCH = "currency_mismatch"
REASON_EVENT_IDENTITY_CONFLICT = "event_identity_conflict"
REASON_ORIGINAL_UNSETTLED = "original_unsettled"
REASON_DECISION_OUTDATED = "decision_outdated"


def admit(
    payment: Payment,
    intents: Sequence[RefundIntent],
    candidate: RefundIntent,
    deliveries: Sequence[Delivery] = (),
    decisions: Sequence[Decision] = (),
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
        refusal = _retry_refusal(payment, intents, candidate, deliveries, decisions)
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
    decisions: Sequence[Decision],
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

    evidence = [delivery.observation for delivery in deliveries]
    result = settle(payment, intents, evidence, decisions).row(original.refund_id)
    if result.status != CANONICAL_FAILED:
        return "original_not_failed"
    if result.decided_by is not None:
        # A named person checked and says the money never arrived.
        return None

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
    decided: Collection[str] = (),
) -> dict[str, RefundState]:
    """Send a retry to review when any refund before it is no longer failed.

    If the original worked after all, the customer may have been paid twice. Neither
    refund is counted until a person has looked. A refund someone already decided is
    left as they decided it.
    """
    by_id = {intent.refund_id: intent for intent in intents}
    held = dict(states)
    for intent in intents:
        if intent.refund_id in decided:
            continue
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


def evidence_mark(observations: Iterable[Observation], event_reused: bool) -> str:
    """A short name for what has been said about one refund.

    Repeats leave it the same. Anything new changes it, and that is how we notice that a
    decision was made before the news arrived.
    """
    said = sorted({(o.status, o.amount_paise, o.currency) for o in observations})
    return hashlib.sha256(repr((said, event_reused)).encode("utf-8")).hexdigest()[:16]


def apply_decision(
    intent: RefundIntent, state: RefundState, mark: str, decision: Decision
) -> tuple[RefundState, bool]:
    """The refund's state once a person has spoken, and whether their word still holds."""
    if decision.seen == mark:
        paid = decision.status == CANONICAL_SUCCEEDED
        confirmed = intent.amount_paise if paid else 0
        return RefundState(intent.refund_id, decision.status, confirmed, 0), True
    if state.status == decision.status:
        # New evidence arrived and agrees with the person.
        return state, False
    return (
        RefundState(
            refund_id=intent.refund_id,
            status=CANONICAL_REVIEW,
            confirmed_paise=0,
            review_paise=intent.amount_paise,
            reasons=tuple(sorted({*state.reasons, REASON_DECISION_OUTDATED})),
        ),
        False,
    )


def _paid_twice(
    intents: Sequence[RefundIntent], states: dict[str, RefundState]
) -> int:
    """Money sent more than once for the same refund, counting every retry."""
    by_id = {intent.refund_id: intent for intent in intents}
    extra = 0
    for intent in intents:
        if states[intent.refund_id].status != CANONICAL_SUCCEEDED:
            continue
        original = intent.retry_of
        while original is not None:
            if states[original].status == CANONICAL_SUCCEEDED:
                extra += intent.amount_paise
                break
            original = by_id[original].retry_of
    return extra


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


def settle(
    payment: Payment,
    intents: Sequence[RefundIntent],
    observations: Sequence[Observation],
    decisions: Sequence[Decision] = (),
) -> PaymentResult:
    """Decide every refund of one payment from the evidence for it.

    Repeated evidence changes nothing, so a caller may leave repeats out. Decisions come
    oldest first, and only the newest one for a refund counts.
    """
    scoped = tuple(
        sorted(
            (intent for intent in intents if intent.payment_id == payment.payment_id),
            key=lambda intent: intent.refund_id,
        )
    )
    scoped_ids = {intent.refund_id for intent in scoped}

    evidence: dict[str, list[Observation]] = defaultdict(list)
    unmatched: set[Observation] = set()
    for observation in observations:
        if observation.refund_id in scoped_ids:
            evidence[observation.refund_id].append(observation)
        else:
            # Evidence for a refund nobody admitted is shown, but moves no total.
            unmatched.add(observation)

    # One event id used for two refunds cannot be seen from inside either refund, so
    # it is checked once here, across every admitted refund.
    conflicts = conflicted_event_ids(
        observation for claims in evidence.values() for observation in claims
    )
    latest = {decision.refund_id: decision for decision in decisions}
    states: dict[str, RefundState] = {}
    marks: dict[str, str] = {}
    decided_by: dict[str, str] = {}
    for intent in scoped:
        name = intent.refund_id
        states[name] = classify(intent, evidence[name], conflicts)
        marks[name] = evidence_mark(
            evidence[name], any(claim.event_id in conflicts for claim in evidence[name])
        )
        if name in latest:
            states[name], holds = apply_decision(
                intent, states[name], marks[name], latest[name]
            )
            if holds:
                decided_by[name] = latest[name].reviewer
    states = hold_unsafe_retries(scoped, states, decided_by)

    rows = tuple(
        RefundResult(
            refund_id=intent.refund_id,
            amount_paise=intent.amount_paise,
            status=states[intent.refund_id].status,
            confirmed_paise=states[intent.refund_id].confirmed_paise,
            review_paise=states[intent.refund_id].review_paise,
            reasons=states[intent.refund_id].reasons,
            retry_of=intent.retry_of,
            mark=marks[intent.refund_id],
            decided_by=decided_by.get(intent.refund_id),
        )
        for intent in scoped
    )
    return PaymentResult(
        payment_id=payment.payment_id,
        captured_paise=payment.captured_paise,
        admitted_paise=reserved_paise(scoped),
        confirmed_paise=sum(row.confirmed_paise for row in rows),
        review_paise=sum(row.review_paise for row in rows),
        rows=rows,
        paid_twice_paise=_paid_twice(scoped, states),
        unmatched=tuple(
            sorted(
                unmatched,
                key=lambda item: (
                    item.refund_id,
                    item.event_id,
                    item.status,
                    item.amount_paise,
                    item.currency,
                ),
            )
        ),
    )
