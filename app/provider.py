"""How the sender talks to a payment provider.

Two calls are enough: pay a refund, and ask about a refund. Both name the refund by our
own reference, so the provider can tell a repeat from a new request.

Only the fake provider in ``app/sim/fake_provider.py`` speaks this today. A real provider
needs its own small class with the same two methods.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Protocol

# Must stay well under the sender's hold time. See Sender.
TIMEOUT_SECONDS = 10.0


class NoAnswer(Exception):
    """We asked and heard nothing usable. The money may or may not have moved."""


@dataclass(frozen=True)
class Answer:
    status: str
    amount_paise: int


class Provider(Protocol):
    def pay(self, reference: str, amount_paise: int) -> Answer:
        """Send the money. The same reference must never be paid twice."""

    def look_up(self, reference: str) -> Answer | None:
        """What happened to this refund. None means the provider never saw it."""


class HttpProvider:
    def __init__(self, base_url: str, timeout: float = TIMEOUT_SECONDS) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout

    def pay(self, reference: str, amount_paise: int) -> Answer:
        answer = self._call(
            "POST", "/refunds", {"reference": reference, "amount_paise": amount_paise}
        )
        if answer is None:
            raise NoAnswer("the provider has no refunds address")
        return answer

    def look_up(self, reference: str) -> Answer | None:
        return self._call("GET", "/refunds/" + urllib.parse.quote(reference, safe=""))

    def _call(self, method: str, path: str, body: dict | None = None) -> Answer | None:
        headers = {"Content-Type": "application/json"}
        if body is not None:
            headers["Idempotency-Key"] = body["reference"]
        request = urllib.request.Request(
            self._base_url + path,
            data=json.dumps(body).encode("utf-8") if body is not None else None,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                payload = json.load(response)
            status, amount = payload["status"], payload["amount_paise"]
        except urllib.error.HTTPError as exc:
            # Only the provider's own "no such refund" counts as never seen. A plain
            # 404 could come from a wrong address or a proxy.
            if exc.code == 404 and method == "GET" and _says_unknown(exc):
                return None
            raise NoAnswer("the provider answered %d" % exc.code) from None
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise NoAnswer(type(exc).__name__) from None
        if (
            status not in ("pending", "succeeded", "failed")
            or type(amount) is not int
            or amount <= 0
        ):
            raise NoAnswer("the provider's answer made no sense")
        return Answer(status, amount)


def _says_unknown(error: urllib.error.HTTPError) -> bool:
    try:
        return json.load(error).get("error") == "unknown_refund"
    except (OSError, ValueError, AttributeError):
        return False
