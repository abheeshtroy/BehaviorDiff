"""Datastore observer seam: the DB-agnostic half of observing a database.

Observing a datastore splits into two halves:

  - Reading live state, which is datastore-specific: connecting, discovering
    each dataset's key fields, and fetching its records. Each datastore
    observer (PostgresObserver, MySQLObserver) implements this as
    ``snapshot(datasets) -> Snapshot``.

The vocabulary here is family-neutral: a *dataset* is a named group of
observed items (a SQL table), a *record* is one item (a row), and its *key
fields* identify it (the primary key columns). Each engine's observer maps
those onto its own concepts.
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


def _key_sort_key(key: tuple[Any, ...]) -> tuple[str, ...]:
    return tuple(str(part) for part in key)


class DatastoreObserverError(Exception):
    """Raised when a dataset can't be snapshotted or diffed."""


class Snapshot(BaseModel):
    """Record state of observed datasets, plus the key fields used to match records across snapshots."""

    datasets: dict[str, list[dict[str, Any]]]
    key_fields: dict[str, list[str]]


class RecordChange(BaseModel):
    """A single record whose values differ between two snapshots, identified by its key."""

    key: dict[str, Any]
    before: dict[str, Any]
    after: dict[str, Any]


class DatasetDiff(BaseModel):
    """What changed in one dataset between two snapshots."""

    inserted: list[dict[str, Any]] = Field(default_factory=list)
    deleted: list[dict[str, Any]] = Field(default_factory=list)
    modified: list[RecordChange] = Field(default_factory=list)


class DBDiff(BaseModel):
    """What changed across all observed datasets between two snapshots."""

    datasets: dict[str, DatasetDiff]
    key_fields: dict[str, list[str]] = Field(default_factory=dict)


class DatastoreObserver(ABC):
    """Reads the record state of selected datasets from one live datastore.

    Implementations own everything datastore-specific — connecting, key
    discovery, record fetching, identifier quoting — and hand back a
    ``Snapshot``. Diffing is shared: ``diff`` and ``compare_deltas`` are
    exposed here as static methods over snapshots, identical for every
    datastore.
    """

    @abstractmethod
    def snapshot(self, datasets: list[str]) -> Snapshot:
        """Read all records from the given datasets, keyed by dataset name.

        Must raise DatastoreObserverError (or a subclass) if a dataset can't be
        read or has no key fields, since record-by-record diffing depends on them.
        """

    @abstractmethod
    def list_datasets(self) -> list[str]:
        """Every user dataset in the connected database/schema, sorted by name.

        User data only — for a SQL engine, base tables: no views, and nothing
        from the engine's system catalogs. Scoped the same way snapshot()
        resolves an unqualified name, so every name returned can be
        snapshotted as given.
        """

    @abstractmethod
    def key_fields(self, datasets: list[str]) -> dict[str, list[str]]:
        """Each dataset's key fields, in key order; [] for a dataset without one."""

    def discover_datasets(self) -> list[str]:
        """The datasets to observe when the manifest names none: every keyed user dataset.

        A discovered dataset with no key fields can't be diffed record by
        record. The user never asked for it, so it is skipped with a warning
        rather than failing the run — unlike a dataset the manifest names,
        which snapshot() still refuses.
        """
        datasets = self.list_datasets()
        keys = self.key_fields(datasets)
        keyless = [dataset for dataset in datasets if not keys.get(dataset)]
        if keyless:
            log.warning(
                "skipping discovered datasets without key fields; add a key or list datasets explicitly",
                datasets=keyless,
            )
        observed = [dataset for dataset in datasets if keys.get(dataset)]
        log.info("discovered datasets to observe", datasets=observed)
        return observed

    def settled_snapshot(self, datasets: list[str], *, timeout_s: float, interval_s: float) -> Snapshot:
        """Snapshot the datasets once they stop changing.

        An app can answer a request before it has finished writing: a
        background task, an async job, a queue consumer may land its records a
        moment later. Reads repeat, interval_s apart, until two consecutive
        reads hold the same records, and the last one is returned. If timeout_s
        passes first, the latest read is returned and the cap is logged — the
        datasets never went quiet, so the snapshot may be mid-write.

        A timeout_s of 0 is a single read, the same as snapshot().
        """
        previous = self.snapshot(datasets)
        if timeout_s <= 0:
            return previous

        deadline = time.monotonic() + timeout_s
        reads = 1
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                log.warning(
                    "database did not settle before the cap; using the latest read",
                    datasets=datasets,
                    timeout_s=timeout_s,
                    reads=reads,
                )
                return previous
            time.sleep(min(interval_s, remaining))
            current = self.snapshot(datasets)
            reads += 1
            if _same_state(previous, current):
                log.debug("database settled", datasets=datasets, reads=reads)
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
    """True when two snapshots hold the same records, whatever order the database returned them in."""
    if first.key_fields != second.key_fields or first.datasets.keys() != second.datasets.keys():
        return False
    return all(
        sorted(map(_record_identity, first.datasets[dataset]))
        == sorted(map(_record_identity, second.datasets[dataset]))
        for dataset in first.datasets
    )


