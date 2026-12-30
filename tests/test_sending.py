"""Sending refunds: whatever breaks, the customer is paid once."""

from __future__ import annotations

import threading
import time

import pytest
import uvicorn
from fastapi.testclient import TestClient

from app.config import Settings
from app.integration import IntegrationError, IntegrationService
from app.main import create_app
from app.provider import Answer, HttpProvider, NoAnswer
from app.sender import MAX_TRIES, Sender, reference
from app.sim.fake_provider import FakeProvider
from app.sim.fake_provider import create_app as create_fake_provider
from app.store import Store
from tools import crash_drill

AMOUNT = 100_000


class PowerCut(BaseException):
    """Stops the sender the way a crash would: nothing after it runs."""


class World:
    """One payment, a fake provider and a clock we can move."""

    def __init__(self, database, provider=None):
        # Well ahead, so a refund queued during a slow setup is already due.
        self.now = time.time() + 60
        self.store = Store(database)
        self.store.initialize()
        self.fake = provider or FakeProvider()
        self.service = IntegrationService(self.store, self.fake)
        self.ws = self.service.create_workspace("psp", "pay", AMOUNT).workspace_id

    def sender(self, die_at=None, provider=None):
        def checkpoint(step):
            if step == die_at:
                raise PowerCut(step)

        return Sender(
            self.store, provider or self.fake, clock=lambda: self.now, checkpoint=checkpoint
        )

    def request(self, refund_id="R1", **extra):
        return self.service.register_refund(self.ws, refund_id, AMOUNT, send=True, **extra)

    def drain(self, rounds=20):
        """Run the sender until it has nothing left, moving the clock past every wait."""
        outcomes = []
        for _ in range(rounds):
            self.now += 400
            sent = self.sender().send_next()
            if sent is None:
                break
            outcomes.append(sent.outcome)
        return outcomes

    def refund(self, refund_id="R1"):
        rows = {row["refund_id"]: row for row in self.service.status(self.ws).refunds}
        return rows[refund_id]


@pytest.fixture()
def world(database):
    return World(database)


# -- the normal day ------------------------------------------------------


def test_a_refund_is_sent_once_and_its_answer_saved(world):
    world.request()
    assert world.refund()["send"] == "open"

    assert world.drain() == ["saved"]

    assert world.fake.payouts == [(reference(world.ws, "R1"), AMOUNT)]
    assert (world.refund()["status"], world.refund()["send"]) == ("succeeded", "done")


def test_nothing_is_sent_unless_the_caller_asked(world):
    world.service.register_refund(world.ws, "R1", AMOUNT)
    world.request("R1")  # the same refund again, now with send

    assert world.drain() == []
    assert world.fake.payouts == []
    assert world.refund()["send"] is None


def test_asking_twice_queues_one_payment(world):
    world.request()
    assert world.request().reason == "already_admitted"
    world.drain()
    assert len(world.fake.payouts) == 1


def test_a_refused_refund_is_never_sent(world):
    world.request("R1")
    assert world.request("R2").reason == "over_refund"
    world.drain()
    assert len(world.fake.payouts) == 1


def test_the_same_refund_id_in_two_workspaces_is_two_refunds(world):
    world.request()
    other = world.service.create_workspace("psp", "pay", AMOUNT).workspace_id
    world.service.register_refund(other, "R1", AMOUNT, send=True)
    world.drain()
    assert len(world.fake.payouts) == 2


# -- crashes -------------------------------------------------------------

STEPS = ["before the note", "after the note", "after paying", "after saving"]


@pytest.mark.parametrize("remembers", [True, False], ids=["with keys", "without keys"])
@pytest.mark.parametrize("plan", ["succeeded", "failed", "pending", "reply lost"])
@pytest.mark.parametrize("step", STEPS)
def test_a_crash_at_any_step_never_pays_twice(database, step, plan, remembers):
    world = World(database, FakeProvider(remembers_references=remembers))
    world.fake.plan_next(plan)
    world.request()

    try:
        world.sender(die_at=step).send_next()
    except PowerCut:
        pass
    world.drain()

    expected = {"reply lost": "succeeded"}.get(plan, plan)
    assert world.refund()["status"] == expected
    assert world.refund()["send"] == "done"
    assert len(world.fake.payouts) == (1 if expected == "succeeded" else 0)


def test_crashing_again_and_again_still_pays_once(world):
    world.request()
    for step in ["after the note", "after paying", "after paying", "after the note"]:
        world.now += 400
        with pytest.raises(PowerCut):
            world.sender(die_at=step).send_next()
    world.drain()
    assert len(world.fake.payouts) == 1
    assert world.refund()["status"] == "succeeded"


