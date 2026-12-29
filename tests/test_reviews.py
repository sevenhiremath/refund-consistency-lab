"""A person closes a case. Their word covers what they saw, and nothing after it."""

from __future__ import annotations

import re
import threading

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.domain.model import Decision, Observation, Payment, RefundIntent
from app.domain.rules import settle
from app.integration import IntegrationService
from app.main import create_app
from app.provider import NoAnswer
from app.sender import Sender
from app.store import Store

AMOUNT = 100_000
PAYMENT = Payment("pay", AMOUNT)
R1 = RefundIntent("R1", "pay", AMOUNT)
R2 = RefundIntent("R2", "pay", AMOUNT, retry_of="R1")


def said(refund_id, status, event_id, amount=AMOUNT):
    return Observation(event_id, refund_id, status, amount)


WORKED = said("R1", "succeeded", "E1")
FAILED = said("R1", "failed", "E2")


def decide(result, refund_id, verdict):
    return Decision(refund_id, verdict, "asha", "checked", result.row(refund_id).mark)


# -- the rules -----------------------------------------------------------


@pytest.mark.parametrize(
    "verdict, status, confirmed", [("paid", "succeeded", AMOUNT), ("not_paid", "failed", 0)]
)
def test_a_decision_settles_a_refund_in_review(verdict, status, confirmed):
    evidence = [WORKED, FAILED]
    before = settle(PAYMENT, [R1], evidence)
    assert before.row("R1").status == "review"

    after = settle(PAYMENT, [R1], evidence, [decide(before, "R1", verdict)])

    assert (after.row("R1").status, after.confirmed_paise) == (status, confirmed)
    assert after.review_paise == 0
    assert after.row("R1").decided_by == "asha"


def test_repeated_news_does_not_reopen_a_case():
    evidence = [WORKED, FAILED]
    decision = decide(settle(PAYMENT, [R1], evidence), "R1", "not_paid")
    again = [*evidence, WORKED, said("R1", "succeeded", "E9")]
    assert settle(PAYMENT, [R1], again, [decision]).row("R1").status == "failed"


def test_new_evidence_reopens_a_case():
    decision = decide(settle(PAYMENT, [R1], [WORKED, FAILED]), "R1", "not_paid")
    row = settle(
        PAYMENT, [R1], [WORKED, FAILED, said("R1", "succeeded", "E3", 999)], [decision]
    ).row("R1")
    assert row.status == "review"
    assert "decision_outdated" in row.reasons
    assert row.decided_by is None


@pytest.mark.parametrize(
    "verdict, news, expected",
    [
        ("not_paid", "succeeded", "review"),
        ("paid", "failed", "review"),
        ("paid", "succeeded", "succeeded"),
        ("not_paid", "failed", "failed"),
        ("not_paid", "pending", "review"),
    ],
)
def test_later_news_is_compared_with_what_the_person_said(verdict, news, expected):
    """A stuck refund: the person decided while nothing had been heard at all."""
    decision = decide(settle(PAYMENT, [R1], []), "R1", verdict)
    result = settle(PAYMENT, [R1], [said("R1", news, "E1")], [decision])
    assert result.row("R1").status == expected


def test_the_newest_decision_counts():
    before = settle(PAYMENT, [R1], [WORKED, FAILED])
    decisions = [decide(before, "R1", "paid"), decide(before, "R1", "not_paid")]
    assert settle(PAYMENT, [R1], [WORKED, FAILED], decisions).row("R1").status == "failed"


CHAIN = [FAILED, WORKED, said("R2", "succeeded", "E3")]


def test_clearing_the_original_releases_its_retry():
    before = settle(PAYMENT, [R1, R2], CHAIN)
    assert [row.status for row in before.rows] == ["review", "review"]
    after = settle(PAYMENT, [R1, R2], CHAIN, [decide(before, "R1", "not_paid")])
    assert [row.status for row in after.rows] == ["failed", "succeeded"]
    assert (after.confirmed_paise, after.paid_twice_paise) == (AMOUNT, 0)


