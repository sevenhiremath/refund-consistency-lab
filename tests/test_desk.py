"""The desk: one refund per click, one store per visitor, and no demo money near a real provider."""

from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app import demo, main
from app.config import Settings
from app.desk import when
from app.desk_store import DeskStore, new_refund_id
from app.domain.money import MoneyError, parse_rupees, rupees
from app.main import create_app
from app.provider import Answer, NoAnswer
from app.sender import Sender
from app.sim.fake_provider import FakeProvider
from app.store import DEMO_STORE, REAL

HOME = {"origin": "http://testserver"}
ASHA = ("asha", "a-long-password")


@pytest.fixture()
def server(database, monkeypatch):
    """A demo server. Its sender is stopped, so each test decides when money moves."""
    monkeypatch.setattr(main, "DEMO_WAIT", 0.0)
    monkeypatch.setattr(Sender, "run_forever", lambda self, stop: None)
    app = create_app(Settings(database=database, git_sha="t"))
    with TestClient(app, headers=HOME) as client:
        yield client


@pytest.fixture()
def visitor(server):
    server.post("/demo")
    return server


def store_of(client) -> DeskStore:
    return client.app.state.desk.store


def shop_of(client) -> str:
    return client.cookies["demo_store"]


def pay_all(client) -> None:
    store = store_of(client)
    sender = Sender(store, demo.DemoProvider(store), kind=DEMO_STORE)
    while sender.send_next():
        pass


def by_number(client, number: str) -> dict:
    """The newest refund of an order."""
    rows = [row for row in store_of(client).refunds(shop_of(client)) if row["number"] == number]
    return next(row for row in rows if row["retried_as"] is None)


def payouts(client, run_id: str) -> int:
    with store_of(client).db.read() as conn:
        return conn.execute(
            "SELECT COUNT(*) AS n FROM demo_payouts WHERE run_id = ? AND status = 'succeeded'",
            (run_id,),
        ).fetchone()["n"]


def send(client, order="#2047", amount="1299", ticket=None, **more):
    form = {"order": order, "amount": amount, "ticket": ticket or new_refund_id(), **more}
    return client.post("/desk/refunds", data=form, follow_redirects=False)


def answer(client, number, verdict="not_paid", how="Bank statement", seen=None):
    refund_id = by_number(client, number)["refund_id"]
    if seen is None:
        page = client.get("/desk/refunds/" + refund_id).text
        seen = re.search(r'name="seen" value="(\w+)"', page).group(1)
    return client.post(
        "/desk/refunds/%s/answer" % refund_id,
        data={"verdict": verdict, "how": how, "seen": seen}, follow_redirects=False,
    )


# -- money and dates as people write them ------------------------------------


@pytest.mark.parametrize("paise, text", [
    (45000, "₹450"), (129900, "₹1,299"), (12345678900, "₹12,34,56,789"), (45050, "₹450.50"), (5, "₹0.05"),
])
def test_rupees_are_written_the_indian_way_and_read_back(paise, text):
    assert rupees(paise) == text
    assert parse_rupees(text) == paise


@pytest.mark.parametrize("text", ["", "0", "-5", "abc", "1.234", "NaN", "Infinity", "1e99", "1 2"])
def test_unclear_amounts_are_refused(text):
    with pytest.raises(MoneyError):
        parse_rupees(text)


def test_times_are_shown_in_india():
    assert when("2026-12-28T18:40:00+00:00", clock=True) == "29 Dec, 12:10 am"
    assert when("2026-12-28T18:20:00+00:00") == "28 Dec"


# -- opening the demo --------------------------------------------------------


def test_the_front_page_leads_to_a_store_with_work_to_do(server):
    assert 'action="/demo"' in server.get("/").text
    page = server.post("/demo")
    assert page.url.path == "/desk"
    assert "2 refunds need you" in page.text
    assert "9 refunds, ₹13,103" in page.text


def test_a_refund_on_the_front_page_opens_the_same_one_in_the_demo(server):
    front = server.get("/").text
    assert "inert" not in front
    for number, name in (("#2041", "Meera Nair"), ("#2044", "Fatima Shaikh")):
        assert 'name="order" value="%s"' % number in front
        page = server.post("/demo", data={"order": number})
        assert page.url.path == "/desk/refunds/" + by_number(server, number)["refund_id"]
        assert name in page.text
    assert server.post("/demo", data={"order": "#1"}).url.path == "/desk"