def _record_identity(record: dict[str, Any]) -> str:
    return repr(sorted((field, repr(value)) for field, value in record.items()))


def diff(before: Snapshot, after: Snapshot) -> DBDiff:
    """Compare two snapshots and return inserted, deleted, and modified records per dataset.

    Pure function over already-captured snapshot data — never touches
    the database.
    """
    before_datasets = set(before.datasets)
    after_datasets = set(after.datasets)
    if before_datasets != after_datasets:
        raise DatastoreObserverError(
            f"snapshots observe different datasets: before={sorted(before_datasets)} "
            f"after={sorted(after_datasets)}"
        )

    datasets: dict[str, DatasetDiff] = {}
    key_fields: dict[str, list[str]] = {}
    for dataset in sorted(before_datasets):
        fields = before.key_fields.get(dataset)
        if fields != after.key_fields.get(dataset):
            raise DatastoreObserverError(
                f"dataset {dataset!r}: key fields differ between snapshots "
                f"(before={fields}, after={after.key_fields.get(dataset)})"
            )
        if not fields:
            raise DatastoreObserverError(f"dataset {dataset!r}: snapshot has no key fields recorded")

        key_fields[dataset] = fields
        datasets[dataset] = _diff_dataset(dataset, fields, before.datasets[dataset], after.datasets[dataset])

    return DBDiff(datasets=datasets, key_fields=key_fields)


def compare_deltas(base_delta: DBDiff, target_delta: DBDiff, config: NormalizeConfig | None = None) -> DBDiff:
    """Compare what changed in base's own database against what changed in target's own database.

    With separate databases per version, comparing final states directly
    is meaningless — the records live in different databases entirely. What
    we can compare is each version's *delta*: what it inserted, deleted,
    and modified relative to its own identical starting seed. A record both
    versions inserted/modified/deleted identically cancels out; only
    genuine behavioral divergence between the two deltas remains.

    Per dataset, inserts and deletes are compared by key:
      - present in only one side's insert set -> an added/removed finding
      - inserted by both with different values -> a modified finding
    Deletes mirror this with the polarity flipped, since "only base
    deleted this record" means the record still exists in target's database.
    Modifies are compared similarly: records both sides modified are
    compared by their resulting (after) values; a record only one side
    modified is reported directly, since the other side's current value
    is whatever it started as.

    Records are paired across sides by *normalized* key rather than raw
    key: a key that's a UUID generated independently by each version's own
    server (the common case) never matches literally across two separate
    databases, even for a behaviorally identical record. Normalizing first
    reuses the same positional placeholder logic already used for HTTP
    bodies.
    """
    config = config or NormalizeConfig()
    dataset_names = sorted(set(base_delta.datasets) | set(target_delta.datasets))
    result_datasets: dict[str, DatasetDiff] = {}
    key_fields: dict[str, list[str]] = {}

    for dataset in dataset_names:
        base_key = base_delta.key_fields.get(dataset)
        target_key = target_delta.key_fields.get(dataset)
        fields = base_key or target_key
        if base_key is not None and target_key is not None and base_key != target_key:
            raise DatastoreObserverError(
                f"dataset {dataset!r}: key fields differ between deltas "
                f"(base={base_key}, target={target_key})"
            )
        if not fields:
            raise DatastoreObserverError(f"dataset {dataset!r}: no key fields available to compare deltas")

        key_fields[dataset] = fields
        result_datasets[dataset] = _compare_dataset_deltas(
            dataset,
            fields,
            base_delta.datasets.get(dataset, DatasetDiff()),
            target_delta.datasets.get(dataset, DatasetDiff()),
            config,
        )

    return DBDiff(datasets=result_datasets, key_fields=key_fields)


