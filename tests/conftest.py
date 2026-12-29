"""Shared test setup.

The tests use SQLite by default. Set TEST_DATABASE_URL to a PostgreSQL server and the same
tests run there, each in its own empty schema.
"""

from __future__ import annotations

import os
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient

from app import db
from app.config import Settings
from app.main import create_app

POSTGRES_URL = os.environ.get("TEST_DATABASE_URL", "").strip()


def pytest_configure(config):
    config.addinivalue_line("markers", "sqlite_only: about SQLite files")
    config.addinivalue_line("markers", "postgres_only: needs TEST_DATABASE_URL")


def pytest_collection_modifyitems(items):
    for item in items:
        if POSTGRES_URL and "sqlite_only" in item.keywords:
            item.add_marker(pytest.mark.skip(reason="about SQLite files"))
        if not POSTGRES_URL and "postgres_only" in item.keywords:
            item.add_marker(pytest.mark.skip(reason="set TEST_DATABASE_URL to run"))


@pytest.fixture()
def database(tmp_path, monkeypatch):
    """Where this test keeps its data: a new SQLite file or a new PostgreSQL schema."""
    if not POSTGRES_URL:
        yield tmp_path / "lab.db"
        return

    opened = []
    real_init = db.PostgresDatabase.__init__

    def remember(self, url):
        real_init(self, url)
        opened.append(self)

    monkeypatch.setattr(db.PostgresDatabase, "__init__", remember)
    schema = "test_" + uuid.uuid4().hex[:12]
    with psycopg.connect(POSTGRES_URL, autocommit=True) as admin:
        admin.execute("CREATE SCHEMA " + schema)
        try:
            joiner = "&" if "?" in POSTGRES_URL else "?"
            yield POSTGRES_URL + joiner + "options=-csearch_path%3D" + schema
        finally:
            for item in opened:
                item.close()
            admin.execute("DROP SCHEMA %s CASCADE" % schema)


@pytest.fixture()
def client(database):
    app = create_app(Settings(database=database, git_sha="tests-sha"))
    with TestClient(app) as test_client:
        yield test_client
