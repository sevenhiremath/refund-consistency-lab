"""Sends refunds to the provider without ever paying one twice.

The order of the steps is the whole trick:

1. Save "we are about to ask" and commit it.
2. Ask the provider to pay.
3. Save the answer.

If the app dies between 1 and 3, the saved note tells the next run that the money may
already be gone. So the next run looks the refund up first, and pays only if the provider
has never seen it, using the same reference as before.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable

from app.provider import Answer, NoAnswer, Provider
from app.store import REAL, SendJob, Store

log = logging.getLogger(__name__)

# How long one run owns a refund. Longer than the provider timeout, so by the time
# anyone else picks it up, the first request has finished or failed.
HOLD_SECONDS = 30.0
MAX_TRIES = 8
IDLE_SECONDS = 0.5


def reference(run_id: str, refund_id: str) -> str:
    """Our name for a refund at the provider. Refund IDs repeat across workspaces."""
    return "%s:%s" % (run_id, refund_id)


@dataclass(frozen=True)
class Sent:
    refund_id: str
    # "saved", "no_answer", "waiting" or "stuck"
    outcome: str


class Sender:
    def __init__(
        self,
        store: Store,
        provider: Provider,
        *,
        clock: Callable[[], float] = time.time,
        hold_seconds: float = HOLD_SECONDS,
        max_tries: int = MAX_TRIES,
        kind: str = REAL,
        checkpoint: Callable[[str], None] = lambda step: None,
    ) -> None:
        self.store = store
        self.provider = provider
        self._clock = clock
        self._hold_seconds = hold_seconds
        self._max_tries = max_tries
        self._kind = kind
        # The crash tests use this to stop the program at an exact step.
        self._checkpoint = checkpoint

    def send_next(self) -> Sent | None:
        """Handle one refund that is due. None means there is nothing to do."""
        self._checkpoint("before the note")
        now = self._clock()
        job = self.store.claim_send(now, now + self._hold_seconds, self._kind)
        if job is None:
            return None
        self._checkpoint("after the note")

        try:
            answer = self._ask(job)
        except NoAnswer as exc:
            return self._try_later(job, str(exc))
        if answer is None:
            # The provider never saw it, and paying is no longer clearly right.
            self.store.postpone_send(job, self._clock() + self._hold_seconds)
            return Sent(job.refund_id, "waiting")

        self._checkpoint("after paying")
        self.store.save_answer(
            job.run_id,
            job.refund_id,
            "send:%s:%d" % (job.refund_id, job.tries),
            answer.status,
            answer.amount_paise,
            finish_send=True,
        )
        self._checkpoint("after saving")
        return Sent(job.refund_id, "saved")

    def _ask(self, job: SendJob) -> Answer | None:
        name = reference(job.run_id, job.refund_id)
        if job.tries > 1:
            seen = self.provider.look_up(name)
            if seen is not None:
                return seen
        if not job.may_pay:
            return None
        return self.provider.pay(name, job.amount_paise)

    def _try_later(self, job: SendJob, why: str) -> Sent:
        if job.tries >= self._max_tries:
            self.store.give_up_send(job, why)
            return Sent(job.refund_id, "stuck")
        # 2, 4, 8 ... seconds, at most five minutes.
        self.store.postpone_send(job, self._clock() + min(2.0**job.tries, 300.0))
        return Sent(job.refund_id, "no_answer")

    def run_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                worked = self.send_next()
            except Exception:  # noqa: BLE001
                # Nothing is lost: the note is saved, so the refund comes up again.
                log.exception("sending failed, will try again")
                worked = None
            if worked is None:
                stop.wait(IDLE_SECONDS)
