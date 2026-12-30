"""What a shop owner does at the desk: send a refund, answer a question, send it again.

This turns the engine's words into plain ones. It decides nothing about money itself.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.desk_store import DeskStore, OrderExists, new_refund_id
from app.domain.model import VERDICTS, Decision, RefundIntent
from app.domain.money import MoneyError, parse_rupees, rupees
from app.errors import LabError
from app.integration import IntegrationError, IntegrationService

INDIA = timezone(timedelta(hours=5, minutes=30))
REFUND_ID = re.compile(r"rf_[A-Za-z0-9_-]{22}")
KINDS = {
    "you": "Needs you",
    "way": "On the way",
    "paid": "Paid",
    "no": "Didn't go through",
}
STOPPED = "We stopped here so %s is not paid twice."
WHY = {
    "terminal_conflict": "Your payment provider said this refund failed, and also said it worked. "
    + STOPPED,
    "amount_mismatch": "Your payment provider named a different amount from the one you sent to %s.",
    "currency_mismatch": "Your payment provider named a different currency for %s.",
    "event_identity_conflict": "Your payment provider contradicted itself about the refund to %s.",
    "original_unsettled": "This was sent again after a refund that failed. Now the first one may "
    "have worked too, so %s may have been paid twice.",
    "decision_outdated": "You answered this before, then new information arrived about %s.",
    "send_stuck": "We asked your payment provider 8 times and got no clear answer. "
    "We stopped asking, so nothing more is sent to %s until you check.",
}


class Problem(Exception):
    """Something the person can fix. The text is shown to them as it is."""


@dataclass(frozen=True)
class Refund:
    refund_id: str
    run_id: str
    store_id: str
    number: str
    customer: str
    item: str
    note: str
    amount_paise: int
    kind: str
    sent_at: str
    why: str
    retry_of: str | None = None
    retried_as: str | None = None

    @property
    def first_name(self) -> str:
        return self.customer.split()[0]

    @property
    def label(self) -> str:
        return "Sent again" if self.kind == "no" and self.retried_as else KINDS[self.kind]


@dataclass(frozen=True)
class Moment:
    at: str
    kind: str
    title: str
    detail: str = ""


def kind_of(status: str, send: str | None) -> str:
    if status == "review" or (status == "pending" and send == "stuck"):
        return "you"
    return {"pending": "way", "succeeded": "paid", "failed": "no"}[status]


def explain(codes: list[str], customer: str) -> str:
    return " ".join(WHY[code] % customer.split()[0] for code in codes)


def _refund(row: dict) -> Refund:
    kind = kind_of(row["status"], row["send"])
    codes = row["reasons"].split(",") if row["reasons"] else ["send_stuck"]
    return Refund(
        row["refund_id"], row["run_id"], row["store_id"], row["number"], row["customer"],
        row["item"], row["note"], row["amount_paise"], kind, row["created_at"],
        explain(codes, row["customer"]) if kind == "you" else "",
        row["retry_of"], row["retried_as"],
    )


def when(at: str, clock: bool = False) -> str:
    local = datetime.fromisoformat(at).astimezone(INDIA)
    day = "%d %s" % (local.day, local.strftime("%b"))
    if not clock:
        return day
    return "%s, %d:%s" % (day, local.hour % 12 or 12, local.strftime("%M %p").lower())


class Desk:
    def __init__(
        self, store: DeskStore, engine: IntegrationService, send_after: float = 0.0
    ) -> None:
        self.store = store
        self._engine = engine
        # The demo waits a moment before sending, so you can see "On the way".
        self._send_after = send_after

    # -- looking ---------------------------------------------------------

    def board(self, store_id: str) -> dict:
        refunds = [_refund(row) for row in self.store.refunds(store_id)]
        money = dict.fromkeys(KINDS, 0)
        count = 0
        for row in self.store.totals(store_id):
            money[kind_of(row["status"], row["send"])] += int(row["paise"])
            count += row["count"]
        return {
            "needs": [refund for refund in refunds if refund.kind == "you"],
            "refunds": sorted(refunds, key=lambda refund: refund.sent_at, reverse=True),
            "money": money,
            "count": count,
        }

    def refund(self, store_id: str, refund_id: str) -> Refund:
        row = self.store.refund(refund_id)
        if row is None or row["store_id"] != store_id:
            raise LabError(404, "There is no such refund here.")
        return _refund(row)

    def tracked(self, refund_id: str) -> Refund:
        """The refund a customer follows. If it was sent again, they see the newest one."""
        row = self.store.refund(refund_id)
        if row is None:
            raise LabError(404, "There is no refund at this address.", "Ask the store for a new link.")
        while row["retried_as"]:
            row = self.store.refund(row["retried_as"])
        return _refund(row)

    def details(self, refund: Refund, person: str) -> dict:
        result = self._result(refund)
        return {
            "mark": result.row(refund.refund_id).mark,
            "decided": result.row(refund.refund_id).decided_by is not None,
            "history": self._history(refund, person),
            "paid_twice_paise": result.paid_twice_paise,
        }

    def _result(self, refund: Refund):
        payment = self.store.run_payments(refund.run_id)[0]
        return self.store.result(refund.run_id, payment.payment_id)

    def _history(self, refund: Refund, person: str) -> list[Moment]:
        moments = [
            Moment(refund.sent_at, "way", "You sent it again" if refund.retry_of
                   else "You sent the refund", refund.note)
        ]
        answered: set[str] = set()
        for said in self.store.what_was_said(refund.run_id, refund.refund_id):
            status, detail = said["status"], ""
            if status == "pending":
                kind, title = "way", "Provider is working on it"
            elif status == "succeeded":
                kind, title = "paid", "Provider said it was paid"
            else:
                kind, title = "no", "Provider said it failed"
            if said["currency"] != "INR":
                kind, detail = "you", "It named another currency, %s." % said["currency"]
            elif said["amount_paise"] != refund.amount_paise:
                kind = "you"
                detail = "It named a different amount, %s." % rupees(said["amount_paise"])
            elif {"succeeded", "failed"} <= answered | {status} and status not in answered:
                detail = "This does not match the earlier answer."
            answered.add(status)
            moments.append(Moment(said["first_at"], kind, title, detail))
        for found in self.store.findings(refund.run_id):
            if found["kind"] == "send_stuck" and found["refund_id"] == refund.refund_id:
                moments.append(Moment(found["created_at"], "you", "No clear answer after 8 tries",
                                      "We stopped asking. The money may or may not have moved."))
        for decided in self.store.decision_history(refund.run_id, refund.refund_id):
            who = "You" if decided["reviewer"] == person else decided["reviewer"]
            paid = decided["verdict"] == "paid"
            moments.append(Moment(decided["decided_at"], "paid" if paid else "no",
                                  who + (" confirmed it arrived" if paid
                                         else " confirmed it did not arrive"),
                                  decided["reason"]))
        # Sorting keeps the order above for things that happened in the same second.
        return sorted(moments, key=lambda moment: datetime.fromisoformat(moment.at))

    # -- doing -----------------------------------------------------------

    def add_order(
        self, shop: dict, number: str, customer: str, item: str, paid: str
    ) -> None:
        number, customer, item = (" ".join(text.split()) for text in (number, customer, item))
        if not number or not customer or not item:
            raise Problem("Fill in the order number, the customer and the item.")
        if max(map(len, (number, customer, item))) > 80:
            raise Problem("Keep each field under 80 characters.")
        try:
            self.store.add_order(shop, number, customer, item, parse_rupees(paid))
        except MoneyError:
            raise Problem("Enter the amount the customer paid, like 1299.") from None
        except OrderExists:
            raise Problem("There is already an order %s." % number) from None

    def send(self, store_id: str, number: str, amount: str, note: str, ticket: str) -> str:
        """Send a refund once, however often the button is clicked.

        ``ticket`` is made when the form opens and becomes the refund's ID. A second click
        carries the same ticket, so it finds the first refund and does not send another.
        """
        order = self.store.order(store_id, number)
        if order is None:
            raise Problem("Choose an order first.")
        if not REFUND_ID.fullmatch(ticket):
            raise Problem("This form is out of date. Open it again.")
        try:
            paise = parse_rupees(amount)
        except MoneyError:
            raise Problem("Enter an amount above zero, like 1299 or 450.50.") from None
        note = " ".join(note.split())[:200]
        used = self.store.refund(ticket)
        if used is not None and used["run_id"] != order["run_id"]:
            raise Problem("This form was already used. Open it again.")
        intent = RefundIntent(ticket, order["payment_id"], paise)
        result = self.store.send_refund(order["run_id"], intent, note, self._soon())
        if result.accepted:
            return ticket
        raise Problem({
            "over_refund": "That is more than what is left to refund on this order.",
            "refund_id_conflict": "This form was already used. Open it again.",
            "refund_limit_reached": "This order already has 50 refunds, which is the most it can have.",
        }.get(result.reason, "This refund could not be sent."))

    def send_again(self, refund: Refund) -> str:
        """Replace a failed refund. Asks the provider first, because "failed" can be wrong."""
        if refund.retried_as:
            return refund.retried_as
        row = self._result(refund).row(refund.refund_id)
        if row.status == "failed" and row.decided_by is None:
            self.check(refund)
        payment = self.store.run_payments(refund.run_id)[0]
        intent = RefundIntent(
            new_refund_id(), payment.payment_id, refund.amount_paise, retry_of=refund.refund_id
        )
        result = self.store.send_refund(refund.run_id, intent, refund.note, self._soon())
        if result.accepted:
            return intent.refund_id
        if result.reason == "already_retried":
            return self.store.refund(refund.refund_id)["retried_as"]
        raise Problem("Your provider has not confirmed that this one failed, so we did not send "
                      "another. Try again later.")

    def check(self, refund: Refund) -> None:
        """Ask the provider about this refund now."""
        try:
            self._engine.ask_provider(refund.run_id, refund.refund_id)
        except IntegrationError as exc:
            raise Problem("Your payment provider did not give a clear answer. Try again later.") from exc

    def answer(self, refund: Refund, verdict: str, how: str, seen: str, person: str) -> None:
        how = " ".join(how.split())
        if verdict not in VERDICTS:
            raise Problem("Choose yes or no first.")
        if not how:
            raise Problem("Say how you checked, so your team can trust this later.")
        if len(how) > 500:
            raise Problem("Keep it under 500 characters.")
        payment = self.store.run_payments(refund.run_id)[0]
        decision = Decision(refund.refund_id, verdict, person, how, seen)
        outcome = self.store.decide(refund.run_id, payment.payment_id, decision)
        if outcome == "evidence_changed":
            raise Problem("Something new arrived while you were reading, so nothing was saved. "
                          "Look again before you answer.")
        if outcome == "not_waiting":
            raise Problem("This refund no longer needs an answer. Nothing was saved.")

    def _soon(self) -> float:
        return time.time() + self._send_after