def test_opening_the_demo_again_keeps_the_same_store(visitor):
    first = shop_of(visitor)
    visitor.post("/demo")
    assert shop_of(visitor) == first


def test_without_a_store_the_desk_sends_you_to_the_front_page(server):
    assert server.get("/desk", follow_redirects=False).headers["location"] == "/"


def test_a_visitor_cannot_open_or_change_someone_elses_refund(visitor):
    refund_id = by_number(visitor, "#2041")["refund_id"]
    other = TestClient(visitor.app, headers=HOME)
    other.post("/demo")
    address = "/desk/refunds/" + refund_id
    assert other.get(address).status_code == 404
    for action in ("answer", "again", "check"):
        assert other.post("%s/%s" % (address, action)).status_code == 404
    assert send(other, ticket=refund_id).status_code == 422
    assert visitor.get(address).status_code == 200


def test_old_demo_stores_are_deleted_and_the_newest_stay(visitor):
    store = store_of(visitor)
    store.save_main_store("Real", "")
    store.add_order(store.shop("main"), "#1", "A", "B", 100)
    for _ in range(3):
        newest = demo.open_store(store)
    with store.db.write() as conn:
        conn.execute("UPDATE stores SET created_at = '2099' WHERE store_id = ?", (newest,))
    store.forget_old_demo_stores(1)
    assert store.shop(shop_of(visitor)) is None
    assert len(store.refunds(newest)) == 9
    assert len(store.open_orders("main")) == 1
    with store.db.read() as conn:
        for table in ("orders", "runs", "payments"):
            assert conn.execute("SELECT COUNT(*) AS n FROM " + table).fetchone()["n"] == 13
    assert visitor.get("/desk", follow_redirects=False).headers["location"] == "/"


# -- sending -----------------------------------------------------------------


def test_a_refund_goes_out_and_is_paid(visitor):
    assert send(visitor, note="Wrong size").headers["location"] == "/desk?done=sent"
    row = by_number(visitor, "#2047")
    page = visitor.get("/desk/refunds/" + row["refund_id"]).text
    assert "On the way to Nikhil" in page and "Wrong size" in page
    pay_all(visitor)
    assert "Provider said it was paid" in visitor.get("/desk/refunds/" + row["refund_id"]).text
    assert payouts(visitor, row["run_id"]) == 1


def test_twenty_clicks_are_one_refund(visitor):
    # A small part of the order, so a second refund would fit. Only the ticket prevents it.
    ticket = new_refund_id()
    with ThreadPoolExecutor(20) as pool:
        answers = list(pool.map(lambda _: send(visitor, amount="100", ticket=ticket), range(20)))
    assert {item.status_code for item in answers} == {303}
    pay_all(visitor)
    row = by_number(visitor, "#2047")
    assert payouts(visitor, row["run_id"]) == 1
    assert len(store_of(visitor).refunds(shop_of(visitor))) == 10


def test_two_part_refunds_are_two_refunds_and_the_order_then_leaves_the_list(visitor):
    assert send(visitor, amount="1000").status_code == 303
    assert "#2047, Nikhil Bose, ₹299" in visitor.get("/desk").text
    too_much = send(visitor, amount="299.01")
    assert too_much.status_code == 422 and "more than what is left" in too_much.text
    assert send(visitor, amount="299").status_code == 303
    assert "#2047, Nikhil Bose" not in visitor.get("/desk").text


@pytest.mark.parametrize("change, message", [
    ({"order": "#9"}, "Choose an order first."),
    ({"amount": "lots"}, "Enter an amount above zero"),
    ({"ticket": "rf_short"}, "out of date"),
])
def test_a_bad_form_sends_nothing_and_keeps_what_was_typed(visitor, change, message):
    page = send(visitor, **{"note": "My words", **change})
    assert page.status_code == 422
    assert message in page.text and 'value="My words"' in page.text and "<dialog" in page.text
    assert len(store_of(visitor).refunds(shop_of(visitor))) == 9


def test_a_used_ticket_never_changes_the_first_refund(visitor):
    ticket = new_refund_id()
    send(visitor, amount="100", ticket=ticket)
    for change in ({"amount": "200"}, {"order": "#2046", "amount": "100"}):
        assert "already used" in send(visitor, ticket=ticket, **change).text
    assert by_number(visitor, "#2047")["amount_paise"] == 10_000


@pytest.mark.parametrize("path", ["/desk/refunds", "/desk/orders", "/desk/refunds/x/answer",
                                  "/desk/refunds/x/again", "/desk/refunds/x/check"])
