from __future__ import annotations

import threading
import time

import pytest

from app import db
from app.config import Settings
from app.domain.model import Payment, RefundIntent
from app.integration import IntegrationService
from app.store import Store


def test_sqlite_uses_wal_and_checks_foreign_keys(tmp_path):
    with db.open_database(tmp_path / "nested" / "lab.db").write() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_probe_reports_a_writable_database(database):
    result = db.probe(database)

    assert result["writable"] is True
    assert result["error"] is None


def test_a_failed_write_leaves_nothing_behind(database):
    store = Store(database)
    store.initialize()

    with pytest.raises(RuntimeError):
        with store.db.write() as conn:
            conn.execute("INSERT INTO runs VALUES ('r', 'p', 't', 'demo')")
            raise RuntimeError("stop here")

    with pytest.raises(ValueError):
        store.run_info("r")


def test_database_url_wins_over_the_sqlite_path(monkeypatch):
    monkeypatch.setenv("LAB_DB_PATH", "var/test.db")
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@h/d")
    assert Settings.from_env().database == "postgresql://u:p@h/d"

    monkeypatch.setenv("DATABASE_URL", "")
    assert str(Settings.from_env().database).endswith("test.db")


def test_an_unreachable_postgres_never_leaks_its_password():
    result = db.probe("postgresql://user:hunter2@127.0.0.1:1/nope")

    assert result["writable"] is False
    assert "hunter2" not in repr(result)


# -- PostgreSQL only -----------------------------------------------------


@pytest.fixture()
def two_workspaces(database):
    store = Store(database)
    store.initialize()
    store.create_workspace("ws_a", "psp", Payment("pay", 100_000))
    store.create_workspace("ws_b", "psp", Payment("pay", 100_000))
    return store


@pytest.mark.postgres_only
def test_one_busy_payment_does_not_block_another(two_workspaces):
    store = two_workspaces
    done = {}

    def admit(workspace):
        store.admit(workspace, RefundIntent("R1", "pay", 1_000))
        done[workspace] = True

    with store.db.write("ws_a"):
        other = threading.Thread(target=admit, args=("ws_b",))
        same = threading.Thread(target=admit, args=("ws_a",))
        other.start()
        same.start()
        other.join(timeout=3)
        time.sleep(0.3)
        assert done == {"ws_b": True}

    same.join(timeout=5)
    assert done == {"ws_a": True, "ws_b": True}


@pytest.mark.postgres_only
def test_servers_starting_together_create_the_tables_once(database):
    errors = []

    def start():
        try:
            Store(database).initialize()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=start) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert errors == []


def test_forty_requests_at_once_never_pass_the_captured_amount(database):
    store = Store(database)
    store.initialize()
    service = IntegrationService(store)
    ids = [service.create_workspace("psp", "pay", 100_000).workspace_id for _ in range(4)]
    barrier = threading.Barrier(40)
    accepted = []

    def ask(index):
        barrier.wait(timeout=10)
        workspace = ids[index % 4]
        result = service.register_refund(workspace, "R%d" % index, 30_000)
        if result.accepted:
            accepted.append(workspace)

    threads = [threading.Thread(target=ask, args=(index,)) for index in range(40)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    # 1000 rupees captured and 300 each: exactly three fit in every payment.
    assert {workspace: accepted.count(workspace) for workspace in ids} == dict.fromkeys(ids, 3)


@pytest.mark.postgres_only
def test_a_server_that_starts_while_another_is_busy_waits_its_turn(database, monkeypatch):
    monkeypatch.setattr(db, "WAIT_SECONDS", 1)
    first, second = db.open_database(database), Store(database)
    with first.write() as conn:
        # Other test runs on this PostgreSQL may hold the same lock for a moment.
        conn.execute("SET LOCAL lock_timeout = '60s'")
        conn.execute("SELECT pg_advisory_xact_lock(4711)")
        start = threading.Thread(target=second.initialize)
        start.start()
        # Longer than any normal request would wait.
        time.sleep(2)
        assert start.is_alive()
    start.join(timeout=60)
    second.create_workspace("ws", "psp", Payment("pay", 1_000))
