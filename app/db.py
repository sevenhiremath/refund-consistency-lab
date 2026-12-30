"""The two databases the store can use.

Both offer the same four things: ``write``, ``read``, ``initialize`` and ``probe``.
SQL is written once, with ``?`` for values.

PostgreSQL runs the real service: a write locks one payment's workspace, so different
payments never wait for each other. SQLite runs the public demo, where one file and one
writer at a time are enough.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Sequence

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

# How long a caller waits for a lock or a connection before giving up.
WAIT_SECONDS = 5.0
START_SECONDS = 60
MAX_CONNECTIONS = 20

ERRORS = (sqlite3.Error, psycopg.Error)
# Waited too long, or the database went away.
BUSY_ERRORS = (sqlite3.OperationalError, psycopg.OperationalError)


def is_postgres(target: Path | str) -> bool:
    return str(target).startswith(("postgresql://", "postgres://"))


def open_database(target: Path | str) -> SqliteDatabase | PostgresDatabase:
    """A PostgreSQL URL opens PostgreSQL. Anything else is a SQLite file."""
    if is_postgres(target):
        return PostgresDatabase(str(target))
    return SqliteDatabase(Path(target))


class SqliteDatabase:
    def __init__(self, path: Path) -> None:
        self.path = path

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None: no transaction starts unless we ask for one.
        conn = sqlite3.connect(self.path, timeout=WAIT_SECONDS, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    @contextmanager
    def _transaction(self, begin: str) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute(begin)
            yield conn
            conn.execute("COMMIT")
        finally:
            # Closing without a COMMIT undoes everything.
            conn.close()

    def write(self, run_id: str | None = None):
        """One write transaction. The lock is taken before the first read."""
        return self._transaction("BEGIN IMMEDIATE")

    def read(self):
        """Several reads that all see the same moment."""
        return self._transaction("BEGIN")

    def initialize(self, schema: Sequence[str]) -> None:
        with self.write() as conn:
            for statement in schema:
                conn.execute(statement)
            self._upgrade(conn)

    def _upgrade(self, conn: sqlite3.Connection) -> None:
        """Bring a file made by an older version up to date. Only ever adds."""

        def columns(table: str) -> set[str]:
            return {row["name"] for row in conn.execute("PRAGMA table_info(%s)" % table)}

        if "kind" not in columns("runs"):
            conn.execute("ALTER TABLE runs ADD COLUMN kind TEXT NOT NULL DEFAULT 'demo'")
        if "retry_of" not in columns("refund_intents"):
            conn.execute("ALTER TABLE refund_intents ADD COLUMN retry_of TEXT")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version < 4 and columns("deliveries"):
            # Older files have deliveries but no evidence table yet. Copying every
            # claim is safe: extra evidence of the same kind changes nothing.
            conn.execute(
                """
                INSERT INTO evidence
                    (run_id, event_id, refund_id, status, amount_paise, currency)
                SELECT DISTINCT run_id, event_id, refund_id, status, amount_paise, currency
                FROM deliveries WHERE true
                ON CONFLICT DO NOTHING
                """
            )
        conn.execute("PRAGMA user_version = 4")

    def probe(self) -> dict[str, Any]:
        """Can this host really run the database? Some disks refuse WAL or writes."""
        result: dict[str, Any] = {
            "engine": "sqlite",
            "path": str(self.path),
            "journal_mode": None,
            "writable": False,
            "error": None,
        }
        try:
            with self.write() as conn:
                mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        except (sqlite3.Error, OSError) as exc:
            result["error"] = "%s: %s" % (type(exc).__name__, exc)
            return result
        result["journal_mode"] = str(mode).lower()
        result["writable"] = True
        return result

    def close(self) -> None:
        pass


class _PostgresConnection:
    """Lets the store write one kind of SQL. PostgreSQL wants %s where SQLite wants ?."""

    def __init__(self, raw: psycopg.Connection) -> None:
        self._raw = raw

    def execute(self, sql: str, params: Sequence[Any] = ()) -> psycopg.Cursor:
        return self._raw.execute(sql.replace("?", "%s"), params)


class PostgresDatabase:
    def __init__(self, url: str) -> None:
        self._url = url
        self._pool: ConnectionPool | None = None

    def _connections(self) -> ConnectionPool:
        if self._pool is None:
            self._pool = ConnectionPool(
                self._url,
                min_size=1,
                max_size=MAX_CONNECTIONS,
                timeout=WAIT_SECONDS,
                kwargs={"row_factory": dict_row},
                open=True,
            )
        return self._pool

    @contextmanager
    def write(self, run_id: str | None = None) -> Iterator[_PostgresConnection]:
        """One write transaction that holds the lock on one workspace.

        The lock comes before the first real read, so two requests for the same payment
        cannot both check the same old total. Other workspaces are not blocked.
        """
        with self._connections().connection() as raw:
            conn = _PostgresConnection(raw)
            conn.execute("SET LOCAL lock_timeout = '%ds'" % WAIT_SECONDS)
            if run_id is not None:
                conn.execute("SELECT 1 FROM runs WHERE run_id = ? FOR UPDATE", (run_id,))
            yield conn

    @contextmanager
    def read(self) -> Iterator[_PostgresConnection]:
        """Several reads that all see the same moment."""
        with self._connections().connection() as raw:
            raw.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            yield _PostgresConnection(raw)

    def initialize(self, schema: Sequence[str]) -> None:
        with self.write() as conn:
            # Two servers starting together must not create the same table at once. Waiting
            # a while is fine here. Giving up would leave a server without its database.
            conn.execute("SET LOCAL lock_timeout = '%ds'" % START_SECONDS)
            conn.execute("SELECT pg_advisory_xact_lock(4711)")
            for statement in schema:
                conn.execute(statement)

    def probe(self) -> dict[str, Any]:
        """Health for PostgreSQL. The URL is never shown, because it holds a password."""
        result: dict[str, Any] = {"engine": "postgresql", "writable": False, "error": None}
        try:
            with psycopg.connect(self._url, connect_timeout=3) as conn:
                row = conn.execute("SHOW transaction_read_only").fetchone()
                result["writable"] = row[0] == "off"
        except psycopg.Error as exc:
            result["error"] = type(exc).__name__
        return result

    def close(self) -> None:
        if self._pool is not None:
            self._pool.close()
            self._pool = None


def probe(target: Path | str) -> dict[str, Any]:
    return open_database(target).probe()
