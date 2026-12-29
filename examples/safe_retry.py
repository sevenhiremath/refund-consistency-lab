#!/usr/bin/env python3
"""Watch a failed refund get retried safely, then see a late success get caught.

Every notification is made up, but it goes through the real /v1 API. Set LAB_BASE_URL
and INTEGRATION_API_KEY as described in integration_client.py, then run:

    python examples/safe_retry.py
"""

from __future__ import annotations

import os
import sys

from integration_client import (
    API_KEY_ENV,
    BASE_URL_ENV,
    ClientError,
    LabClient,
    check,
)

AMOUNT = 100_000


def show(client: LabClient, workspace_id: str, happened: str) -> dict:
    state = client.status(workspace_id)
    refunds = ", ".join(
        "%s %s" % (refund["refund_id"], refund["status"]) for refund in state["refunds"]
    )
    print("%-48s %-28s refunded Rs %d" % (
        happened, refunds, state["totals"]["confirmed_paise"] // 100,
    ))
    return state


def refused(client: LabClient, workspace_id: str, refund_id: str, **retry) -> str:
    try:
        client.register_refund(workspace_id, refund_id, AMOUNT, **retry)
    except ClientError as exc:
        return str(exc).rsplit(": ", 1)[-1]
    raise AssertionError("%s should have been refused" % refund_id)


def run(client: LabClient) -> None:
    ws = client.create_workspace("psp_example", "pay_retry_1", AMOUNT)["workspace_id"]

    client.register_refund(ws, "R1", AMOUNT)
    show(client, ws, "Refund R1 is requested")

    client.submit_delivery(ws, "a1", "E1", "R1", "failed", AMOUNT)
    show(client, ws, "Provider says R1 failed")

    reason = refused(client, ws, "R2", retry_of="R1")
    check(reason == "failure_not_confirmed", "unexpected reason %s" % reason)
    show(client, ws, "Retry too early: %s" % reason)

    client.submit_lookup(ws, "L1", "R1", "failed", AMOUNT)
    client.register_refund(ws, "R2", AMOUNT, retry_of="R1")
    show(client, ws, "We ask, it did fail, so retry as R2")

    reason = refused(client, ws, "R3", retry_of="R1")
    check(reason == "already_retried", "unexpected reason %s" % reason)
    show(client, ws, "Someone clicks retry again: %s" % reason)

    client.submit_delivery(ws, "a2", "E2", "R2", "succeeded", AMOUNT)
    state = show(client, ws, "R2 succeeds")
    check(state["totals"]["confirmed_paise"] == AMOUNT, "R2 was not counted once")

    client.submit_delivery(ws, "a3", "E3", "R1", "succeeded", AMOUNT)
    state = show(client, ws, "Late news: R1 worked after all")
    check(
        [refund["status"] for refund in state["refunds"]] == ["review", "review"],
        "a possible double refund was not sent to review",
    )
    print("Both refunds now wait for a person, because the customer may have been paid twice.")


def main() -> int:
    base_url = os.environ.get(BASE_URL_ENV, "").strip()
    api_key = os.environ.get(API_KEY_ENV, "").strip()
    if not base_url or not api_key:
        print("set %s and %s first" % (BASE_URL_ENV, API_KEY_ENV), file=sys.stderr)
        return 2
    client = LabClient(base_url, api_key)
    try:
        run(client)
    except (ClientError, AssertionError) as exc:
        print("FAILED: %s" % exc, file=sys.stderr)
        return 1
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
