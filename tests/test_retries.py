"""Safe retry: a failed refund can be tried again without paying twice."""

from __future__ import annotations

import itertools
import threading

import pytest

from app.domain.model import Delivery, Observation, Payment, RefundIntent
from app.domain.rules import admit
from app.sim.compare import compare
from app.integration import IntegrationService
from app.store import Store

PAYMENT = Payment("pay_A", 100_000)
R1 = RefundIntent("R1", "pay_A", 100_000)
R2 = RefundIntent("R2", "pay_A", 100_000, retry_of="R1")


def webhook(refund_id, status, event_id, amount=100_000):
    return Delivery("d-" + event_id, Observation(event_id, refund_id, status, amount))


def lookup(refund_id, status, event_id, amount=100_000):
    return Delivery(
        "d-" + event_id, Observation(event_id, refund_id, status, amount), "lookup"
    )


FAILED = webhook("R1", "failed", "E1")
CONFIRMED = lookup("R1", "failed", "L1")


# -- when a retry is allowed ---------------------------------------------


def test_a_confirmed_failure_can_be_retried_for_the_full_amount():
    result = admit(PAYMENT, (R1,), R2, (FAILED, CONFIRMED))

    assert (result.accepted, result.reason) == (True, "accepted")
    # The retry takes over the money already set aside. It does not need more.
    assert result.admitted_paise == 100_000


@pytest.mark.parametrize(
    "deliveries, reason",
    [
        ((), "original_not_failed"),
        ((webhook("R1", "pending", "E1"),), "original_not_failed"),
        ((webhook("R1", "succeeded", "E1"),), "original_not_failed"),
        ((FAILED, webhook("R1", "succeeded", "E2")), "original_not_failed"),
        ((FAILED,), "failure_not_confirmed"),
        ((FAILED, lookup("R1", "pending", "L1")), "failure_not_confirmed"),
        ((FAILED, CONFIRMED, lookup("R1", "pending", "L2")), "failure_not_confirmed"),
        ((FAILED, lookup("R1", "succeeded", "L1")), "original_not_failed"),
    ],
)
def test_anything_short_of_a_confirmed_failure_is_refused(deliveries, reason):
    result = admit(PAYMENT, (R1,), R2, deliveries)

    assert (result.accepted, result.reason) == (False, reason)
    assert result.intents == (R1,)


def test_a_retry_must_match_the_original():
    evidence = (FAILED, CONFIRMED)
    less = RefundIntent("R2", "pay_A", 50_000, retry_of="R1")
    nobody = RefundIntent("R2", "pay_A", 100_000, retry_of="R9")
    itself = RefundIntent("R2", "pay_A", 100_000, retry_of="R2")

    assert admit(PAYMENT, (R1,), less, evidence).reason == "retry_amount_mismatch"
    assert admit(PAYMENT, (R1,), nobody, evidence).reason == "unknown_original"
    assert admit(PAYMENT, (R1,), itself, evidence).reason == "unknown_original"


def test_one_failure_gets_one_retry():
    another = RefundIntent("R3", "pay_A", 100_000, retry_of="R1")
    evidence = (FAILED, CONFIRMED)

    assert admit(PAYMENT, (R1, R2), another, evidence).reason == "already_retried"
    assert admit(PAYMENT, (R1, R2), R2, evidence).reason == "already_admitted"


def test_a_failed_retry_can_be_retried():
    r3 = RefundIntent("R3", "pay_A", 100_000, retry_of="R2")
    evidence = (
        FAILED,
        CONFIRMED,
        webhook("R2", "failed", "E2"),
        lookup("R2", "failed", "L2"),
    )

    result = admit(PAYMENT, (R1, R2), r3, evidence)

    assert result.accepted is True
    assert result.admitted_paise == 100_000


# -- when the original turns out to have worked --------------------------


def test_a_late_success_sends_both_refunds_to_review():
    report = compare(
        PAYMENT,
        (R1, R2),
        (
            FAILED,
            CONFIRMED,
            webhook("R2", "succeeded", "E2"),
            webhook("R1", "succeeded", "E3"),
        ),
    )

    assert report.row("R1").protected_status == "review"
    assert report.row("R2").protected_status == "review"
    assert report.row("R2").reasons == ("original_unsettled",)
    assert report.protected_confirmed_paise == 0


