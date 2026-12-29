#!/usr/bin/env python3
"""Measure the service on this machine.

    python tools/bench.py                      SQLite, in a temporary file
    python tools/bench.py postgresql://...     PostgreSQL (adds rows, so use a spare database)

It calls the service directly, without HTTP. Results depend on the machine, so compare runs
from the same machine only.
"""

from __future__ import annotations

import statistics
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.integration import IntegrationService  # noqa: E402
from app.store import Store  # noqa: E402

HISTORY = 2_000
WINDOW = 250
PAYMENTS = 200
REFUNDS_EACH = 3
THREADS = 16
ROUNDS = 3


def history(service: IntegrationService) -> None:
    """Does one more delivery cost more when there are already many?"""
    ws = service.create_workspace("psp", "pay", 100_000).workspace_id
    service.register_refund(ws, "R1", 30_000)
    times = []
    for number in range(HISTORY):
        started = time.perf_counter()
        service.submit_delivery(
            ws, "a%d" % number, "e%d" % number, "R1", "succeeded", 30_000
        )
        times.append((time.perf_counter() - started) * 1000)
    first, last = times[:WINDOW], times[-WINDOW:]
    print("one delivery, first %d:            %.1f ms (median)" % (WINDOW, statistics.median(first)))
    print("one delivery, after %d others:   %.1f ms (median)" % (HISTORY - WINDOW, statistics.median(last)))


def busy(service: IntegrationService) -> None:
    """Many payments at once, each asked for one refund more than it can cover."""
    rates, wrong = [], 0
    for _ in range(ROUNDS):
        with ThreadPoolExecutor(THREADS) as pool:
            ids = [
                item.workspace_id
                for item in pool.map(
                    lambda _: service.create_workspace("psp", "pay", 100_000), range(PAYMENTS)
                )
            ]
            # 400 rupees each on 1000 captured: two fit, the third must be refused.
            jobs = [(ws, "R%d" % n) for n in range(REFUNDS_EACH) for ws in ids]
            started = time.perf_counter()
            results = list(
                pool.map(lambda job: service.register_refund(job[0], job[1], 40_000), jobs)
            )
            rates.append(len(jobs) / (time.perf_counter() - started))
        accepted = sum(result.accepted for result in results)
        wrong += abs(accepted - 2 * PAYMENTS)
    print("refund requests per second, %d threads on %d payments: %.0f (median of %d rounds)"
          % (THREADS, PAYMENTS, statistics.median(rates), ROUNDS))
    print("refunds wrongly accepted or refused: %d of %d"
          % (wrong, ROUNDS * PAYMENTS * REFUNDS_EACH))


def main() -> int:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        target = sys.argv[1] if len(sys.argv) > 1 else str(Path(folder) / "bench.db")
        store = Store(target)
        store.initialize()
        service = IntegrationService(store)
        print("database: %s" % ("PostgreSQL" if len(sys.argv) > 1 else "SQLite"))
        history(service)
        busy(service)
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
