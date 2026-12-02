"""Datastore observer seam: the DB-agnostic half of observing a database.

Observing a datastore splits into two halves:

  - Reading live state, which is datastore-specific: connecting, discovering
    each table's primary key, and fetching its rows. Each datastore observer
    (PostgresObserver, MySQLObserver) implements this as
    ``snapshot(tables) -> Snapshot``.
  - Diffing that state, which is not. ``diff`` and ``compare_deltas`` are pure
    functions over already-captured snapshots: they never touch a database, so
    before/after snapshots can be compared without holding a connection open,
    and the diff logic can be tested without a live database.

Everything in this module is the second half, shared by every datastore.

Adding another SQL datastore takes a DatabaseType value (engine/manifest.py),
a DatastoreObserver subclass here in engine/observers/, and a dispatch entry in
the pipeline and the orchestrator — never a change to this module. The steps
are in CONTRIBUTING.md under "Adding a new SQL datastore".
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from typing import Any

import structlog
from pydantic import BaseModel, Field

from engine.manifest import NormalizeConfig
from engine.normalizer import Normalizer

log = structlog.get_logger(__name__)


def _pk_sort_key(pk: tuple[Any, ...]) -> tuple[str, ...]:
    return tuple(str(part) for part in pk)


class DatastoreObserverError(Exception):
    """Raised when a table can't be snapshotted or diffed."""


class Snapshot(BaseModel):
    """Row state of observed tables, plus the primary key columns used to match rows across snapshots."""

    tables: dict[str, list[dict[str, Any]]]
    primary_keys: dict[str, list[str]]


class RowChange(BaseModel):
    """A single row whose values differ between two snapshots, keyed by primary key."""

    primary_key: dict[str, Any]
    before: dict[str, Any]
    after: dict[str, Any]


class TableDiff(BaseModel):
    """What changed in one table between two snapshots."""

    inserted: list[dict[str, Any]] = Field(default_factory=list)
    deleted: list[dict[str, Any]] = Field(default_factory=list)
    modified: list[RowChange] = Field(default_factory=list)


class DBDiff(BaseModel):
    """What changed across all observed tables between two snapshots."""

    tables: dict[str, TableDiff]
    primary_keys: dict[str, list[str]] = Field(default_factory=dict)


class DatastoreObserver(ABC):
    """Reads the row state of selected tables from one live datastore.

    Implementations own everything datastore-specific — connecting, primary
    key discovery, row fetching, identifier quoting — and hand back a
    ``Snapshot``. Diffing is shared: ``diff`` and ``compare_deltas`` are
    exposed here as static methods over snapshots, identical for every
    datastore.
    """

    @abstractmethod
    def snapshot(self, tables: list[str]) -> Snapshot:
        """Read all rows from the given tables, keyed by table name.

        Must raise DatastoreObserverError (or a subclass) if a table can't be
        read or has no primary key, since row-by-row diffing depends on one.
        """

    @abstractmethod
    def list_tables(self) -> list[str]:
        """Every user table in the connected database/schema, sorted by name.

        Base tables only — no views, and nothing from the engine's system
        catalogs. Scoped the same way snapshot() resolves an unqualified table
        name, so every name returned can be snapshotted as given.
        """

    @abstractmethod
    def primary_keys(self, tables: list[str]) -> dict[str, list[str]]:
        """Each table's primary key columns, in key order; [] for a table without one."""

    def discover_tables(self) -> list[str]:
        """The tables to observe when the manifest names none: every keyed user table.

        A discovered table with no primary key can't be diffed row by row. The
        user never asked for it, so it is skipped with a warning rather than
        failing the run — unlike a table the manifest names, which snapshot()
        still refuses.
        """
        tables = self.list_tables()
        keys = self.primary_keys(tables)
        keyless = [table for table in tables if not keys.get(table)]
        if keyless:
            log.warning(
                "skipping discovered tables without a primary key; name a key or list tables explicitly",
                tables=keyless,
            )
        observed = [table for table in tables if keys.get(table)]
        log.info("discovered tables to observe", tables=observed)
        return observed

    def settled_snapshot(self, tables: list[str], *, timeout_s: float, interval_s: float) -> Snapshot:
        """Snapshot the tables once they stop changing.

        An app can answer a request before it has finished writing: a
        background task, an async job, a queue consumer may land its rows a
        moment later. Reads repeat, interval_s apart, until two consecutive
        reads hold the same rows, and the last one is returned. If timeout_s
        passes first, the latest read is returned and the cap is logged — the
        tables never went quiet, so the snapshot may be mid-write.

        A timeout_s of 0 is a single read, the same as snapshot().
        """
        previous = self.snapshot(tables)
        if timeout_s <= 0:
            return previous

        deadline = time.monotonic() + timeout_s
        reads = 1
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                log.warning(
                    "database did not settle before the cap; using the latest read",
                    tables=tables,
                    timeout_s=timeout_s,
                    reads=reads,
                )
                return previous
            time.sleep(min(interval_s, remaining))
            current = self.snapshot(tables)
            reads += 1
            if _same_state(previous, current):
                log.debug("database settled", tables=tables, reads=reads)
                return current
            previous = current

    @staticmethod
    def diff(before: Snapshot, after: Snapshot) -> DBDiff:
        return diff(before, after)

    @staticmethod
    def compare_deltas(
        base_delta: DBDiff, target_delta: DBDiff, config: NormalizeConfig | None = None
    ) -> DBDiff:
        return compare_deltas(base_delta, target_delta, config)


