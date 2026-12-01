"""Postgres observer: snapshots selected tables from a live Postgres database.

A snapshot is a raw ``SELECT *`` of each observed table, plus the primary
key columns discovered from information_schema. Diffing is shared with every
other datastore and lives in engine.observers.datastore — it is a pure
function over two snapshots and never touches the database.
"""

from __future__ import annotations

from typing import Any

import psycopg
import structlog
from psycopg import sql
from psycopg.rows import dict_row

from engine.observers.datastore import (
    DatastoreObserver,
    DatastoreObserverError,
    DBDiff,
    RowChange,
    Snapshot,
    TableDiff,
)

log = structlog.get_logger(__name__)

# Postgres-named aliases kept for existing importers. The shared diff logic
# raises DatastoreObserverError, so the Postgres error must be the same class
# for `except PostgresObserverError` to keep catching diff failures.
PostgresObserverError = DatastoreObserverError
PostgresSnapshot = Snapshot
PostgresDiff = DBDiff

__all__ = [
    "PostgresDiff",
    "PostgresObserver",
    "PostgresObserverError",
    "PostgresSnapshot",
    "RowChange",
    "TableDiff",
]


class PostgresObserver(DatastoreObserver):
    """Snapshots selected Postgres tables for a comparison run."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    def snapshot(self, tables: list[str]) -> Snapshot:
        """Read all rows from the given tables, keyed by table name.

        Raises PostgresObserverError if a table can't be read or has no
        primary key, since row-by-row diffing depends on one.
        """
        table_rows: dict[str, list[dict[str, Any]]] = {}
        primary_keys: dict[str, list[str]] = {}
        try:
            with psycopg.connect(self.dsn) as conn:
                for table in tables:
                    pk_columns = self._primary_key_columns(conn, table)
                    if not pk_columns:
                        raise PostgresObserverError(
                            f"table {table!r} has no primary key; row-by-row diffing requires one"
                        )
                    primary_keys[table] = pk_columns
                    table_rows[table] = self._fetch_rows(conn, table)
        except psycopg.Error as exc:
            raise PostgresObserverError(f"failed to snapshot tables {tables}: {exc}") from exc

        log.info("snapshot taken", tables=tables, row_counts={t: len(r) for t, r in table_rows.items()})
        return Snapshot(tables=table_rows, primary_keys=primary_keys)

    def list_tables(self) -> list[str]:
        """Base tables in current_schema() — the schema snapshot() reads unqualified names from.

        pg_catalog and information_schema are never the current schema of an
        app connection, so the system catalogs are excluded by the scope.
        """
        query = """
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema = current_schema()
              AND table_type = 'BASE TABLE'
            ORDER BY table_name
        """
        try:
            with psycopg.connect(self.dsn) as conn, conn.cursor() as cur:
                cur.execute(query)
                return [row[0] for row in cur.fetchall()]
        except psycopg.Error as exc:
            raise PostgresObserverError(f"failed to list tables: {exc}") from exc

    def primary_keys(self, tables: list[str]) -> dict[str, list[str]]:
        try:
            with psycopg.connect(self.dsn) as conn:
                return {table: self._primary_key_columns(conn, table) for table in tables}
        except psycopg.Error as exc:
            raise PostgresObserverError(f"failed to read primary keys for {tables}: {exc}") from exc

    def _primary_key_columns(self, conn: psycopg.Connection, table: str) -> list[str]:
        # Scoped to current_schema(), the schema an unqualified `SELECT * FROM
        # table` resolves against first: a same-named table in another schema
        # must not lend its key to the one whose rows are fetched.
        query = """
            SELECT kcu.column_name
            FROM information_schema.table_constraints tc
            JOIN information_schema.key_column_usage kcu
              ON tc.constraint_name = kcu.constraint_name
             AND tc.table_schema = kcu.table_schema
             AND tc.table_name = kcu.table_name
            WHERE tc.constraint_type = 'PRIMARY KEY'
              AND tc.table_schema = current_schema()
              AND tc.table_name = %s
            ORDER BY kcu.ordinal_position
        """
        with conn.cursor() as cur:
            cur.execute(query, (table,))
            return [row[0] for row in cur.fetchall()]

    def _fetch_rows(self, conn: psycopg.Connection, table: str) -> list[dict[str, Any]]:
        query = sql.SQL("SELECT * FROM {}").format(sql.Identifier(table))
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(query)
            return cur.fetchall()
