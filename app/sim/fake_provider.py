"""A pretend payment provider. It keeps a list of payouts and moves no real money.

Run it on its own:

    python -m uvicorn app.sim.fake_provider:app --port 8050

``POST /next`` chooses how the next payment goes, so a demo can cause trouble on purpose.
"""

from __future__ import annotations

import threading
from typing import Literal

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.provider import Answer, NoAnswer

# "reply lost" pays the customer and then says nothing back.
Plan = Literal["succeeded", "failed", "pending", "reply lost"]


class FakeProvider:
    """``payouts`` is the truth: one entry each time money left the account."""

    def __init__(self, remembers_references: bool = True) -> None:
        self.payouts: list[tuple[str, int]] = []
        self._remembers_references = remembers_references
        self._refunds: dict[str, Answer] = {}
        self._next: Plan = "succeeded"
        self._lock = threading.Lock()

    def plan_next(self, plan: Plan) -> None:
        self._next = plan

    def pay(self, reference: str, amount_paise: int) -> Answer:
        with self._lock:
            if self._remembers_references and reference in self._refunds:
                return self._refunds[reference]
            plan, self._next = self._next, "succeeded"
            status = "succeeded" if plan == "reply lost" else plan
            answer = Answer(status, amount_paise)
            self._refunds[reference] = answer
            if status == "succeeded":
                self.payouts.append((reference, amount_paise))
        if plan == "reply lost":
            raise NoAnswer("the reply was lost")
        return answer

    def look_up(self, reference: str) -> Answer | None:
        with self._lock:
            return self._refunds.get(reference)

    def references(self) -> list[str]:
        """Every refund this provider was asked to pay."""
        with self._lock:
            return list(self._refunds)

    def finish(self, reference: str, status: str) -> None:
        """Settle a pending refund, or correct an answer that turned out wrong."""
        with self._lock:
            before = self._refunds[reference]
            self._refunds[reference] = Answer(status, before.amount_paise)
            if before.status != "succeeded" and status == "succeeded":
                self.payouts.append((reference, before.amount_paise))


class PayBody(BaseModel):
    reference: str
    amount_paise: int


class NextBody(BaseModel):
    plan: Plan


def create_app(provider: FakeProvider | None = None) -> FastAPI:
    fake = provider or FakeProvider()
    api = FastAPI(title="Fake payment provider")

    def view(answer: Answer) -> dict:
        return {"status": answer.status, "amount_paise": answer.amount_paise}

    @api.post("/refunds")
    def pay(body: PayBody) -> JSONResponse:
        try:
            return JSONResponse(view(fake.pay(body.reference, body.amount_paise)))
        except NoAnswer as exc:
            return JSONResponse({"error": str(exc)}, status_code=504)

    @api.get("/refunds/{reference}")
    def look_up(reference: str) -> JSONResponse:
        answer = fake.look_up(reference)
        if answer is None:
            return JSONResponse({"error": "unknown_refund"}, status_code=404)
        return JSONResponse(view(answer))

    @api.post("/next")
    def plan_next(body: NextBody) -> dict:
        fake.plan_next(body.plan)
        return {"plan": body.plan}

    @api.get("/payouts")
    def payouts() -> list[dict]:
        return [{"reference": name, "amount_paise": paise} for name, paise in fake.payouts]

    return api


app = create_app()