def test_if_the_original_was_paid_the_retry_still_needs_its_own_decision():
    before = settle(PAYMENT, [R1, R2], CHAIN)
    first = decide(before, "R1", "paid")
    middle = settle(PAYMENT, [R1, R2], CHAIN, [first])
    assert [row.status for row in middle.rows] == ["succeeded", "review"]

    after = settle(PAYMENT, [R1, R2], CHAIN, [first, decide(middle, "R2", "paid")])
    assert [row.status for row in after.rows] == ["succeeded", "succeeded"]
    # Both really were paid, so say how much has to come back.
    assert (after.confirmed_paise, after.paid_twice_paise) == (2 * AMOUNT, AMOUNT)


@pytest.mark.parametrize(
    "change", [{"verdict": "maybe"}, {"reviewer": " "}, {"reason": "  "}]
)
def test_a_decision_needs_a_verdict_a_name_and_a_reason(change):
    fields = {"refund_id": "R1", "verdict": "paid", "reviewer": "asha", "reason": "x", "seen": ""}
    with pytest.raises(ValueError):
        Decision(**{**fields, **change})


# -- saved decisions -----------------------------------------------------


class Case:
    def __init__(self, store, provider=None):
        self.store = store
        self.service = IntegrationService(store, provider)
        self.ws = self.service.create_workspace("psp", "pay", AMOUNT).workspace_id
        self.count = 0

    def hear(self, refund_id, status):
        self.count += 1
        name = "n%d" % self.count
        self.service.submit_delivery(self.ws, name, name, refund_id, status, AMOUNT)

    def row(self, refund_id="R1"):
        return self.store.result(self.ws, "pay").row(refund_id)

    def decide(self, verdict, refund_id="R1", seen=None):
        mark = self.row(refund_id).mark if seen is None else seen
        return self.store.decide(
            self.ws, "pay", Decision(refund_id, verdict, "asha", "bank says so", mark)
        )

    def conflict(self):
        self.service.register_refund(self.ws, "R1", AMOUNT)
        self.hear("R1", "failed")
        self.hear("R1", "succeeded")


@pytest.fixture()
def case(database):
    store = Store(database)
    store.initialize()
    return Case(store)


def test_a_saved_decision_empties_the_queue(case):
    case.conflict()
    assert [item["refund_id"] for item in case.store.waiting_for_a_person()] == ["R1"]
    assert case.decide("paid") == "saved"
    assert case.store.waiting_for_a_person() == ()
    assert case.store.refund_states(case.ws)["R1"]["status"] == "succeeded"
    assert case.store.decision_history(case.ws, "R1")[0]["reviewer"] == "asha"


def test_a_decision_on_an_old_page_is_not_saved(case):
    case.conflict()
    old = case.row().mark
    case.service.submit_delivery(case.ws, "x", "x", "R1", "succeeded", 999)
    assert case.decide("paid", seen=old) == "evidence_changed"
    assert case.store.decision_history(case.ws, "R1") == ()
    assert case.row().status == "review"


def test_a_clear_refund_cannot_be_decided(case):
    case.service.register_refund(case.ws, "R1", AMOUNT)
    assert case.decide("paid") == "not_waiting"
    case.hear("R1", "succeeded")
    assert case.decide("not_paid") == "not_waiting"
    assert case.row().status == "succeeded"