def test_after_a_crash_it_asks_before_it_pays(world):
    calls = []

    class Watched(FakeProvider):
        def pay(self, name, amount):
            calls.append("pay")
            return super().pay(name, amount)

        def look_up(self, name):
            calls.append("look up")
            return super().look_up(name)

    watched = Watched()
    world.request()
    with pytest.raises(PowerCut):
        world.sender(die_at="after paying", provider=watched).send_next()
    world.now += 400
    world.sender(provider=watched).send_next()
    assert calls == ["pay", "look up"]


def test_real_processes_killed_at_every_step(database, monkeypatch):
    if str(database).startswith("postgresql"):
        monkeypatch.setenv("DATABASE_URL", database)
    else:
        monkeypatch.delenv("DATABASE_URL", raising=False)

    rows = crash_drill.drill()

    paid = {(sender, step): times for sender, step, times, _ in rows}
    assert {paid["this app", step] for step in crash_drill.OUR_STEPS} == {1}
    assert {status for sender, _, _, status in rows if sender == "this app"} == {"succeeded"}
    # The drill can tell the difference: the simple sender does pay twice.
    assert paid["simple sender", "after paying"] == 2


# -- several senders -----------------------------------------------------


def test_many_senders_share_the_work_without_repeating_it(world):
    ids = [world.service.create_workspace("psp", "pay", AMOUNT).workspace_id for _ in range(12)]
    for ws in ids:
        world.service.register_refund(ws, "R1", AMOUNT, send=True)
    world.now += 400  # well after every refund was queued, however slow this machine is
    calls = []
    real_pay = world.fake.pay

    def pay(name, amount):
        calls.append(name)
        return real_pay(name, amount)

    world.fake.pay = pay

    def work():
        while world.sender().send_next() is not None:
            pass

    threads = [threading.Thread(target=work) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert sorted(calls) == sorted(reference(ws, "R1") for ws in ids)


def test_a_refund_being_sent_is_left_alone_until_the_hold_ends(world):
    world.request()
    with pytest.raises(PowerCut):
        world.sender(die_at="after the note").send_next()
    assert world.sender().send_next() is None
    world.now += 31
    assert world.sender().send_next().outcome == "saved"


def test_two_senders_that_spot_the_same_refund_do_not_both_take_it(
    world, database, monkeypatch
):
    world.request()
    real_write = world.store.db.write
    rival = []

    def write(run_id=None):
        if not rival:  # the rival gets in after we saw the refund, before we lock it
            rival.append(Store(database).claim_send(world.now, world.now + 30))
        return real_write(run_id)

    monkeypatch.setattr(world.store.db, "write", write)

    assert world.store.claim_send(world.now, world.now + 30) is None
    assert rival[0].tries == 1


# -- when paying stops being right ---------------------------------------


def fail_first(world):
    world.fake.plan_next("failed")
    world.request("R1")
    world.drain()
    assert world.refund("R1")["status"] == "failed"


def test_a_failed_refund_is_retried_and_paid_once(world):
    fail_first(world)
    assert world.request("R2", retry_of="R1").reason == "accepted"
    world.drain()
    assert world.fake.payouts == [(reference(world.ws, "R2"), AMOUNT)]
    assert world.service.status(world.ws).confirmed_paise == AMOUNT


def test_a_queued_retry_waits_if_the_original_worked_after_all(world):
    fail_first(world)
    world.request("R2", retry_of="R1")
    world.fake.finish(reference(world.ws, "R1"), "succeeded")
    world.service.submit_delivery(world.ws, "a1", "E1", "R1", "succeeded", AMOUNT)

    world.drain(rounds=3)

    assert world.fake.payouts == [(reference(world.ws, "R1"), AMOUNT)]
    assert (world.refund("R2")["status"], world.refund("R2")["send"]) == ("review", "open")


def test_a_refund_already_settled_is_not_sent(world):
    world.request()
    world.service.submit_delivery(world.ws, "a1", "E1", "R1", "succeeded", AMOUNT)
    world.drain()
    assert world.fake.payouts == []
    assert world.refund()["send"] == "cancelled"


def test_after_a_crash_new_doubt_allows_a_question_but_no_payment(world):
    fail_first(world)
    world.request("R2", retry_of="R1")
    with pytest.raises(PowerCut):
        world.sender(die_at="after the note").send_next()
    world.service.submit_delivery(world.ws, "a1", "E1", "R1", "succeeded", AMOUNT)
    assert set(world.drain(rounds=3)) == {"waiting"}
    assert world.fake.payouts == []


# -- no answer -----------------------------------------------------------


class Silent:
    def __init__(self):
        self.asked = 0

    def pay(self, name, amount):
        self.asked += 1
        raise NoAnswer("timed out")

    def look_up(self, name):
        self.asked += 1
        raise NoAnswer("timed out")


def test_a_silent_provider_ends_with_a_person_not_a_guess(world):
    world.request()
    silent = Silent()
    outcomes = []
    for _ in range(MAX_TRIES + 3):
        world.now += 400
        sent = world.sender(provider=silent).send_next()
        if sent:
            outcomes.append(sent.outcome)

    assert outcomes == ["no_answer"] * (MAX_TRIES - 1) + ["stuck"]
    assert silent.asked == MAX_TRIES
    assert (world.refund()["status"], world.refund()["send"]) == ("pending", "stuck")
    assert [f["kind"] for f in world.service.status(world.ws).findings] == ["send_stuck"]


def test_a_wrong_amount_in_the_answer_goes_to_review(world):
    class Short(FakeProvider):
        def pay(self, name, amount):
            return Answer("succeeded", amount - 1)

    world.request()
    world.sender(provider=Short()).send_next()
    assert world.refund()["status"] == "review"


# -- over HTTP -----------------------------------------------------------


@pytest.fixture()
def fake_server():
    fake = FakeProvider()
    config = uvicorn.Config(create_fake_provider(fake), port=0, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    yield fake, "http://127.0.0.1:%d" % server.servers[0].sockets[0].getsockname()[1]
    server.should_exit = True
    thread.join(timeout=10)


def test_the_http_client_tells_unknown_apart_from_no_answer(fake_server):
    fake, url = fake_server
    http = HttpProvider(url)

    assert http.look_up("ws:R1") is None
    assert http.pay("ws:R1", 500) == Answer("succeeded", 500)
    assert http.pay("ws:R1", 500) == Answer("succeeded", 500)
    assert http.look_up("ws:R1") == Answer("succeeded", 500)
    assert fake.payouts == [("ws:R1", 500)]

    fake.plan_next("reply lost")
    with pytest.raises(NoAnswer):
        http.pay("ws:R2", 500)
    # A 404 from the wrong address must never read as "never paid".
    with pytest.raises(NoAnswer):
        HttpProvider(url + "/wrong").look_up("ws:R1")
    with pytest.raises(NoAnswer):
        HttpProvider("http://127.0.0.1:1").look_up("ws:R1")


def test_done_always_comes_with_the_answer(world, monkeypatch):
    world.request()
    paid = []

    def then_the_answer_arrives(read):
        def wrapped(*args):
            seen = read(*args)
            if not paid:
                paid.append(True)
                assert world.sender().send_next().outcome == "saved"
            return seen

        return wrapped

    # The answer lands right after the first of the two reads, whichever that is.
    for name in ("result", "send_states"):
        monkeypatch.setattr(world.store, name, then_the_answer_arrives(getattr(world.store, name)))

    during = world.refund()
    assert paid
    assert (during["status"], during["send"]) != ("pending", "done")
    after = world.refund()
    assert (after["status"], after["send"]) == ("succeeded", "done")


def test_the_running_server_sends_a_refund_by_itself(database, fake_server, monkeypatch):
    fake, url = fake_server
    monkeypatch.setenv("INTEGRATION_API_KEY", "k")
    settings = Settings(database=database, git_sha="t", provider_url=url)
    with TestClient(create_app(settings), headers={"Authorization": "Bearer k"}) as http:
        ws = http.post(
            "/v1/workspaces",
            json={"provider": "p", "payment_id": "pay", "captured_paise": AMOUNT},
        ).json()["workspace_id"]
        body = {"refund_id": "R1", "amount_paise": AMOUNT, "send": True}
        assert http.post("/v1/workspaces/%s/refunds" % ws, json=body).status_code == 201

        for _ in range(100):
            refund = http.get("/v1/workspaces/%s" % ws).json()["refunds"][0]
            if refund["send"] == "done":
                break
            time.sleep(0.05)
        assert (refund["status"], refund["send"]) == ("succeeded", "done")
        assert len(fake.payouts) == 1

        asked = http.post("/v1/workspaces/%s/refunds/R1/ask" % ws)
        assert asked.json()["refund"]["status"] == "succeeded"
        assert http.post("/v1/workspaces/%s/refunds/R9/ask" % ws).status_code == 404


def test_sending_needs_a_provider(database):
    store = Store(database)
    store.initialize()
    service = IntegrationService(store)
    ws = service.create_workspace("psp", "pay", AMOUNT).workspace_id
    with pytest.raises(IntegrationError) as caught:
        service.register_refund(ws, "R1", AMOUNT, send=True)
    assert caught.value.status == 409
    assert store.refund_count(ws) == 0


def test_asking_about_a_refund_the_provider_never_saw_records_nothing(world):
    world.service.register_refund(world.ws, "R1", AMOUNT)
    outcome = world.service.ask_provider(world.ws, "R1")
    assert (outcome.outcome, outcome.recorded) == ("not_known_to_provider", False)
    assert outcome.refund["status"] == "pending"