@pytest.mark.parametrize("origin", ["https://evil.example", ""])
def test_other_websites_cannot_press_our_buttons(visitor, path, origin):
    assert visitor.post(path, headers={"origin": origin}).status_code == 403


# -- answering and sending again ---------------------------------------------


def test_yes_closes_the_refund(visitor):
    done = answer(visitor, "#2041", "paid", "Statement, 29 Dec")
    assert done.headers["location"].endswith("?done=paid")
    page = visitor.get(done.headers["location"]).text
    assert "You confirmed it arrived" in page and "Statement, 29 Dec" in page
    assert "Closed as paid" in page
    assert "1 refund needs you" in visitor.get("/desk").text


def test_no_then_send_again_pays_once_however_often_it_is_clicked(visitor):
    answer(visitor, "#2036")
    old = by_number(visitor, "#2036")
    address = "/desk/refunds/%s/again" % old["refund_id"]
    with ThreadPoolExecutor(10) as pool:
        answers = list(pool.map(
            lambda _: visitor.post(address, follow_redirects=False), range(10)
        ))
    assert len({item.headers["location"] for item in answers}) == 1
    pay_all(visitor)
    new = by_number(visitor, "#2036")
    assert new["retry_of"] == old["refund_id"] and new["status"] == "succeeded"
    assert payouts(visitor, new["run_id"]) == 1
    assert "This was sent again" in visitor.get("/desk/refunds/" + old["refund_id"]).text


def test_a_failure_is_checked_with_the_provider_before_sending_again(visitor):
    failed = by_number(visitor, "#2019")
    address = "/desk/refunds/%s/again" % failed["refund_id"]
    with store_of(visitor).db.write() as conn:
        conn.execute("UPDATE demo_payouts SET status = 'succeeded' WHERE run_id = ?",
                     (failed["run_id"],))
    page = visitor.post(address)
    assert page.status_code == 409 and "Did Sana get the" in page.text
    assert by_number(visitor, "#2019")["retry_of"] is None


def test_a_silent_provider_means_nothing_is_sent_again(visitor):
    failed = by_number(visitor, "#2019")
    with store_of(visitor).db.write() as conn:
        conn.execute("UPDATE demo_payouts SET status = 'silent' WHERE run_id = ?",
                     (failed["run_id"],))
    page = visitor.post("/desk/refunds/%s/again" % failed["refund_id"])
    assert page.status_code == 409 and "did not give a clear answer" in page.text
    assert by_number(visitor, "#2019")["retry_of"] is None


@pytest.mark.parametrize("change, message", [
    ({"verdict": ""}, "Choose yes or no"), ({"how": "  "}, "Say how you checked"),
    ({"seen": "older"}, "Something new arrived"),
])
def test_an_answer_that_cannot_be_trusted_is_not_saved(visitor, change, message):
    page = answer(visitor, "#2041", **change)
    assert page.status_code == 422 and message in page.text
    assert "2 refunds need you" in visitor.get("/desk").text


def test_a_refund_nobody_asked_about_cannot_be_answered(visitor):
    assert "no longer needs an answer" in answer(visitor, "#2030", seen="x").text


def test_asking_the_provider_updates_a_refund_on_the_way(visitor):
    row = by_number(visitor, "#2044")
    with store_of(visitor).db.write() as conn:
        conn.execute("UPDATE demo_payouts SET status = 'succeeded' WHERE run_id = ?", (row["run_id"],))
    visitor.post("/desk/refunds/%s/check" % row["refund_id"])
    assert by_number(visitor, "#2044")["status"] == "succeeded"


def test_what_people_type_is_shown_as_text(visitor):
    bad = "<script>alert(1)</script>"
    visitor.post("/desk/orders", data={"number": bad, "customer": bad, "item": bad, "paid": "10"})
    send(visitor, order=bad, amount="10", note=bad)
    refund_id = by_number(visitor, bad)["refund_id"]
    for path in ("/desk", "/desk/refunds/" + refund_id, "/r/" + refund_id):
        page = visitor.get(path).text
        assert "<script>alert" not in page and "&lt;script&gt;alert" in page


# -- orders ------------------------------------------------------------------


def test_an_order_can_be_added_once(visitor):
    order = {"number": "#1", "customer": "Priya Menon", "item": "Napkins", "paid": "1,299.50"}
    assert "Order added" in visitor.post("/desk/orders", data=order).text
    again = visitor.post("/desk/orders", data=order)
    assert again.status_code == 422 and "already an order #1" in again.text
    assert store_of(visitor).open_orders(shop_of(visitor))[0]["left"] == 129_950


