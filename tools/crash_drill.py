#!/usr/bin/env python3
"""Kill the sender at every step, start it again, and count how often the customer was paid.

    python tools/crash_drill.py

Each case uses real processes. The fake provider runs in its own process, so it remembers
what it paid when the sender dies. The sender is killed with os._exit, which skips all
cleanup, the way a power cut would. Set DATABASE_URL to use PostgreSQL.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.domain.model import Payment, RefundIntent  # noqa: E402
from app.provider import HttpProvider  # noqa: E402
from app.sender import Sender  # noqa: E402
from app.sim.naive_sender import NaiveSender  # noqa: E402
from app.store import Store  # noqa: E402

AMOUNT = 100_000
KILLED = 9
HOLD_SECONDS = 0.2
OUR_STEPS = ("before the note", "after the note", "after paying", "after saving")
NAIVE_STEPS = ("before paying", "after paying", "after saving")


def child(args: argparse.Namespace) -> None:
    """One life of a sender. It dies at the given step, or works until nothing is due."""

    def checkpoint(step: str) -> None:
        if step == args.die_at:
            os._exit(KILLED)

    provider = HttpProvider(args.provider)
    if args.child == "naive":
        NaiveSender(Path(args.target), provider, checkpoint).send(args.refund, AMOUNT)
        return
    store = Store(args.target)
    sender = Sender(store, provider, hold_seconds=HOLD_SECONDS, checkpoint=checkpoint)
    deadline = time.time() + 10
    while store.send_states(args.workspace).get("R1") == "open" and time.time() < deadline:
        if sender.send_next() is None:
            time.sleep(0.05)
    store.close()


def life(*args: str) -> int:
    return subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), *args],
        cwd=ROOT, timeout=60, stdout=subprocess.DEVNULL,
    ).returncode


def get(url: str):
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.load(response)


def crash_ours(url: str, target: str, step: str) -> tuple[str, str, int, str]:
    workspace = "ws_" + uuid.uuid4().hex[:12]
    store = Store(target)
    store.initialize()
    store.create_workspace(workspace, "fake", Payment("pay", AMOUNT))
    store.admit(workspace, RefundIntent("R1", "pay", AMOUNT), send_at=time.time())
    store.close()
    common = ("--child", "ours", "--provider", url, "--target", target, "--workspace", workspace)
    first = life(*common, "--die-at", step)
    second = life(*common)
    if (first, second) != (KILLED, 0):
        raise RuntimeError("%s: exit codes were %s and %s" % (step, first, second))
    store = Store(target)
    status = store.result(workspace, "pay").row("R1").status
    store.close()
    times = sum(item["reference"].startswith(workspace) for item in get(url + "/payouts"))
    return "this app", step, times, status


def crash_naive(url: str, folder: str, step: str) -> tuple[str, str, int, str]:
    refund = "naive" + uuid.uuid4().hex[:12]
    common = ("--child", "naive", "--provider", url, "--refund", refund,
              "--target", str(Path(folder) / refund))
    first = life(*common, "--die-at", step)
    second = life(*common)
    if (first, second) != (KILLED, 0):
        raise RuntimeError("%s: exit codes were %s and %s" % (step, first, second))
    times = sum(item["reference"].startswith(refund) for item in get(url + "/payouts"))
    return "simple sender", step, times, "done"


def drill() -> list[tuple[str, str, int, str]]:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = "http://127.0.0.1:%d" % port
    provider = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.sim.fake_provider:app",
         "--port", str(port), "--log-level", "error"],
        cwd=ROOT,
    )
    try:
        for _ in range(100):
            try:
                get(url + "/payouts")
                break
            except OSError:
                time.sleep(0.2)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            postgres = os.environ.get("DATABASE_URL", "").strip()
            with ThreadPoolExecutor(4) as pool:
                jobs = [
                    pool.submit(
                        crash_ours, url, postgres or str(Path(folder) / ("%d.db" % number)), step
                    )
                    for number, step in enumerate(OUR_STEPS)
                ] + [pool.submit(crash_naive, url, folder, step) for step in NAIVE_STEPS]
                return [job.result() for job in jobs]
    finally:
        provider.kill()
        provider.wait()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for name in ("--child", "--provider", "--target", "--workspace", "--refund", "--die-at"):
        parser.add_argument(name, default="", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.child:
        child(args)
        return 0

    rows = drill()
    print("%-14s %-17s %-11s %s" % ("sender", "killed", "times paid", "refund ends as"))
    for sender, step, times, status in rows:
        print("%-14s %-17s %-11d %s" % (sender, step, times, status))
    ours = [times for sender, _, times, _ in rows if sender == "this app"]
    return 0 if all(times == 1 for times in ours) else 1


if __name__ == "__main__":
    sys.exit(main())