def test_two_people_deciding_together_save_one_answer(case):
    case.conflict()
    mark = case.row().mark
    outcomes = []
    barrier = threading.Barrier(2)

    def press(verdict):
        barrier.wait(timeout=10)
        outcomes.append(case.decide(verdict, seen=mark))

    threads = [threading.Thread(target=press, args=(v,)) for v in ("paid", "not_paid")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert sorted(outcomes) == ["not_waiting", "saved"]


def test_a_reopened_case_can_be_decided_again_and_keeps_its_history(case):
    case.conflict()
    case.decide("not_paid")
    case.service.submit_delivery(case.ws, "x", "x", "R1", "succeeded", 999)
    assert case.row().status == "review"
    assert case.decide("paid") == "saved"
    assert case.row().status == "succeeded"
    assert [d["verdict"] for d in case.store.decision_history(case.ws, "R1")] == [
        "not_paid", "paid",
    ]


class Silent:
    def pay(self, name, amount):
        raise NoAnswer("timed out")

    def look_up(self, name):
        raise NoAnswer("timed out")


def test_a_stuck_refund_can_be_closed_and_then_paid_with_a_retry(database):
    store = Store(database)
    store.initialize()
    case = Case(store, Silent())
    case.service.register_refund(case.ws, "R1", AMOUNT, send=True)
    now = [2_000_000_000.0]
    sender = Sender(store, Silent(), clock=lambda: now[0], max_tries=2)
    for _ in range(3):
        sender.send_next()
        now[0] += 400
    assert [item["send"] for item in store.waiting_for_a_person()] == ["stuck"]

    refused = case.service.register_refund(case.ws, "R2", AMOUNT, retry_of="R1")
    assert refused.reason == "original_not_failed"
    assert case.decide("not_paid") == "saved"
    assert store.waiting_for_a_person() == ()
    assert store.send_states(case.ws)["R1"] == "cancelled"
    retry = case.service.register_refund(case.ws, "R2", AMOUNT, retry_of="R1")
    assert retry.reason == "accepted"


def test_an_outdated_decision_does_not_allow_a_retry(case):
    case.conflict()
    case.decide("not_paid")
    case.service.submit_delivery(case.ws, "x", "x", "R1", "succeeded", 999)
    result = case.service.register_refund(case.ws, "R2", AMOUNT, retry_of="R1")
    assert result.reason == "original_not_failed"


def test_a_held_retry_that_a_person_closes_is_never_sent(database):
    from app.sim.fake_provider import FakeProvider

    store = Store(database)
    store.initialize()
    fake = FakeProvider()
    case = Case(store, fake)
    case.service.register_refund(case.ws, "R1", AMOUNT)
    case.hear("R1", "failed")
    case.service.submit_lookup(case.ws, "L1", "R1", "failed", AMOUNT)
    case.service.register_refund(case.ws, "R2", AMOUNT, retry_of="R1", send=True)
    case.hear("R1", "succeeded")
    assert case.decide("not_paid", "R2") == "saved"
    assert store.send_states(case.ws)["R2"] == "cancelled"

    sender = Sender(store, fake, clock=lambda: 2_000_000_000.0)
    assert sender.send_next() is None
    assert fake.payouts == []


# -- the page ------------------------------------------------------------

ASHA = ("asha", "a-long-password")
SITE = {"Origin": "http://testserver"}


@pytest.fixture()
def web(database, monkeypatch):
    monkeypatch.setenv("REVIEWERS", "asha:a-long-password,ravi:another-password")
    with TestClient(create_app(Settings(database=database, git_sha="t"))) as http:
        yield http


@pytest.fixture()
def opened(web):
    """A refund in review and the address of its page."""
    case = Case(web.app.state.integration.store)
    case.conflict()
    return case, "/reviews/%s/R1" % case.ws


def form(page, **fields):
    seen = re.search(r'name="seen" value="([0-9a-f]+)"', page.text).group(1)
    return {"seen": seen, "verdict": "paid", "reason": "Seen on the statement", **fields}


def test_a_person_reads_the_case_and_closes_it(web, opened):
    case, url = opened
    queue = web.get("/reviews", auth=ASHA)
    assert url in queue.text
    page = web.get(url, auth=ASHA)
    assert "worked and also said it failed" in page.text
    assert "we asked" not in page.text and "it told us" in page.text

    saved = web.post(url, data=form(page), auth=("ravi", "another-password"), headers=SITE)

    assert saved.status_code == 200
    assert "<strong>ravi</strong> said paid" in saved.text
    assert "Seen on the statement" in saved.text
    assert "Your decision" not in saved.text
    assert "Nothing is waiting" in web.get("/reviews", auth=ASHA).text
    assert case.row().status == "succeeded"


@pytest.mark.parametrize("auth", [None, ("asha", "wrong-password"), ("nobody", ""), ("asha", "")])
def test_strangers_are_turned_away(web, opened, auth):
    case, url = opened
    for path in ("/reviews", url):
        answer = web.get(path, auth=auth)
        assert answer.status_code == 401
        assert answer.headers["www-authenticate"].startswith("Basic")
    assert web.post(url, data={}, auth=auth, headers=SITE).status_code == 401
    assert case.row().status == "review"


@pytest.mark.parametrize("headers", [{}, {"Origin": "https://evil.example"}, {"Origin": "null"}])
def test_another_site_cannot_send_the_form(web, opened, headers):
    case, url = opened
    page = web.get(url, auth=ASHA)
    assert web.post(url, data=form(page), auth=ASHA, headers=headers).status_code == 403
    assert web.post(url + "/ask", auth=ASHA, headers=headers).status_code == 403
    assert case.row().status == "review"


@pytest.mark.parametrize(
    "fields, message",
    [
        ({"verdict": "dunno"}, "Choose whether"),
        ({"reason": "   "}, "how you know"),
        ({"reason": "x" * 501}, "under 500"),
    ],
)
def test_an_incomplete_form_is_explained(web, opened, fields, message):
    case, url = opened
    page = web.get(url, auth=ASHA)
    answer = web.post(url, data=form(page, **fields), auth=ASHA, headers=SITE)
    assert answer.status_code == 422
    assert message in answer.text
    assert case.row().status == "review"


def test_news_that_arrives_while_reading_stops_the_save(web, opened):
    case, url = opened
    page = web.get(url, auth=ASHA)
    case.service.submit_delivery(case.ws, "x", "x", "R1", "succeeded", 999)
    answer = web.post(url, data=form(page), auth=ASHA, headers=SITE)
    assert answer.status_code == 409
    assert "New information arrived" in answer.text
    assert case.row().status == "review"


def test_what_people_type_is_shown_as_text(web, opened):
    _, url = opened
    page = web.get(url, auth=ASHA)
    answer = web.post(
        url, data=form(page, reason="<script>alert(1)</script>"), auth=ASHA, headers=SITE
    )
    assert "<script>alert(1)" not in answer.text
    assert "&lt;script&gt;alert(1)" in answer.text


def test_the_page_cannot_be_framed_or_cached(web, opened):
    _, url = opened
    headers = web.get(url, auth=ASHA).headers
    assert headers["x-frame-options"] == "DENY"
    assert headers["cache-control"] == "no-store"


def test_the_page_does_not_exist_without_reviewers(web, opened, monkeypatch):
    monkeypatch.delenv("REVIEWERS")
    assert web.get("/reviews", auth=ASHA).status_code == 404


@pytest.mark.parametrize("bad", ["asha:short", "asha", ":a-long-password", "a:123456789012,a:123456789012"])
def test_a_bad_setup_lets_nobody_in(web, opened, monkeypatch, bad):
    monkeypatch.setenv("REVIEWERS", bad)
    answer = web.get("/reviews", auth=ASHA)
    assert answer.status_code == 503
    assert "a-long-password" not in answer.text


def test_demo_runs_stay_out_of_the_queue_and_the_page(web):
    run = web.post("/runs", data={"scenario": "conflict_success_first"}, follow_redirects=False)
    run_id = run.headers["location"].split("/")[2].split("?")[0]
    web.post("/runs/%s/run" % run_id, data={"expected_cursor": "0"})
    assert "Nothing is waiting" in web.get("/reviews", auth=ASHA).text
    assert web.get("/reviews/%s/R1" % run_id, auth=ASHA).status_code == 404
