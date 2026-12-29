"""The short evidence list must always give the same answer as the full history."""

from __future__ import annotations

import random

import pytest

from app.domain.model import Delivery, Observation, Payment, RefundIntent
from app.domain.rules import settle
from app.integration import IntegrationService
from app.store import Store

PAYMENT = Payment("pay", 100_000)
REFUNDS = [
    RefundIntent("R1", "pay", 30_000),
    RefundIntent("R2", "pay", 20_000),
    RefundIntent("R3", "pay", 10_000),
]


def rows(store, table):
    with store.db.read() as conn:
        return conn.execute("SELECT COUNT(*) AS n FROM %s" % table).fetchone()["n"]


@pytest.mark.parametrize("seed", range(12))
def test_short_evidence_agrees_with_the_full_history(database, seed):
    """Random stories: repeats, contradictions, wrong amounts, shared event ids, and a
    refund that is only registered halfway through."""
    rng = random.Random(seed)
    store = Store(database)
    store.initialize()
    store.create_workspace("ws", "psp", PAYMENT)
    admitted = REFUNDS[:2]
    for intent in admitted:
        store.admit("ws", intent)
    history = []

    for number in range(40):
        if number == 20:
            store.admit("ws", REFUNDS[2])
            admitted = REFUNDS
        refund = rng.choice(REFUNDS)
        claim = Observation(
            "E%d" % rng.randrange(14 if seed % 2 else 60),
            refund.refund_id,
            rng.choices(["pending", "succeeded", "failed"], [4, 5, 1])[0],
            refund.amount_paise if rng.random() < 0.95 else 999,
            "INR" if rng.random() < 0.97 else "EUR",
        )
        store.ingest("ws", "psp", Delivery("a%d" % number, claim))
        history.append(claim)

        full = settle(PAYMENT, admitted, history)
        short = store.result("ws", "pay")
        assert short.rows == full.rows
        assert short.confirmed_paise == full.confirmed_paise
        assert short.unmatched == full.unmatched
        saved = store.refund_states("ws")
        assert {k: v["status"] for k, v in saved.items()} == {
            row.refund_id: row.status for row in full.rows
        }


def test_a_long_history_keeps_only_a_little_evidence(database):
    store = Store(database)
    store.initialize()
    service = IntegrationService(store)
    ws = service.create_workspace("psp", "pay", 100_000).workspace_id
    service.register_refund(ws, "R1", 30_000)

    for number in range(60):
        service.submit_delivery(
            ws, "a%d" % number, "e%d" % number, "R1", "succeeded", 30_000
        )

    assert rows(store, "deliveries") == 60
    assert rows(store, "evidence") == 1
    assert service.status(ws).confirmed_paise == 30_000


def test_an_event_left_out_as_a_repeat_still_counts_when_it_contradicts_itself(database):
    store = Store(database)
    store.initialize()
    service = IntegrationService(store)
    ws = service.create_workspace("psp", "pay", 100_000).workspace_id
    service.register_refund(ws, "R1", 30_000)
    service.register_refund(ws, "R2", 30_000)

    service.submit_delivery(ws, "a1", "E1", "R1", "succeeded", 30_000)
    service.submit_delivery(ws, "a2", "E2", "R1", "succeeded", 30_000)  # nothing new
    service.submit_delivery(ws, "a3", "E2", "R2", "succeeded", 30_000)  # same id, other refund

    refunds = {row["refund_id"]: row for row in service.status(ws).refunds}
    assert refunds["R1"]["status"] == refunds["R2"]["status"] == "review"
    assert refunds["R1"]["reasons"] == ["event_identity_conflict"]
