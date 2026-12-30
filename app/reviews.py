"""The page where a named person closes a refund the app cannot decide.

It exists only when ``REVIEWERS`` is set, for example ``asha:a-long-password``. Each person
signs in with their own password, so the name on a decision is the name that signed in.
"""

from __future__ import annotations

import hmac
import os
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from app.domain.model import VERDICTS, Decision
from app.errors import LabError
from app.integration import IntegrationError, IntegrationService

REVIEWERS_ENV = "REVIEWERS"
MIN_PASSWORD = 12
MAX_REASON = 500

REASONS = {
    "terminal_conflict": "The provider said this refund worked and also said it failed.",
    "amount_mismatch": "The provider reported a different amount from the one we asked for.",
    "currency_mismatch": "The provider reported a different currency.",
    "event_identity_conflict": (
        "One event ID was used for two different messages, so neither can be trusted."
    ),
    "original_unsettled": (
        "This is a retry, and the refund it replaced may have worked too. "
        "The customer may have been paid twice."
    ),
    "decision_outdated": "Someone decided this before, then new information arrived.",
    "send_stuck": "We asked the provider to pay and never got a usable answer.",
}

# So the page cannot be cached, or hidden inside another site to steal a click.
SAFE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'",
}


def reviewers() -> dict[str, str]:
    """Names and passwords from the environment. A bad entry closes the whole page."""
    people: dict[str, str] = {}
    for entry in os.environ.get(REVIEWERS_ENV, "").split(","):
        if not entry.strip():
            continue
        name, _, password = entry.strip().partition(":")
        if not name or name in people or len(password) < MIN_PASSWORD:
            raise LabError(
                503,
                "the review page is not set up correctly",
                "Each entry in REVIEWERS needs its own name and a password of at least "
                "%d characters." % MIN_PASSWORD,
            )
        people[name] = password
    return people


class SignInNeeded(Exception):
    pass


security = HTTPBasic(auto_error=False)


def signed_in(credentials: HTTPBasicCredentials | None = Depends(security)) -> str:
    return sign_in(credentials)


def sign_in(credentials: HTTPBasicCredentials | None) -> str:
    people = reviewers()
    if not people:
        raise LabError(404, "not found")
    if credentials is not None:
        password = people.get(credentials.username, "")
        given = credentials.password.encode("utf-8")
        if hmac.compare_digest(password.encode("utf-8"), given) and password:
            return credentials.username
    raise SignInNeeded()


async def ask_to_sign_in(request: Request, exc: Exception) -> Response:
    return Response(
        "Sign in to review refunds.",
        status_code=401,
        headers={"WWW-Authenticate": 'Basic realm="Refund reviews"', **SAFE_HEADERS},
    )


def from_this_site(request: Request) -> None:
    """Browsers send the password by themselves, so another site could post this form.

    They also say which site a form came from, and other sites cannot fake that.
    """
    origin = request.headers.get("origin", "")
    if not origin or urlsplit(origin).netloc != request.headers.get("host", ""):
        raise LabError(403, "This form has to be sent from this website itself.")


router = APIRouter(prefix="/reviews")


def _service(request: Request) -> IntegrationService:
    service = getattr(request.app.state, "integration", None)
    if service is None:
        raise LabError(503, "the database is not available", "Check /health.")
    return service


def _page(request: Request, name: str, context: dict[str, Any], status: int = 200) -> Response:
    return request.app.state.templates.TemplateResponse(
        request=request, name=name, context=context, status_code=status, headers=SAFE_HEADERS
    )


def _explain(reasons: list[str], send: str | None, status: str) -> list[str]:
    codes = list(reasons)
    if send == "stuck" and status == "pending":
        codes.append("send_stuck")
    return [REASONS.get(code, code) for code in codes]


