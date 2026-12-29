"""The demo story: two customers, one crash, one wrong answer, one person who decides.

The real rules, store and sender run against a pretend provider and a throwaway database.
The numbers on the page come from that run. The simple version runs the same day next to it.
The result is always the same, so one run is kept until the server restarts.
"""

from __future__ import annotations

import tempfile
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from app.domain.model import Decision
from app.integration import IntegrationService
from app.sender import Sender, reference
from app.sim.fake_provider import FakeProvider
from app.sim.naive_sender import NaiveSender
from app.store import Store

AMOUNT = 100_000


class PowerCut(BaseException):
    """Stops a sender in the middle of its work, like pulling the plug."""


@dataclass(frozen=True)
class Scene:
    title: str
    happened: str
    explained: str
    # (refund, status) pairs for the customer in this scene
    refunds: tuple[tuple[str, str], ...]
    recorded_paise: int
    left_account_paise: int
    simple_left_account_paise: int
    owed_paise: int
    paid_twice_paise: int


def _pull_plug(step: str) -> None:
    if step == "after paying":
        raise PowerCut()


class _Day:
    """Both apps, each with its own provider, on the same day."""

    def __init__(self, folder: Path) -> None:
        self._clock = 2_000_000_000.0
        self.store = Store(folder / "story.db")
        self.store.initialize()
        self.bank = FakeProvider()
        self.service = IntegrationService(self.store, self.bank)
        self.simple_bank = FakeProvider()
        self._simple_file = folder / "done.txt"
        self.scenes: list[Scene] = []
        self._already = self._simple_already = 0
        self.new_customer()

    def new_customer(self) -> None:
        self.ws = self.service.create_workspace("demo", "pay", AMOUNT).workspace_id
        self._already = self._out(self.bank)
        self._simple_already = self._out(self.simple_bank)

    @staticmethod
    def _out(bank: FakeProvider) -> int:
        return sum(paise for _, paise in bank.payouts)

    def send(self, crash: bool = False) -> None:
        self._clock += 60
        extra = {"checkpoint": _pull_plug} if crash else {}
        sender = Sender(self.store, self.bank, clock=lambda: self._clock, **extra)
        try:
            while sender.send_next() is not None:
                pass
        except PowerCut:
            pass

    def simple_send(self, refund_id: str, crash: bool = False) -> None:
        extra = {"checkpoint": _pull_plug} if crash else {}
        try:
            NaiveSender(self._simple_file, self.simple_bank, **extra).send(refund_id, AMOUNT)
        except PowerCut:
            pass

    def decide(self, refund_id: str, verdict: str, reason: str) -> None:
        mark = self.store.result(self.ws, "pay").row(refund_id).mark
        outcome = self.store.decide(
            self.ws, "pay", Decision(refund_id, verdict, "Asha", reason, mark)
        )
        if outcome != "saved":
            raise RuntimeError("the story could not save a decision: %s" % outcome)

    def scene(self, title: str, happened: str, explained: str) -> None:
        result = self.store.result(self.ws, "pay")
        self.scenes.append(
            Scene(
                title,
                happened,
                explained,
                tuple((row.refund_id, row.status) for row in result.rows),
                result.confirmed_paise,
                self._out(self.bank) - self._already,
                self._out(self.simple_bank) - self._simple_already,
                AMOUNT,
                result.paid_twice_paise,
            )
        )


@cache
def tell() -> tuple[Scene, ...]:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        day = _Day(Path(folder))

        day.service.register_refund(day.ws, "R1", AMOUNT, send=True)
        day.send(crash=True)
        day.simple_send("first", crash=True)
        day.scene(
            "The power goes out",
            "A customer is owed ₹1,000. Both apps ask the provider to pay. The money "
            "goes out, and both apps die before they can write that down.",
            "This app wrote a note before it asked, so it knows the money may be gone.",
        )

        day.send()
        day.simple_send("first")
        day.scene(
            "Both apps start again",
            "Each app finds a refund that looks unfinished.",
            "This app asks the provider what happened, and learns the refund was paid. "
            "The simple app just pays again.",
        )

        day.new_customer()
        day.bank.plan_next("failed")
        day.simple_bank.plan_next("failed")
        day.service.register_refund(day.ws, "R1", AMOUNT, send=True)
        day.send()
        before = set(day.simple_bank.references())
        day.simple_send("second")
        simple_failed = (set(day.simple_bank.references()) - before).pop()
        day.scene(
            "A second customer, and a failure",
            "Another customer is owed ₹1,000. The provider says the refund failed.",
            "Nobody has been paid yet, so a retry is needed.",
        )

        day.service.register_refund(day.ws, "R2", AMOUNT, retry_of="R1", send=True)
        refused = day.service.register_refund(
            day.ws, "R3", AMOUNT, retry_of="R1", send=True
        )
        day.send()
        day.simple_send("second-retry-1")
        day.simple_send("second-retry-2")
        day.scene(
            "Support clicks retry twice",
            "The page was slow, so the button got pressed two times.",
            "This app allows one retry for each failed refund and refuses the second "
            "click (%s). The simple app pays for both clicks." % refused.reason,
        )

        day.bank.finish(reference(day.ws, "R1"), "succeeded")
        day.simple_bank.finish(simple_failed, "succeeded")
        day.service.submit_delivery(day.ws, "late", "late", "R1", "succeeded", AMOUNT)
        day.scene(
            "The provider was wrong",
            "Late news: the refund it called failed had worked after all.",
            "No app can prevent this one, because the provider gave a wrong answer. This "
            "app notices, stops counting the money as settled, and asks for a person.",
        )

        day.decide("R1", "paid", "Both refunds are on the bank statement")
        day.decide("R2", "paid", "Both refunds are on the bank statement")
        day.scene(
            "A person closes the case",
            "Asha checks the bank statement and writes down the result.",
            "Now the record matches the bank, and it says how much to get back.",
        )
        day.store.close()
        return tuple(day.scenes)