def _compare_dataset_deltas(
    dataset: str, key_fields: list[str], base_diff: DatasetDiff, target_diff: DatasetDiff, config: NormalizeConfig
) -> DatasetDiff:
    base_normalizer = Normalizer(config)
    target_normalizer = Normalizer(config)

    inserted: list[dict[str, Any]] = []
    deleted: list[dict[str, Any]] = []
    modified: list[RecordChange] = []

    # -- inserts: only base -> deleted finding, only target -> inserted finding,
    # both with the same normalized key but different normalized values -> modified finding.
    paired, only_base, only_target = _pair_records_by_normalized_key(
        base_diff.inserted, target_diff.inserted, key_fields, base_normalizer, target_normalizer
    )
    deleted.extend(only_base)
    inserted.extend(only_target)
    for base_record, base_normalized, target_record, target_normalized in paired:
        if base_normalized != target_normalized:
            modified.append(
                RecordChange(
                    key=dict(zip(key_fields, _key_tuple(key_fields, dataset, base_record), strict=True)),
                    before=base_record,
                    after=target_record,
                )
            )

    # -- deletes: mirrored polarity, since "only base deleted this record" means
    # target's database still has it.
    paired, only_base, only_target = _pair_records_by_normalized_key(
        base_diff.deleted, target_diff.deleted, key_fields, base_normalizer, target_normalizer
    )
    inserted.extend(only_base)
    deleted.extend(only_target)
    for base_record, base_normalized, target_record, target_normalized in paired:
        if base_normalized != target_normalized:
            modified.append(
                RecordChange(
                    key=dict(zip(key_fields, _key_tuple(key_fields, dataset, base_record), strict=True)),
                    before=base_record,
                    after=target_record,
                )
            )

    # -- modifies: both -> compare resulting (after) values, only one side ->
    # report directly (the other side's current value is whatever it started as).
    paired_changes, only_base_changes, only_target_changes = _pair_changes_by_normalized_key(
        base_diff.modified, target_diff.modified, key_fields, base_normalizer, target_normalizer
    )
    for change in only_base_changes:
        modified.append(RecordChange(key=change.key, before=change.after, after=change.before))
    for change in only_target_changes:
        modified.append(RecordChange(key=change.key, before=change.before, after=change.after))
    for base_change, base_after_normalized, target_change, target_after_normalized in paired_changes:
        if base_after_normalized != target_after_normalized:
            modified.append(RecordChange(key=base_change.key, before=base_change.after, after=target_change.after))

    def record_sort_key(record: dict[str, Any]) -> tuple[str, ...]:
        return _key_sort_key(_key_tuple(key_fields, dataset, record))

    def change_sort_key(change: RecordChange) -> tuple[str, ...]:
        return _key_sort_key(tuple(change.key[field] for field in key_fields))

    return DatasetDiff(
        inserted=sorted(inserted, key=record_sort_key),
        deleted=sorted(deleted, key=record_sort_key),
        modified=sorted(modified, key=change_sort_key),
    )


