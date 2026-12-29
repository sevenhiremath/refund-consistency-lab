"""The sender most people write first. Kept to show what goes wrong.

It pays and then marks the refund as done. If it dies in between, nothing says the money
is already gone, so the next run pays again.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Callable

from app.provider import Provider


class NaiveSender:
    def __init__(
        self,
        done_file: Path,
        provider: Provider,
        checkpoint: Callable[[str], None] = lambda step: None,
    ) -> None:
        self._done_file = done_file
        self._provider = provider
        self._checkpoint = checkpoint

    def send(self, refund_id: str, amount_paise: int) -> None:
        done = self._done_file.read_text().split() if self._done_file.exists() else []
        if refund_id in done:
            return
        self._checkpoint("before paying")
        # A new request name every time, so the provider cannot spot the repeat.
        self._provider.pay("%s-%s" % (refund_id, uuid.uuid4().hex[:8]), amount_paise)
        self._checkpoint("after paying")
        self._done_file.write_text(" ".join([*done, refund_id]))
        self._checkpoint("after saving")