def _case(service: IntegrationService, workspace_id: str, refund_id: str) -> dict[str, Any]:
    try:
        workspace = service.workspace(workspace_id)
    except IntegrationError as exc:
        raise LabError(404, "there is no such refund") from exc
    store = service.store
    # Sends first, for the same reason as in IntegrationService.status.
    send = store.send_states(workspace_id).get(refund_id)
    result = store.result(workspace_id, workspace.payment_id)
    rows = {row.refund_id: row for row in result.rows}
    if refund_id not in rows:
        raise LabError(404, "there is no such refund")
    row = rows[refund_id]
    waiting = row.status == "review" or (send == "stuck" and row.status == "pending")
    related = [
        other for other in result.rows
        if other.refund_id == row.retry_of or other.retry_of == refund_id
    ]
    return {
        "workspace": workspace,
        "row": row,
        "waiting": waiting,
        "why": _explain(list(row.reasons), send, row.status) if waiting else [],
        "said": store.what_was_said(workspace_id, refund_id),
        "history": store.decision_history(workspace_id, refund_id),
        "related": related,
        "paid_twice_paise": result.paid_twice_paise,
        "can_ask": service.provider is not None and send is not None,
    }


@router.get("", response_class=HTMLResponse)
def queue(request: Request, reviewer: str = Depends(signed_in)) -> Response:
    waiting = [
        {**item, "why": _explain(item["reasons"].split(",") if item["reasons"] else [],
                                 item["send"], item["status"])}
        for item in _service(request).store.waiting_for_a_person()
    ]
    return _page(request, "reviews.html", {"waiting": waiting, "reviewer": reviewer})


@router.get("/{workspace_id}/{refund_id}", response_class=HTMLResponse)
def case(
    request: Request, workspace_id: str, refund_id: str, reviewer: str = Depends(signed_in)
) -> Response:
    context = _case(_service(request), workspace_id, refund_id)
    return _page(request, "review.html", {**context, "reviewer": reviewer, "problem": ""})


@router.post("/{workspace_id}/{refund_id}", dependencies=[Depends(from_this_site)])
async def decide(
    request: Request, workspace_id: str, refund_id: str, reviewer: str = Depends(signed_in)
) -> Response:
    form = await request.form()
    service = _service(request)
    context = _case(service, workspace_id, refund_id)
    verdict = str(form.get("verdict", ""))
    reason = " ".join(str(form.get("reason", "")).split())

    problem = ""
    if verdict not in VERDICTS:
        problem = "Choose whether the customer was paid."
    elif not reason:
        problem = "Write down how you know. The next person will need it."
    elif len(reason) > MAX_REASON:
        problem = "Keep the reason under %d characters." % MAX_REASON
    if problem:
        return _page(
            request, "review.html", {**context, "reviewer": reviewer, "problem": problem}, 422
        )

    decision = Decision(refund_id, verdict, reviewer, reason, str(form.get("seen", "")))
    outcome = service.store.decide(
        workspace_id, context["workspace"].payment_id, decision
    )
    if outcome != "saved":
        problem = {
            "evidence_changed": "New information arrived while you were reading. "
            "Nothing was saved. Look again before you decide.",
            "not_waiting": "This refund no longer needs a decision. Nothing was saved.",
        }[outcome]
        context = _case(service, workspace_id, refund_id)
        return _page(
            request, "review.html", {**context, "reviewer": reviewer, "problem": problem}, 409
        )
    return RedirectResponse("/reviews/%s/%s" % (workspace_id, refund_id), status_code=303)


@router.post("/{workspace_id}/{refund_id}/ask", dependencies=[Depends(from_this_site)])
def ask(
    request: Request, workspace_id: str, refund_id: str, reviewer: str = Depends(signed_in)
) -> Response:
    service = _service(request)
    problem = ""
    try:
        outcome = service.ask_provider(workspace_id, refund_id)
        if outcome.outcome == "not_known_to_provider":
            problem = "The provider has no record of this refund."
    except IntegrationError as exc:
        problem = "Could not ask: %s." % exc.message
    if problem:
        context = _case(service, workspace_id, refund_id)
        return _page(request, "review.html", {**context, "reviewer": reviewer, "problem": problem})
    return RedirectResponse("/reviews/%s/%s" % (workspace_id, refund_id), status_code=303)
