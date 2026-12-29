from __future__ import annotations

import pathlib
import sqlite3
import sys

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.domain.model import RefundIntent
from app.main import create_app
from app.store import Store

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "examples"))

import safe_retry  # noqa: E402
from integration_client import LabClient  # noqa: E402

KEY = "retry-test-key"


@pytest.fixture()
def http(tmp_path, monkeypatch):
    monkeypatch.setenv("INTEGRATION_API_KEY", KEY)
    app = create_app(Settings(db_path=tmp_path / "retries.db", git_sha="tests"))
    with TestClient(app) as client:
        client.headers["Authorization"] = "Bearer " + KEY
        yield client


@pytest.fixture()
def refunds_url(http):
    body = {"provider": "psp_x", "payment_id": "pay_1", "captured_paise": 100_000}
    workspace_id = http.post("/v1/workspaces", json=body).json()["workspace_id"]
    url = "/v1/workspaces/%s/refunds" % workspace_id
    http.post(url, json={"refund_id": "R1", "amount_paise": 100_000})
    return url


def failed(lookup_id):
    return {"lookup_id": lookup_id, "status": "failed", "amount_paise": 100_000}


def test_retry_is_409_until_a_lookup_confirms_the_failure(http, refunds_url):
    retry = {"refund_id": "R2", "amount_paise": 100_000, "retry_of": "R1"}

    early = http.post(refunds_url, json=retry)
    assert (early.status_code, early.json()["reason"]) == (409, "original_not_failed")

    assert http.post(refunds_url + "/R1/lookups", json=failed("L1")).status_code == 200

    first = http.post(refunds_url, json=retry)
    again = http.post(refunds_url, json=retry)
    assert (first.status_code, first.json()["reason"]) == (201, "accepted")
    assert (again.status_code, again.json()["reason"]) == (200, "already_admitted")


def test_repeating_a_lookup_id_records_nothing_new(http, refunds_url):
    first = http.post(refunds_url + "/R1/lookups", json=failed("L1")).json()
    again = http.post(refunds_url + "/R1/lookups", json=failed("L1")).json()

    assert (first["recorded"], again["recorded"]) == (True, False)


def test_a_lookup_for_an_unknown_refund_is_404(http, refunds_url):
    assert http.post(refunds_url + "/R9/lookups", json=failed("L1")).status_code == 404


def test_a_webhook_cannot_pass_itself_off_as_a_lookup(http, refunds_url):
    deliveries = refunds_url.replace("/refunds", "/deliveries")
    fake = {
        "attempt_id": "lookup:L1",
        "event_id": "lookup:L1",
        "refund_id": "R1",
        "status": "failed",
        "amount_paise": 100_000,
    }
    assert http.post(deliveries, json=fake).status_code == 200

    retry = {"refund_id": "R2", "amount_paise": 100_000, "retry_of": "R1"}
    refused = http.post(refunds_url, json=retry)

    assert (refused.status_code, refused.json()["reason"]) == (
        409,
        "failure_not_confirmed",
    )


def test_lookups_need_the_key(http, refunds_url):
    del http.headers["Authorization"]
    assert http.post(refunds_url + "/R1/lookups", json=failed("L1")).status_code == 401


def test_the_demo_runs_against_the_real_api(http, capsys):
    safe_retry.run(LabClient("http://testserver", KEY, http=http))

    out = capsys.readouterr().out
    assert "Retry too early: failure_not_confirmed" in out
    assert "R1 review, R2 review" in out


def test_an_older_database_keeps_its_refunds_and_gains_retries(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE runs (run_id TEXT PRIMARY KEY, provider TEXT NOT NULL,
            created_at TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'demo');
        CREATE TABLE payments (run_id TEXT, payment_id TEXT, captured_paise INTEGER,
            currency TEXT, PRIMARY KEY (run_id, payment_id));
        CREATE TABLE refund_intents (run_id TEXT, refund_id TEXT, payment_id TEXT,
            amount_paise INTEGER, currency TEXT, PRIMARY KEY (run_id, refund_id));
        INSERT INTO runs VALUES ('ws', 'psp_x', '2026-01-01', 'integration');
        INSERT INTO payments VALUES ('ws', 'pay_1', 100000, 'INR');
        INSERT INTO refund_intents VALUES ('ws', 'R1', 'pay_1', 100000, 'INR');
        """
    )
    conn.close()

    store = Store(path)
    store.initialize()
    store.initialize()

    assert store.report("ws", "pay_1").admitted_paise == 100_000
    retry = RefundIntent("R2", "pay_1", 100_000, retry_of="R1")
    assert store.admit("ws", retry).reason == "original_not_failed"