def _same_state(first: Snapshot, second: Snapshot) -> bool:
    """True when two snapshots hold the same rows, whatever order the database returned them in."""
    if first.primary_keys != second.primary_keys or first.tables.keys() != second.tables.keys():
        return False
    return all(
        sorted(map(_row_key, first.tables[table])) == sorted(map(_row_key, second.tables[table]))
        for table in first.tables
    )


def _row_key(row: dict[str, Any]) -> str:
    return repr(sorted((column, repr(value)) for column, value in row.items()))


def diff(before: Snapshot, after: Snapshot) -> DBDiff:
    """Compare two snapshots and return inserted, deleted, and modified rows per table.

    Pure function over already-captured snapshot data — never touches
    the database.
    """
    before_tables = set(before.tables)
    after_tables = set(after.tables)
    if before_tables != after_tables:
        raise DatastoreObserverError(
            f"snapshots observe different tables: before={sorted(before_tables)} "
            f"after={sorted(after_tables)}"
        )

    tables: dict[str, TableDiff] = {}
    primary_keys: dict[str, list[str]] = {}
    for table in sorted(before_tables):
        pk_columns = before.primary_keys.get(table)
        if pk_columns != after.primary_keys.get(table):
            raise DatastoreObserverError(
                f"table {table!r}: primary key columns differ between snapshots "
                f"(before={pk_columns}, after={after.primary_keys.get(table)})"
            )
        if not pk_columns:
            raise DatastoreObserverError(f"table {table!r}: snapshot has no primary key columns recorded")

        primary_keys[table] = pk_columns
        tables[table] = _diff_table(table, pk_columns, before.tables[table], after.tables[table])

    return DBDiff(tables=tables, primary_keys=primary_keys)


def compare_deltas(base_delta: DBDiff, target_delta: DBDiff, config: NormalizeConfig | None = None) -> DBDiff:
    """Compare what changed in base's own database against what changed in target's own database.

    With separate databases per version, comparing final states directly
    is meaningless — the rows live in different databases entirely. What
    we can compare is each version's *delta*: what it inserted, deleted,
    and modified relative to its own identical starting seed. A row both
    versions inserted/modified/deleted identically cancels out; only
    genuine behavioral divergence between the two deltas remains.

    Per table, inserts and deletes are compared by primary key:
      - present in only one side's insert set -> an added/removed finding
      - inserted by both with different values -> a modified finding
    Deletes mirror this with the polarity flipped, since "only base
    deleted this row" means the row still exists in target's database.
    Modifies are compared similarly: rows both sides modified are
    compared by their resulting (after) values; a row only one side
    modified is reported directly, since the other side's current value
    is whatever it started as.

    Rows are paired across sides by *normalized* primary key rather than
    raw primary key: a primary key that's a UUID generated independently
    by each version's own server (the common case) never matches
    literally across two separate databases, even for a behaviorally
    identical row. Normalizing first reuses the same positional
    placeholder logic already used for HTTP bodies.
    """
    config = config or NormalizeConfig()
    table_names = sorted(set(base_delta.tables) | set(target_delta.tables))
    result_tables: dict[str, TableDiff] = {}
    primary_keys: dict[str, list[str]] = {}

    for table in table_names:
        base_pk = base_delta.primary_keys.get(table)
        target_pk = target_delta.primary_keys.get(table)
        pk_columns = base_pk or target_pk
        if base_pk is not None and target_pk is not None and base_pk != target_pk:
            raise DatastoreObserverError(
                f"table {table!r}: primary key columns differ between deltas "
                f"(base={base_pk}, target={target_pk})"
            )
        if not pk_columns:
            raise DatastoreObserverError(f"table {table!r}: no primary key columns available to compare deltas")

        primary_keys[table] = pk_columns
        result_tables[table] = _compare_table_deltas(
            table,
            pk_columns,
            base_delta.tables.get(table, TableDiff()),
            target_delta.tables.get(table, TableDiff()),
            config,
        )

    return DBDiff(tables=result_tables, primary_keys=primary_keys)


