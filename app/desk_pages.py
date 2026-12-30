"""The website: front page, desk and the page a customer sees."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel, ConfigDict, StringConstraints

from app import demo
from app.desk import KINDS, Desk, Problem, Refund, explain, kind_of
from app.desk_store import MAIN_STORE, OrderExists, new_refund_id
from app.errors import LabError
from app.integration import IntegrationError
from app.integration_api import Identifier, Paise, require_api_key
from app.reviews import from_this_site, reviewers, security, sign_in
from app.store import DEMO_STORE

COOKIE = "demo_store"
WEEK = 7 * 24 * 3600

# Shown once after something was done. The page only accepts these names.
DONE = {
    "sent": "It is on its way",
    "again": "Sent again. It is on its way",
    "paid": "Closed as paid",
    "not_paid": "Saved. You can send it again.",
    "checked": "We asked your provider. This page is up to date.",
    "order": "Order added",
}

HEADERS = {
    # Going back is instant, but nothing is shown again without asking the server.
    "Cache-Control": "private, no-cache",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "X-Robots-Tag": "noindex",
}

router = APIRouter()
Text = Annotated[str, Form()]


def _page(request: Request, name: str, context: dict[str, Any], status: int = 200) -> Response:
    context = {"kinds": KINDS, "done": DONE.get(request.query_params.get("done", "")), **context}
    return request.app.state.templates.TemplateResponse(
        request=request, name=name, context=context, status_code=status, headers=HEADERS
    )


def _go(path: str, done: str = "") -> Response:
    return RedirectResponse(path + ("?done=" + done if done else ""), status_code=303)


def the_desk(request: Request) -> Desk:
    desk = getattr(request.app.state, "desk", None)
    if desk is None:
        raise LabError(503, "The database is not available.", "Try again in a minute.")
    return desk


class Visit:
    """Who is at the desk, and which store it is.

    A real server has one store and its people sign in. A demo server gives each visitor a
    store of their own, and only their cookie opens it.
    """

    def __init__(self, request: Request, desk: Annotated[Desk, Depends(the_desk)],
                 credentials=Depends(security)) -> None:
        self.desk = desk
        self.request = request
        if request.app.state.settings.provider_url:
            if not reviewers():
                raise LabError(503, "Nobody can sign in yet.",
                               "Set REVIEWERS, for example asha:a-long-password.")
            self.person = sign_in(credentials)
            self.shop = desk.store.shop(MAIN_STORE)
        else:
            self.person = "demo visitor"
            self.shop = _demo_shop(request, desk)
        if self.shop is None:
            raise NoStore()

    @property
    def store_id(self) -> str:
        return self.shop["store_id"]


class NoStore(Exception):
    pass


async def open_front_page(request: Request, exc: Exception) -> Response:
    return _go("/")


def _demo_shop(request: Request, desk: Desk) -> dict | None:
    shop = desk.store.shop(request.cookies.get(COOKIE, ""))
    return shop if shop and shop["kind"] == DEMO_STORE else None


At = Annotated[Visit, Depends()]
SAME_SITE = [Depends(from_this_site)]


# -- for everyone ------------------------------------------------------------


def _sample() -> tuple[list[Refund], dict[str, int]]:
    """The demo store's refunds without a database, for pictures of the app."""
    refunds, money = [], dict.fromkeys(KINDS, 0)
    for number, customer, item, amount, days, clock, answers in demo.SENT:
        status = {0: "pending", 2: "review"}.get(len(answers)) or answers[0][1]
        kind = kind_of(status, "done" if answers else "stuck")
        refunds.append(Refund("", "", "", number, customer, item, "", amount * 100, kind,
                              demo.moment(days, clock), explain(
                                  ["terminal_conflict" if answers else "send_stuck"], customer)))
        money[kind] += amount * 100
    return refunds, money


@router.get("/")
def front(request: Request) -> Response:
    refunds, money = _sample()
    needs = [refund for refund in refunds if refund.kind == "you"]
    answer = _page(request, "front.html", {
        "needs": needs, "refunds": refunds, "money": money, "count": len(refunds),
        "sample": True,
        "real": bool(request.app.state.settings.provider_url),
    })
    answer.headers["Cache-Control"] = "public, max-age=300"
    del answer.headers["X-Robots-Tag"]
    return answer


@router.get("/sample")
def sample(request: Request) -> Response:
    """What a customer sees, using a made up refund."""
    refund = _sample()[0][0]
    return _page(request, "track.html", {
        "refund": refund, "shop": {"name": demo.NAME, "email": demo.EMAIL}, "sample": True
    })


@router.get("/r/{refund_id}")
def track(request: Request, refund_id: str, desk: Annotated[Desk, Depends(the_desk)]) -> Response:
    refund = desk.tracked(refund_id)
    return _page(request, "track.html", {
        "refund": refund, "shop": desk.store.shop(refund.store_id), "live": refund.kind == "way"
    })


