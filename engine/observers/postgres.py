"""Postgres observer: snapshots selected tables from a live Postgres database.

A snapshot is a raw ``SELECT *`` of each observed table (the datastore seam's
*dataset*), plus its primary key columns (the seam's *key fields*) discovered
from information_schema. Diffing is shared with every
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
    DatasetDiff,
    RecordChange,
    Snapshot,
    UnobservableDatasetError,
    unobservable_table,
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
    "RecordChange",
    "DatasetDiff",
]


class PostgresObserver(DatastoreObserver):
    """Snapshots selected Postgres tables for a comparison run."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    def snapshot(self, datasets: list[str]) -> Snapshot:
        """Read every row of the given tables (the observed datasets), keyed by table name.

        Raises PostgresObserverError if a table can't be read or has no
        primary key, since row-by-row diffing depends on one.
        """
        records: dict[str, list[dict[str, Any]]] = {}
        key_fields: dict[str, list[str]] = {}
        try:
            with psycopg.connect(self.dsn) as conn:
                for table in datasets:
                    fields = self._key_fields(conn, table)
                    if not fields:
                        raise self._unobservable(conn, table)
                    key_fields[table] = fields
                    records[table] = self._fetch_records(conn, table)
        except psycopg.Error as exc:
            raise PostgresObserverError(f"failed to snapshot tables {datasets}: {exc}") from exc

        log.info("snapshot taken", datasets=datasets, record_counts={d: len(r) for d, r in records.items()})
        return Snapshot(datasets=records, key_fields=key_fields)

    def list_datasets(self) -> list[str]:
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

    def key_fields(self, datasets: list[str]) -> dict[str, list[str]]:
        try:
            with psycopg.connect(self.dsn) as conn:
                return {table: self._key_fields(conn, table) for table in datasets}
        except psycopg.Error as exc:
            raise PostgresObserverError(f"failed to read primary keys for {datasets}: {exc}") from exc

    def _key_fields(self, conn: psycopg.Connection, table: str) -> list[str]:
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

    def _unobservable(self, conn: psycopg.Connection, table: str) -> UnobservableDatasetError:
        """Why a named table without a primary key can't be observed: it is missing, a view, or unkeyed."""
        query = """
            SELECT table_type
            FROM information_schema.tables
            WHERE table_schema = current_schema()
              AND table_name = %s
        """
        with conn.cursor() as cur:
            cur.execute(query, (table,))
            row = cur.fetchone()
        return unobservable_table(table, None if row is None else row[0])

    def _fetch_records(self, conn: psycopg.Connection, table: str) -> list[dict[str, Any]]:
        query = sql.SQL("SELECT * FROM {}").format(sql.Identifier(table))
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(query)
            return cur.fetchall()