def _compare_table_deltas(
    table: str, pk_columns: list[str], base_diff: TableDiff, target_diff: TableDiff, config: NormalizeConfig
) -> TableDiff:
    base_normalizer = Normalizer(config)
    target_normalizer = Normalizer(config)

    inserted: list[dict[str, Any]] = []
    deleted: list[dict[str, Any]] = []
    modified: list[RowChange] = []

    # -- inserts: only base -> deleted finding, only target -> inserted finding,
    # both with the same normalized pk but different normalized values -> modified finding.
    paired, only_base, only_target = _pair_rows_by_normalized_pk(
        base_diff.inserted, target_diff.inserted, pk_columns, base_normalizer, target_normalizer
    )
    deleted.extend(only_base)
    inserted.extend(only_target)
    for base_row, base_normalized, target_row, target_normalized in paired:
        if base_normalized != target_normalized:
            modified.append(
                RowChange(
                    primary_key=dict(zip(pk_columns, _pk_tuple(pk_columns, table, base_row), strict=True)),
                    before=base_row,
                    after=target_row,
                )
            )

    # -- deletes: mirrored polarity, since "only base deleted this row" means
    # target's database still has it.
    paired, only_base, only_target = _pair_rows_by_normalized_pk(
        base_diff.deleted, target_diff.deleted, pk_columns, base_normalizer, target_normalizer
    )
    inserted.extend(only_base)
    deleted.extend(only_target)
    for base_row, base_normalized, target_row, target_normalized in paired:
        if base_normalized != target_normalized:
            modified.append(
                RowChange(
                    primary_key=dict(zip(pk_columns, _pk_tuple(pk_columns, table, base_row), strict=True)),
                    before=base_row,
                    after=target_row,
                )
            )

    # -- modifies: both -> compare resulting (after) values, only one side ->
    # report directly (the other side's current value is whatever it started as).
    paired_changes, only_base_changes, only_target_changes = _pair_changes_by_normalized_pk(
        base_diff.modified, target_diff.modified, pk_columns, base_normalizer, target_normalizer
    )
    for change in only_base_changes:
        modified.append(RowChange(primary_key=change.primary_key, before=change.after, after=change.before))
    for change in only_target_changes:
        modified.append(RowChange(primary_key=change.primary_key, before=change.before, after=change.after))
    for base_change, base_after_normalized, target_change, target_after_normalized in paired_changes:
        if base_after_normalized != target_after_normalized:
            modified.append(
                RowChange(primary_key=base_change.primary_key, before=base_change.after, after=target_change.after)
            )

    def row_sort_key(row: dict[str, Any]) -> tuple[str, ...]:
        return _pk_sort_key(_pk_tuple(pk_columns, table, row))

    def change_sort_key(change: RowChange) -> tuple[str, ...]:
        return _pk_sort_key(tuple(change.primary_key[col] for col in pk_columns))

    return TableDiff(
        inserted=sorted(inserted, key=row_sort_key),
        deleted=sorted(deleted, key=row_sort_key),
        modified=sorted(modified, key=change_sort_key),
    )