def _pair_records_by_normalized_key(
    base_records: list[dict[str, Any]],
    target_records: list[dict[str, Any]],
    key_fields: list[str],
    base_normalizer: Normalizer,
    target_normalizer: Normalizer,
) -> tuple[
    list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    """Pair records across two sides by normalized key, not raw key.

    Returns (paired, only_base, only_target). Each paired entry carries
    both raw records plus both normalized records: the caller builds a
    Finding from the raw data while deciding "changed or not" from the
    normalized data. Records are consumed in list order, so ties pair up
    positionally.
    """
    target_by_key: dict[tuple[Any, ...], list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    for record in target_records:
        normalized, _ = target_normalizer.normalize(record)
        key = tuple(normalized[field] for field in key_fields)
        target_by_key.setdefault(key, []).append((record, normalized))

    paired: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]] = []
    only_base: list[dict[str, Any]] = []

    for record in base_records:
        normalized, _ = base_normalizer.normalize(record)
        key = tuple(normalized[field] for field in key_fields)
        bucket = target_by_key.get(key)
        if bucket:
            target_record, target_normalized = bucket.pop(0)
            paired.append((record, normalized, target_record, target_normalized))
        else:
            only_base.append(record)

    only_target = [record for bucket in target_by_key.values() for record, _ in bucket]
    return paired, only_base, only_target


def _pair_changes_by_normalized_key(
    base_changes: list[RecordChange],
    target_changes: list[RecordChange],
    key_fields: list[str],
    base_normalizer: Normalizer,
    target_normalizer: Normalizer,
) -> tuple[
    list[tuple[RecordChange, dict[str, Any], RecordChange, dict[str, Any]]], list[RecordChange], list[RecordChange]
]:
    """Same pairing strategy as _pair_records_by_normalized_key, for RecordChange objects."""

    def normalized_key_and_after(
        change: RecordChange, normalizer: Normalizer
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        normalized_key_record, _ = normalizer.normalize(change.key)
        normalized_after, _ = normalizer.normalize(change.after)
        key = tuple(normalized_key_record[field] for field in key_fields)
        return key, normalized_after

    target_by_key: dict[tuple[Any, ...], list[tuple[RecordChange, dict[str, Any]]]] = {}
    for change in target_changes:
        key, normalized_after = normalized_key_and_after(change, target_normalizer)
        target_by_key.setdefault(key, []).append((change, normalized_after))

    paired: list[tuple[RecordChange, dict[str, Any], RecordChange, dict[str, Any]]] = []
    only_base: list[RecordChange] = []

    for change in base_changes:
        key, normalized_after = normalized_key_and_after(change, base_normalizer)
        bucket = target_by_key.get(key)
        if bucket:
            target_change, target_after = bucket.pop(0)
            paired.append((change, normalized_after, target_change, target_after))
        else:
            only_base.append(change)

    only_target = [change for bucket in target_by_key.values() for change, _ in bucket]
    return paired, only_base, only_target


def _diff_dataset(
    dataset: str, key_fields: list[str], before_records: list[dict[str, Any]], after_records: list[dict[str, Any]]
) -> DatasetDiff:
    before_by_key = {_key_tuple(key_fields, dataset, record): record for record in before_records}
    after_by_key = {_key_tuple(key_fields, dataset, record): record for record in after_records}

    inserted_keys = sorted(after_by_key.keys() - before_by_key.keys(), key=_key_sort_key)
    deleted_keys = sorted(before_by_key.keys() - after_by_key.keys(), key=_key_sort_key)
    common_keys = sorted(before_by_key.keys() & after_by_key.keys(), key=_key_sort_key)

    inserted = [after_by_key[key] for key in inserted_keys]
    deleted = [before_by_key[key] for key in deleted_keys]
    modified = [
        RecordChange(
            key=dict(zip(key_fields, key, strict=True)),
            before=before_by_key[key],
            after=after_by_key[key],
        )
        for key in common_keys
        if before_by_key[key] != after_by_key[key]
    ]
    return DatasetDiff(inserted=inserted, deleted=deleted, modified=modified)


def _key_tuple(key_fields: list[str], dataset: str, record: dict[str, Any]) -> tuple[Any, ...]:
    try:
        return tuple(record[field] for field in key_fields)
    except KeyError as exc:
        raise DatastoreObserverError(f"dataset {dataset!r}: record missing key field {exc}: {record}") from exc