def test_a_late_success_blocks_the_next_retry():
    r3 = RefundIntent("R3", "pay_A", 100_000, retry_of="R2")
    evidence = (
        FAILED,
        CONFIRMED,
        webhook("R2", "failed", "E2"),
        lookup("R2", "failed", "L2"),
        webhook("R1", "succeeded", "E3"),
    )

    assert admit(PAYMENT, (R1, R2), r3, evidence).reason == "original_not_failed"


def test_a_late_success_reaches_every_later_retry():
    r3 = RefundIntent("R3", "pay_A", 100_000, retry_of="R2")
    report = compare(
        PAYMENT,
        (R1, R2, r3),
        (
            FAILED,
            webhook("R2", "failed", "E2"),
            webhook("R3", "succeeded", "E3"),
            webhook("R1", "succeeded", "E4"),
        ),
    )

    assert report.row("R3").protected_status == "review"
    assert report.protected_confirmed_paise == 0


def test_no_arrival_order_ever_counts_more_than_the_payment():
    """Every subset of the evidence, in every order."""
    evidence = (
        FAILED,
        CONFIRMED,
        webhook("R2", "succeeded", "E2"),
        webhook("R1", "succeeded", "E3"),
        webhook("R2", "pending", "E4"),
    )
    for size in range(len(evidence) + 1):
        for chosen in itertools.combinations(evidence, size):
            totals = set()
            for order in itertools.permutations(chosen):
                report = compare(PAYMENT, (R1, R2), order)
                assert report.protected_confirmed_paise <= PAYMENT.captured_paise
                totals.add(
                    (report.protected_confirmed_paise, report.protected_review_paise)
                )
            assert len(totals) == 1


# -- through the real store ----------------------------------------------


@pytest.fixture()
def service(database):
    store = Store(database)
    store.initialize()
    return IntegrationService(store)


def failed_and_confirmed(service):
    workspace_id = service.create_workspace("psp_x", "pay_1", 100_000).workspace_id
    service.register_refund(workspace_id, "R1", 100_000)
    service.submit_delivery(workspace_id, "a1", "E1", "R1", "failed", 100_000)
    service.submit_lookup(workspace_id, "L1", "R1", "failed", 100_000)
    return workspace_id


def test_the_customer_is_paid_once_after_a_retry(service):
    workspace_id = failed_and_confirmed(service)

    assert service.register_refund(workspace_id, "R2", 100_000, retry_of="R1").accepted
    service.submit_delivery(workspace_id, "a2", "E2", "R2", "succeeded", 100_000)

    status = service.status(workspace_id)
    assert status.confirmed_paise == 100_000
    assert status.admitted_paise == 100_000
    assert [(r["refund_id"], r["status"], r["retry_of"]) for r in status.refunds] == [
        ("R1", "failed", None),
        ("R2", "succeeded", "R1"),
    ]


def test_twenty_retries_at_once_create_one(service):
    workspace_id = failed_and_confirmed(service)
    start = threading.Barrier(20)
    reasons = []

    def retry(number):
        start.wait()
        result = service.register_refund(
            workspace_id, "retry-%d" % number, 100_000, retry_of="R1"
        )
        reasons.append(result.reason)

    threads = [threading.Thread(target=retry, args=(n,)) for n in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(reasons) == ["accepted"] + ["already_retried"] * 19
    assert len(service.status(workspace_id).refunds) == 2


def test_a_late_success_racing_a_retry_never_counts_twice(service):
    for _ in range(15):
        workspace_id = failed_and_confirmed(service)
        start = threading.Barrier(2)
        outcome = {}

        def retry():
            start.wait()
            outcome["retry"] = service.register_refund(
                workspace_id, "R2", 100_000, retry_of="R1"
            ).reason

        def late_success():
            start.wait()
            service.submit_delivery(
                workspace_id, "a9", "E9", "R1", "succeeded", 100_000
            )

        threads = [threading.Thread(target=t) for t in (retry, late_success)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert outcome["retry"] in ("accepted", "original_not_failed")
        service.submit_delivery(workspace_id, "a2", "E2", "R2", "succeeded", 100_000)
        status = service.status(workspace_id)
        assert status.confirmed_paise == 0
        assert {r["status"] for r in status.refunds} == {"review"}