@pytest.mark.parametrize("change", [{"customer": " "}, {"paid": "free"}, {"item": "x" * 81}])
def test_a_half_filled_order_is_not_saved(visitor, change):
    order = {"number": "#1", "customer": "P", "item": "N", "paid": "10", **change}
    assert visitor.post("/desk/orders", data=order).status_code == 422
    assert store_of(visitor).order(shop_of(visitor), "#1") is None


def test_a_long_list_never_hides_a_refund_that_needs_a_person(visitor):
    store, shop = store_of(visitor), shop_of(visitor)
    assert {row["number"] for row in store.refunds(shop, limit=2)} == {"#2041", "#2036"}


# -- the customer's page -----------------------------------------------------


def test_the_customer_sees_their_refund_and_nothing_private(visitor):
    row = by_number(visitor, "#2041")
    page = TestClient(visitor.app).get("/r/" + row["refund_id"])
    assert "We are checking your refund" in page.text and "₹1,499" in page.text
    assert "Meera" not in page.text and row["run_id"] not in page.text
    assert page.headers["x-robots-tag"] == "noindex"


def test_an_old_link_follows_the_refund_that_replaced_it(visitor):
    old = by_number(visitor, "#2041")["refund_id"]
    answer(visitor, "#2041")
    assert "did not go through" in visitor.get("/r/" + old).text
    visitor.post("/desk/refunds/%s/again" % old)
    assert "on its way" in visitor.get("/r/" + old).text
    pay_all(visitor)
    assert "has been paid" in visitor.get("/r/" + old).text


@pytest.mark.parametrize("path", ["/r/rf_unknown", "/nothing"])
def test_a_wrong_address_gets_a_page_for_people(server, path):
    page = server.get(path, headers={"accept": "text/html"})
    assert page.status_code == 404 and "Not found" in page.text


# -- a real server -----------------------------------------------------------


@pytest.fixture()
def real(database, monkeypatch):
    provider = FakeProvider()
    monkeypatch.setattr(main, "HttpProvider", lambda url: provider)
    monkeypatch.setattr(Sender, "run_forever", lambda self, stop: None)
    monkeypatch.setenv("REVIEWERS", "asha:a-long-password,ravi:another-password")
    monkeypatch.setenv("INTEGRATION_API_KEY", "key")
    app = create_app(Settings(database, "t", "http://provider", "Asha Crafts", "hi@asha.example"))
    with TestClient(app, headers=HOME) as client:
        client.provider = provider
        yield client


ORDER = {"number": "A1", "customer": "Priya Menon", "item": "Lamp", "paid_paise": 50_000,
         "payment_id": "pay_9"}


def add_order(client, **change):
    return client.post("/v1/orders", json={**ORDER, **change},
                       headers={"Authorization": "Bearer key"})


def test_a_real_desk_needs_a_password_and_has_no_demo(real):
    assert real.get("/desk").status_code == 401
    assert real.get("/desk", auth=("asha", "wrong")).status_code == 401
    assert real.post("/demo", follow_redirects=False).status_code == 404
    real.cookies.set("demo_store", "main")
    assert real.get("/desk").status_code == 401
    page = real.get("/desk", auth=ASHA).text
    assert "Asha Crafts" in page and "No refunds yet" in page


def test_a_real_desk_without_people_says_what_to_set(real, monkeypatch):
    monkeypatch.delenv("REVIEWERS")
    page = real.get("/desk")
    assert page.status_code == 503 and "Set REVIEWERS" in page.text


def test_an_order_from_the_shops_website_is_refunded_through_the_real_provider(real):
    assert add_order(real).status_code == 201
    assert add_order(real).status_code == 409
    assert real.post("/v1/orders", json=ORDER).status_code == 401
    ticket = new_refund_id()
    form = {"order": "A1", "amount": "500", "ticket": ticket}
    assert real.post("/desk/refunds", data=form, auth=ASHA).status_code == 200
    Sender(store_of(real), real.provider).send_next()
    assert [paise for _, paise in real.provider.payouts] == [50_000]
    assert "Asha Crafts" in real.get("/r/" + ticket).text


