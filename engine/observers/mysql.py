"""MySQL observer: snapshots selected tables from a live MySQL database.

The MySQL half of the datastore seam: connect, discover each table's primary
key from information_schema (scoped to the connected database), and read
every row. Tables are the seam's datasets, rows its records, and primary key
columns its key fields. Diffing is shared with every other datastore and lives in
engine.observers.datastore.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import unquote, urlsplit

import pymysql
import pymysql.cursors
import structlog

from engine.observers.datastore import (
    DatastoreObserver,
    DatastoreObserverError,
    Snapshot,
    UnobservableDatasetError,
    unobservable_table,
)

log = structlog.get_logger(__name__)

_DEFAULT_PORT = 3306


class MySQLObserverError(DatastoreObserverError):
    """Raised when a MySQL table can't be snapshotted."""


def quote_identifier(name: str) -> str:
    """Quote a MySQL identifier with backticks, doubling any embedded backtick.

    PyMySQL only escapes values, never identifiers, so table names are quoted
    here the way MySQL itself defines it rather than spliced in raw.
    """
    if not name or "\x00" in name:
        raise MySQLObserverError(f"invalid MySQL identifier: {name!r}")
    return "`" + name.replace("`", "``") + "`"


def parse_dsn(dsn: str) -> dict[str, Any]:
    """Turn ``mysql://user:password@host:port/database`` into PyMySQL connect kwargs."""
    parts = urlsplit(dsn)
    if parts.scheme not in ("mysql", "mysql+pymysql"):
        raise MySQLObserverError(f"expected a mysql:// dsn, got scheme {parts.scheme!r}")
    database = parts.path.lstrip("/")
    if not parts.hostname or not database:
        raise MySQLObserverError("mysql dsn must name a host and a database: mysql://user:pass@host:port/db")
    return {
        "host": parts.hostname,
        "port": parts.port or _DEFAULT_PORT,
        "user": unquote(parts.username or ""),
        "password": unquote(parts.password or ""),
        "database": unquote(database),
    }


class MySQLObserver(DatastoreObserver):
    """Snapshots selected MySQL tables for a comparison run."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    def snapshot(self, datasets: list[str]) -> Snapshot:
        """Read every row of the given tables (the observed datasets), keyed by table name.

        Raises MySQLObserverError if a table can't be read or has no primary
        key, since row-by-row diffing depends on one.
        """
        records: dict[str, list[dict[str, Any]]] = {}
        key_fields: dict[str, list[str]] = {}
        try:
            conn = pymysql.connect(**parse_dsn(self.dsn), cursorclass=pymysql.cursors.DictCursor)
            with conn:
                for table in datasets:
                    fields = self._key_fields(conn, table)
                    if not fields:
                        raise self._unobservable(conn, table)
                    key_fields[table] = fields
                    records[table] = self._fetch_records(conn, table)
        except pymysql.MySQLError as exc:
            raise MySQLObserverError(f"failed to snapshot tables {datasets}: {exc}") from exc

        log.info("snapshot taken", datasets=datasets, record_counts={d: len(r) for d, r in records.items()})
        return Snapshot(datasets=records, key_fields=key_fields)

    def list_datasets(self) -> list[str]:
        """Base tables in DATABASE(), the database the dsn connects to.

        information_schema spans the whole server; scoping to DATABASE() leaves
        out mysql, sys, performance_schema and every other database.
        """
        query = """
            SELECT TABLE_NAME
            FROM information_schema.TABLES
            WHERE TABLE_SCHEMA = DATABASE()
              AND TABLE_TYPE = 'BASE TABLE'
            ORDER BY TABLE_NAME
        """
        try:
            conn = pymysql.connect(**parse_dsn(self.dsn), cursorclass=pymysql.cursors.DictCursor)
            with conn, conn.cursor() as cur:
                cur.execute(query)
                return [row["TABLE_NAME"] for row in cur.fetchall()]
        except pymysql.MySQLError as exc:
            raise MySQLObserverError(f"failed to list tables: {exc}") from exc

    def key_fields(self, datasets: list[str]) -> dict[str, list[str]]:
        try:
            conn = pymysql.connect(**parse_dsn(self.dsn), cursorclass=pymysql.cursors.DictCursor)
            with conn:
                return {table: self._key_fields(conn, table) for table in datasets}
        except pymysql.MySQLError as exc:
            raise MySQLObserverError(f"failed to read primary keys for {datasets}: {exc}") from exc

    def _key_fields(self, conn: pymysql.connections.Connection, table: str) -> list[str]:
        # Scoped to DATABASE(): information_schema spans every database on the
        # server, and a same-named table elsewhere must not lend its key.
        query = """
            SELECT COLUMN_NAME
            FROM information_schema.KEY_COLUMN_USAGE
            WHERE TABLE_SCHEMA = DATABASE()
              AND TABLE_NAME = %s
              AND CONSTRAINT_NAME = 'PRIMARY'
            ORDER BY ORDINAL_POSITION
        """
        with conn.cursor() as cur:
            cur.execute(query, (table,))
            return [row["COLUMN_NAME"] for row in cur.fetchall()]

    def _unobservable(self, conn: pymysql.connections.Connection, table: str) -> UnobservableDatasetError:
        """Why a named table without a primary key can't be observed: it is missing, a view, or unkeyed."""
        query = """
            SELECT TABLE_TYPE
            FROM information_schema.TABLES
            WHERE TABLE_SCHEMA = DATABASE()
              AND TABLE_NAME = %s
        """
        with conn.cursor() as cur:
            cur.execute(query, (table,))
            row = cur.fetchone()
        return unobservable_table(table, None if row is None else row["TABLE_TYPE"])

    def _fetch_records(self, conn: pymysql.connections.Connection, table: str) -> list[dict[str, Any]]:
        with conn.cursor() as cur:
            cur.execute(f"SELECT * FROM {quote_identifier(table)}")
            return list(cur.fetchall())
