"""MySQL observer: snapshots selected tables from a live MySQL database.

The MySQL half of the datastore seam: connect, discover each table's primary
key from information_schema (scoped to the connected database), and read
every row. Diffing is shared with every other datastore and lives in
engine.observers.datastore.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import unquote, urlsplit

import pymysql
import pymysql.cursors
import structlog

from engine.observers.datastore import DatastoreObserver, DatastoreObserverError, Snapshot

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

    def snapshot(self, tables: list[str]) -> Snapshot:
        """Read all rows from the given tables, keyed by table name.

        Raises MySQLObserverError if a table can't be read or has no primary
        key, since row-by-row diffing depends on one.
        """
        table_rows: dict[str, list[dict[str, Any]]] = {}
        primary_keys: dict[str, list[str]] = {}
        try:
            conn = pymysql.connect(**parse_dsn(self.dsn), cursorclass=pymysql.cursors.DictCursor)
            with conn:
                for table in tables:
                    pk_columns = self._primary_key_columns(conn, table)
                    if not pk_columns:
                        raise MySQLObserverError(
                            f"table {table!r} has no primary key; row-by-row diffing requires one"
                        )
                    primary_keys[table] = pk_columns
                    table_rows[table] = self._fetch_rows(conn, table)
        except pymysql.MySQLError as exc:
            raise MySQLObserverError(f"failed to snapshot tables {tables}: {exc}") from exc

        log.info("snapshot taken", tables=tables, row_counts={t: len(r) for t, r in table_rows.items()})
        return Snapshot(tables=table_rows, primary_keys=primary_keys)

    def list_tables(self) -> list[str]:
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

    def primary_keys(self, tables: list[str]) -> dict[str, list[str]]:
        try:
            conn = pymysql.connect(**parse_dsn(self.dsn), cursorclass=pymysql.cursors.DictCursor)
            with conn:
                return {table: self._primary_key_columns(conn, table) for table in tables}
        except pymysql.MySQLError as exc:
            raise MySQLObserverError(f"failed to read primary keys for {tables}: {exc}") from exc

    def _primary_key_columns(self, conn: pymysql.connections.Connection, table: str) -> list[str]:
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

    def _fetch_rows(self, conn: pymysql.connections.Connection, table: str) -> list[dict[str, Any]]:
        with conn.cursor() as cur:
            cur.execute(f"SELECT * FROM {quote_identifier(table)}")
            return list(cur.fetchall())