def test_the_history_names_the_person_who_answered(real):
    add_order(real)
    ticket = new_refund_id()
    real.post("/desk/refunds", data={"order": "A1", "amount": "500", "ticket": ticket}, auth=ASHA)
    real.provider.plan_next("failed")
    Sender(store_of(real), real.provider).send_next()
    real.provider.finish(real.provider.references()[0], "succeeded")
    page = real.post("/desk/refunds/%s/check" % ticket, auth=ASHA).text
    seen = re.search(r'name="seen" value="(\w+)"', page).group(1)
    form = {"verdict": "paid", "how": "Statement", "seen": seen}
    assert "You confirmed" in real.post("/desk/refunds/%s/answer" % ticket, data=form, auth=ASHA).text
    ravi = real.get("/desk/refunds/" + ticket, auth=("ravi", "another-password")).text
    assert "asha confirmed it arrived" in ravi


def test_demo_refunds_never_reach_a_real_provider_nor_real_ones_the_demo(real):
    store = store_of(real)
    shop = demo.open_store(store)
    order = store.open_orders(shop)[0]
    desk = real.app.state.desk
    desk.send(shop, order["number"], "10", "", new_refund_id())
    assert Sender(store, real.provider).send_next() is None
    assert real.provider.references() == []

    add_order(real)
    desk.send("main", "A1", "500", "", new_refund_id())
    pretend = Sender(store, demo.DemoProvider(store), kind=DEMO_STORE)
    paid = [pretend.send_next(), pretend.send_next()]
    assert paid[0].outcome == "saved" and paid[1] is None
    assert Sender(store, real.provider, kind=REAL).send_next().outcome == "saved"
    assert len(real.provider.payouts) == 1


def test_a_late_success_shows_how_much_to_ask_back(real):
    add_order(real)
    desk, store = real.app.state.desk, store_of(real)
    ticket = new_refund_id()
    desk.send("main", "A1", "500", "", ticket)
    real.provider.plan_next("failed")
    Sender(store, real.provider).send_next()
    new = desk.send_again(desk.refund("main", ticket))
    Sender(store, real.provider).send_next()
    # The provider was wrong about the first one, and says so after the second was paid.
    real.provider.finish(real.provider.references()[0], "succeeded")
    desk.check(desk.refund("main", ticket))
    for refund_id in (ticket, new):
        mark = desk.details(desk.refund("main", refund_id), "asha")["mark"]
        desk.answer(desk.refund("main", refund_id), "paid", "Statement", mark, "asha")
    assert "Priya was paid ₹500 too much" in real.get("/desk/refunds/" + new, auth=ASHA).text


# -- the demo provider and its sender ----------------------------------------


def test_the_demo_provider_pays_a_reference_once_and_remembers_it(visitor):
    provider = demo.DemoProvider(store_of(visitor))
    assert provider.look_up("ws:a") is None
    assert provider.pay("ws:a", 100) == provider.pay("ws:a", 999) == Answer("succeeded", 100)
    silent = by_number(visitor, "#2036")
    with pytest.raises(NoAnswer):
        provider.look_up("%s:%s" % (silent["run_id"], silent["refund_id"]))


def test_a_demo_refund_is_paid_by_itself(database, monkeypatch):
    monkeypatch.setattr(main, "DEMO_WAIT", 0.0)
    with TestClient(create_app(Settings(database, "t")), headers=HOME) as client:
        client.post("/demo")
        send(client)
        deadline = time.time() + 20
        while by_number(client, "#2047")["status"] != "succeeded" and time.time() < deadline:
            time.sleep(0.1)
        assert by_number(client, "#2047")["status"] == "succeeded"


# -- light pages -------------------------------------------------------------


def test_pages_stay_small_and_still(visitor):
    row = by_number(visitor, "#2041")
    for path in ("/", "/desk", "/desk/refunds/" + row["refund_id"], "/r/" + row["refund_id"]):
        raw = visitor.get(path)
        assert raw.headers["content-encoding"] == "gzip", path
        assert int(raw.headers["content-length"]) < 6_000, path
    css = visitor.get("/static/app.css").text
    assert "infinite" not in css, "something would move all the time and keep the computer busy"


def test_files_are_kept_by_the_browser_until_they_change(visitor):
    page = visitor.get("/desk").text
    files = re.findall(r'(?:href|src)="(/static/[^"]+)"', page)
    assert len(files) == 7
    for path in files:
        assert "immutable" in visitor.get(path).headers["cache-control"], path
    assert "immutable" not in visitor.get("/static/app.css").headers.get("cache-control", "")
    assert visitor.get("/desk").headers["cache-control"] == "private, no-cache"