def _pair_rows_by_normalized_pk(
    base_rows: list[dict[str, Any]],
    target_rows: list[dict[str, Any]],
    pk_columns: list[str],
    base_normalizer: Normalizer,
    target_normalizer: Normalizer,
) -> tuple[
    list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    """Pair rows across two sides by normalized primary key, not raw primary key.

    Returns (paired, only_base, only_target). Each paired entry carries
    both raw rows plus both normalized rows: the caller builds a Finding
    from the raw data while deciding "changed or not" from the normalized
    data. Rows are consumed in list order, so ties pair up positionally.
    """
    target_by_key: dict[tuple[Any, ...], list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    for row in target_rows:
        normalized, _ = target_normalizer.normalize(row)
        key = tuple(normalized[col] for col in pk_columns)
        target_by_key.setdefault(key, []).append((row, normalized))

    paired: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]] = []
    only_base: list[dict[str, Any]] = []

    for row in base_rows:
        normalized, _ = base_normalizer.normalize(row)
        key = tuple(normalized[col] for col in pk_columns)
        bucket = target_by_key.get(key)
        if bucket:
            target_row, target_normalized = bucket.pop(0)
            paired.append((row, normalized, target_row, target_normalized))
        else:
            only_base.append(row)

    only_target = [row for bucket in target_by_key.values() for row, _ in bucket]
    return paired, only_base, only_target


def _pair_changes_by_normalized_pk(
    base_changes: list[RowChange],
    target_changes: list[RowChange],
    pk_columns: list[str],
    base_normalizer: Normalizer,
    target_normalizer: Normalizer,
) -> tuple[list[tuple[RowChange, dict[str, Any], RowChange, dict[str, Any]]], list[RowChange], list[RowChange]]:
    """Same pairing strategy as _pair_rows_by_normalized_pk, for RowChange objects."""

    def normalized_pk_and_after(change: RowChange, normalizer: Normalizer) -> tuple[tuple[Any, ...], dict[str, Any]]:
        normalized_pk_row, _ = normalizer.normalize(change.primary_key)
        normalized_after, _ = normalizer.normalize(change.after)
        key = tuple(normalized_pk_row[col] for col in pk_columns)
        return key, normalized_after

    target_by_key: dict[tuple[Any, ...], list[tuple[RowChange, dict[str, Any]]]] = {}
    for change in target_changes:
        key, normalized_after = normalized_pk_and_after(change, target_normalizer)
        target_by_key.setdefault(key, []).append((change, normalized_after))

    paired: list[tuple[RowChange, dict[str, Any], RowChange, dict[str, Any]]] = []
    only_base: list[RowChange] = []

    for change in base_changes:
        key, normalized_after = normalized_pk_and_after(change, base_normalizer)
        bucket = target_by_key.get(key)
        if bucket:
            target_change, target_after = bucket.pop(0)
            paired.append((change, normalized_after, target_change, target_after))
        else:
            only_base.append(change)

    only_target = [change for bucket in target_by_key.values() for change, _ in bucket]
    return paired, only_base, only_target


def _diff_table(
    table: str, pk_columns: list[str], before_rows: list[dict[str, Any]], after_rows: list[dict[str, Any]]
) -> TableDiff:
    before_by_pk = {_pk_tuple(pk_columns, table, row): row for row in before_rows}
    after_by_pk = {_pk_tuple(pk_columns, table, row): row for row in after_rows}

    inserted_pks = sorted(after_by_pk.keys() - before_by_pk.keys(), key=_pk_sort_key)
    deleted_pks = sorted(before_by_pk.keys() - after_by_pk.keys(), key=_pk_sort_key)
    common_pks = sorted(before_by_pk.keys() & after_by_pk.keys(), key=_pk_sort_key)

    inserted = [after_by_pk[pk] for pk in inserted_pks]
    deleted = [before_by_pk[pk] for pk in deleted_pks]
    modified = [
        RowChange(
            primary_key=dict(zip(pk_columns, pk, strict=True)),
            before=before_by_pk[pk],
            after=after_by_pk[pk],
        )
        for pk in common_pks
        if before_by_pk[pk] != after_by_pk[pk]
    ]
    return TableDiff(inserted=inserted, deleted=deleted, modified=modified)


def _pk_tuple(pk_columns: list[str], table: str, row: dict[str, Any]) -> tuple[Any, ...]:
    try:
        return tuple(row[col] for col in pk_columns)
    except KeyError as exc:
        raise DatastoreObserverError(f"table {table!r}: row missing primary key column {exc}: {row}") from exc