@router.post("/demo")
def open_demo(request: Request, desk: Annotated[Desk, Depends(the_desk)],
              order: Text = "") -> Response:
    """Open the visitor's demo store, at one order's refund if they clicked on one."""
    if request.app.state.settings.provider_url:
        raise LabError(404, "This server has no demo stores.")
    shop = _demo_shop(request, desk)
    store_id = shop["store_id"] if shop else demo.open_store(desk.store)
    found = [row["refund_id"] for row in desk.store.refunds(store_id)
             if order and row["number"] == order and row["retried_as"] is None]
    answer = _go("/desk/refunds/" + found[0] if found else "/desk")
    if shop is None:
        proto = request.headers.get("x-forwarded-proto", request.url.scheme)
        answer.set_cookie(COOKIE, store_id, max_age=WEEK, httponly=True,
                          samesite="lax", secure=proto == "https")
    return answer


# -- the desk ----------------------------------------------------------------


def _board(at: Visit, status: int = 200, **more: Any) -> Response:
    board = at.desk.board(at.store_id)
    return _page(at.request, "desk.html", {
        "shop": at.shop, "orders": at.desk.store.open_orders(at.store_id),
        "ticket": new_refund_id(), "live": board["money"]["way"] > 0, **board, **more,
    }, status)


@router.get("/desk")
def desk_home(at: At) -> Response:
    return _board(at, panel=bool(at.request.query_params.get("send")))


@router.post("/desk/refunds", dependencies=SAME_SITE)
def send(at: At, order: Text = "", amount: Text = "", note: Text = "", ticket: Text = "") -> Response:
    try:
        at.desk.send(at.store_id, order, amount, note, ticket)
    except Problem as problem:
        return _board(at, 422, panel=True, problem=str(problem),
                      typed={"order": order, "amount": amount, "note": note})
    return _go("/desk", "sent")


@router.get("/desk/orders/new")
def new_order(at: At) -> Response:
    return _page(at.request, "order.html", {"shop": at.shop, "typed": {}})


@router.post("/desk/orders", dependencies=SAME_SITE)
def add_order(at: At, number: Text = "", customer: Text = "", item: Text = "",
              paid: Text = "") -> Response:
    try:
        at.desk.add_order(at.shop, number, customer, item, paid)
    except Problem as problem:
        typed = {"number": number, "customer": customer, "item": item, "paid": paid}
        return _page(at.request, "order.html",
                     {"shop": at.shop, "typed": typed, "problem": str(problem)}, 422)
    return _go("/desk", "order")


def _refund_page(at: Visit, refund_id: str, status: int = 200, **more: Any) -> Response:
    refund = at.desk.refund(at.store_id, refund_id)
    return _page(at.request, "refund.html", {
        "shop": at.shop, "refund": refund, "live": refund.kind == "way",
        "link": str(at.request.url_for("track", refund_id=refund_id)).replace(
            "http://", at.request.headers.get("x-forwarded-proto", at.request.url.scheme) + "://", 1
        ),
        **at.desk.details(refund, at.person), **more,
    }, status)


@router.get("/desk/refunds/{refund_id}")
def refund(at: At, refund_id: str) -> Response:
    return _refund_page(at, refund_id)


@router.post("/desk/refunds/{refund_id}/answer", dependencies=SAME_SITE)
def answer(at: At, refund_id: str, verdict: Text = "", how: Text = "", seen: Text = "") -> Response:
    try:
        at.desk.answer(at.desk.refund(at.store_id, refund_id), verdict, how, seen, at.person)
    except Problem as problem:
        return _refund_page(at, refund_id, 422, problem=str(problem),
                            typed={"verdict": verdict, "how": how})
    return _go("/desk/refunds/" + refund_id, verdict)


@router.post("/desk/refunds/{refund_id}/again", dependencies=SAME_SITE)
def again(at: At, refund_id: str) -> Response:
    try:
        new = at.desk.send_again(at.desk.refund(at.store_id, refund_id))
    except Problem as problem:
        return _refund_page(at, refund_id, 409, problem=str(problem))
    return _go("/desk/refunds/" + new, "again")


@router.post("/desk/refunds/{refund_id}/check", dependencies=SAME_SITE)
def check(at: At, refund_id: str) -> Response:
    try:
        at.desk.check(at.desk.refund(at.store_id, refund_id))
    except Problem as problem:
        return _refund_page(at, refund_id, 409, problem=str(problem))
    return _go("/desk/refunds/" + refund_id, "checked")


# -- orders from the shop's own website --------------------------------------

Words = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]


class OrderBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    number: Words
    customer: Words
    item: Words
    paid_paise: Paise
    payment_id: Identifier


api = APIRouter(prefix="/v1", dependencies=[Depends(require_api_key)])


@api.post("/orders", status_code=201)
def post_order(request: Request, body: OrderBody) -> dict:
    """Add an order to this server's store. Sending the same number again adds nothing."""
    desk = getattr(request.app.state, "desk", None)
    if desk is None:
        raise IntegrationError(503, "storage unavailable")
    shop = desk.store.shop(MAIN_STORE)
    if shop is None:
        raise IntegrationError(409, "this server has no store, because PROVIDER_URL is not set")
    try:
        run_id = desk.store.add_order(
            shop, body.number, body.customer, body.item, body.paid_paise, body.payment_id
        )
    except OrderExists:
        raise IntegrationError(409, "this order already exists") from None
    return {"number": body.number, "workspace_id": run_id}
