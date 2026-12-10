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

Adding another datastore takes a DatastoreObserver subclass here in
engine/observers/ and an adapter in engine/datastores/ that returns it — never
a change to this module. The steps are in CONTRIBUTING.md under "Adding a
datastore".
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from typing import Any, Iterable, Mapping

import structlog
from pydantic import BaseModel, Field

from engine.identity import _ABSENT, KINDS, ChangedPath, Identity, diff_paths, kind_of, kinds_at, strictly_equal
from engine.manifest import NormalizeConfig
from engine.bodies import literal_record_diff
from engine.matching import Bags, Item, Match, has_list, changed_paths, match_items, noise_candidates

log = structlog.get_logger(__name__)


def _key_sort_key(key: tuple[Any, ...]) -> tuple[str, ...]:
    return tuple(str(part) for part in key)


class DatastoreObserverError(Exception):
    """Raised when a dataset can't be snapshotted or diffed."""


class UnobservableDatasetError(DatastoreObserverError):
    """A dataset the manifest names can't be observed as it is: no key fields, not a dataset of records, or absent.

    A problem with the manifest or the app's schema, not a bug in the engine:
    the run fails with this message (the CLI's "Error: ..." line, exit code
    2), which names the dataset and what to change.
    """


def unobservable_table(table: str, table_type: str | None) -> UnobservableDatasetError:
    """The error for a SQL table named in observe_datasets that has no primary key.

    table_type is what the catalog says the name is ("BASE TABLE", "VIEW",
    ...), or None when there is no such table.
    """
    if table_type is None:
        return UnobservableDatasetError(
            f"table {table!r} does not exist in the database. Check the name in observe_datasets"
        )
    if table_type.upper() != "BASE TABLE":
        return UnobservableDatasetError(
            f"{table!r} is a {table_type.lower()}, not a table: it has no rows of its own to diff. "
            "Remove it from observe_datasets"
        )
    return UnobservableDatasetError(
        f"table {table!r} has no primary key, so its rows can't be told apart across snapshots. "
        f"Add a primary key to {table!r}, or remove it from observe_datasets"
    )


class Snapshot(BaseModel):
    """Record state of observed datasets, plus the key fields used to match records across snapshots."""

    datasets: dict[str, list[dict[str, Any]]]
    key_fields: dict[str, list[str]]


class RecordChange(BaseModel):
    """A single record whose values differ between two snapshots, identified by its key."""

    key: dict[str, Any]
    before: dict[str, Any]
    after: dict[str, Any]
    # Paths (relative to the record) whose values differ, as the matcher found
    # them. The comparator reports these and never re-derives them; empty
    # means nothing reportable changed (only ignored fields, say).
    changed_paths: list[str] = Field(default_factory=list)
    # path -> the (before kind, after kind) pairs seen there. In memory only,
    # for setting aside measured noise; not part of the stored result.
    changed_kinds: dict[str, list[tuple[str, str]]] = Field(default_factory=dict, exclude=True)

    @classmethod
    def of(cls, key: dict[str, Any], before: dict[str, Any], after: dict[str, Any],
           changed: list[str]) -> "RecordChange":
        return cls(key=key, before=before, after=after, changed_paths=[str(p) for p in changed],
                   changed_kinds={str(p): sorted(kinds_at(p)) for p in changed})

    def changes(self) -> list[ChangedPath]:
        """The changed paths, each carrying the kinds of value on either side."""
        return [ChangedPath(p, self.changed_kinds.get(p, ())) for p in self.changed_paths]


class DatasetDiff(BaseModel):
    """What changed in one dataset between two snapshots."""

    inserted: list[dict[str, Any]] = Field(default_factory=list)
    deleted: list[dict[str, Any]] = Field(default_factory=list)
    modified: list[RecordChange] = Field(default_factory=list)


class DBDiff(BaseModel):
    """What changed across all observed datasets between two snapshots."""

    datasets: dict[str, DatasetDiff]
    key_fields: dict[str, list[str]] = Field(default_factory=dict)
    # Set by compare_deltas when matching gave up its bounded search: some of
    # these differences may not be real.
    matching_exhausted: bool = False
    # Set by compare_deltas: "<dataset> <inserted|deleted|modified>" -> (base,
    # target) counts of records left unpaired on both sides of that group, and
    # "<dataset> <kind> <list>[*]" -> the elements left unpaired on both sides
    # of an unordered list inside paired records (summed over the records).
    unpaired: dict[str, tuple[int, int]] = Field(default_factory=dict)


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
        read, and UnobservableDatasetError if it has no key fields, since
        record-by-record diffing depends on them.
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
        base_delta: DBDiff,
        target_delta: DBDiff,
        config: NormalizeConfig,
        *,
        fixed: Iterable[str] = frozenset(),
        unordered: Mapping[str, Iterable[str]] | None = None,
        declared: Mapping[str, Iterable[str]] | None = None,
        noise: Mapping[str, Iterable[str]] | None = None,
    ) -> DBDiff:
        return compare_deltas(base_delta, target_delta, config, fixed=fixed, unordered=unordered, declared=declared,
                              noise=noise)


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


def dataset_bags(
    datasets: Iterable[str],
    unordered: Mapping[str, Iterable[str]] | None = None,
    declared: Mapping[str, Iterable[str]] | None = None,
) -> dict[str, Bags]:
    """Per dataset, the record lists to match as bags: measured (star form) and declared (patterns)."""
    unordered, declared = unordered or {}, declared or {}
    return {
        ds: Bags(measured=frozenset(unordered.get(ds, ())), declared=tuple(declared.get(ds, ())))
        for ds in datasets
    }


def db_items(
    delta: DBDiff,
    key_fields: dict[str, list[str]],
    bags: Mapping[str, Bags] | None = None,
    noise: Mapping[str, Iterable[str]] | None = None,
) -> list[Item]:
    """The database adapter: each record in a delta is one item for the matcher.

    Items group by dataset and kind (inserted, deleted, modified), so only like
    pairs with like. An inserted or deleted record is one part, "record"; a
    modified record carries its key, before and after values, and only its
    after values are reported. The key fields are the item's fixed key when
    their values are fixed identifiers; generated keys are matched by content.

    A record is compared the way a response body is: its dataset's bag lists
    (bags) match as multisets, and an ordered list whose contents only moved
    is one "<list>[order]" change.

    noise: per item group (record_group), record-relative paths that are
    per-run noise; records pair without them (matching.Item.noise).
    """
    items: list[Item] = []
    for ds in sorted(delta.datasets):
        kf = key_fields.get(ds, [])
        ds_bags = (bags or {}).get(ds) or Bags()
        for kind in KINDS:
            group_noise = frozenset((noise or {}).get(record_group(ds, kind), ()))
            for rec in getattr(delta.datasets[ds], kind):
                if kind == "modified":
                    items.append(Item(group=f"{ds}\x00{kind}",
                                      parts=[("key", rec.key), ("before", rec.before), ("after", rec.after)],
                                      compared=["after"],
                                      keyvals=[(f, rec.key.get(f, _ABSENT)) for f in kf],
                                      key_paths=frozenset(f"{p}:{f}" for p in ("key", "before", "after") for f in kf),
                                      payload=(ds, kind, rec), bags=ds_bags,
                                      noise=dict.fromkeys(("key", "before", "after"), group_noise) if group_noise else {}))
                else:
                    items.append(Item(group=f"{ds}\x00{kind}", parts=[("record", rec)], compared=["record"],
                                      keyvals=[(f, rec.get(f, _ABSENT)) for f in kf],
                                      key_paths=frozenset(f"record:{f}" for f in kf),
                                      payload=(ds, kind, rec), bags=ds_bags,
                                      noise={"record": group_noise} if group_noise else {}))
    return items


def record_group(dataset: str, kind: str) -> str:
    """The matcher group of a dataset's inserted, deleted or modified records."""
    return f"{dataset}\x00{kind}"


def dataset_noise(noise: Mapping[str, Iterable[str]] | None) -> dict[str, frozenset[str]]:
    """Per-dataset noise paths (what calibration measured) as per-group noise for db_items."""
    return {record_group(ds, kind): frozenset(paths) for ds, paths in (noise or {}).items() for kind in KINDS}


def record_noise_candidates(deltas: list[DBDiff], i: Identity) -> dict[str, frozenset[str]]:
    """Per record group, calibration's noise candidates over one version's runs (matching.noise_candidates).

    A record stands for its values; a modified record for its after values.
    """
    groups = {(ds, kind) for d in deltas for ds in d.datasets for kind in KINDS}
    out: dict[str, frozenset[str]] = {}
    for ds, kind in sorted(groups):
        runs = [
            [rec.after if kind == "modified" else rec for rec in getattr(d.datasets.get(ds) or DatasetDiff(), kind)]
            for d in deltas
        ]
        candidates = noise_candidates(runs, i)
        if candidates:
            out[record_group(ds, kind)] = candidates
    return out


def match_deltas(
    base_delta: DBDiff, target_delta: DBDiff, identity: Identity, bags: Mapping[str, Bags] | None = None,
    noise: Mapping[str, Iterable[str]] | None = None,
) -> tuple[DBDiff, Match]:
    """compare_deltas over an Identity the caller holds, also returning the raw Match.

    The Match says whether the two deltas are structurally different and
    whether the bounded search gave up anywhere; compare_deltas is the
    everyday entry point. bags: per dataset, the record lists matched as bags.
    noise: per record group, paths records pair without (db_items).
    """
    datasets = sorted(set(base_delta.datasets) | set(target_delta.datasets))
    key_fields = {ds: (base_delta.key_fields.get(ds) or target_delta.key_fields.get(ds) or []) for ds in datasets}
    bags = dict(bags or {})
    i = identity
    m = match_items(db_items(base_delta, key_fields, bags, noise), db_items(target_delta, key_fields, bags, noise), i)

    def one_sided(before: dict[str, Any], after: dict[str, Any], ds: str) -> list[str]:
        """A record only one side modified: its own before and after, from one environment."""
        ds_bags = bags.get(ds) or Bags()
        if not (has_list(before) or has_list(after)):
            return diff_paths(before, after, i, None)
        return literal_record_diff(before, after, i.config, ds_bags)

    out = {ds: DatasetDiff() for ds in datasets}

    def keyed(rec: Any, kind: str, kf: list[str]) -> dict[str, Any]:
        source = rec.key if kind == "modified" else rec
        return {f: source.get(f) for f in kf}

    # "<dataset> <kind> <list>" -> (base, target) elements left unpaired, summed
    # over the record pairs whose unordered list ended with unpaired elements on
    # both sides: an element reported added and another removed may be one.
    lists_unpaired: dict[str, tuple[int, int]] = {}
    for b, t in m.pairs:
        lost: dict[str, tuple[int, int]] = {}
        changed = changed_paths(b, t, i, lost)
        for path, (nb, nt) in lost.items():
            group = f"{b.payload[0]} {b.payload[1]} {path}"
            sb, st = lists_unpaired.get(group, (0, 0))
            lists_unpaired[group] = (sb + nb, st + nt)
        if changed:
            ds, kind, rec_b = b.payload
            _, _, rec_t = t.payload
            before = rec_b.after if kind == "modified" else rec_b
            after = rec_t.after if kind == "modified" else rec_t
            out[ds].modified.append(
                RecordChange.of(keyed(rec_b, kind, key_fields[ds]), before, after, changed)
            )
    for item in m.left_b:
        ds, kind, rec = item.payload
        if kind == "inserted":
            out[ds].deleted.append(rec)        # base wrote it, target never did
        elif kind == "deleted":
            out[ds].inserted.append(rec)       # base deleted it, target still has it
        else:
            out[ds].modified.append(RecordChange.of(rec.key, rec.after, rec.before,
                                                    one_sided(rec.after, rec.before, ds)))
    for item in m.left_t:
        ds, kind, rec = item.payload
        if kind == "inserted":
            out[ds].inserted.append(rec)
        elif kind == "deleted":
            out[ds].deleted.append(rec)
        else:
            out[ds].modified.append(RecordChange.of(rec.key, rec.before, rec.after,
                                                    one_sided(rec.before, rec.after, ds)))

    for ds, dd in out.items():
        kf = key_fields[ds]
        dd.inserted.sort(key=lambda record: _key_sort_key(tuple(record.get(f) for f in kf)))
        dd.deleted.sort(key=lambda record: _key_sort_key(tuple(record.get(f) for f in kf)))
        dd.modified.sort(key=lambda change: _key_sort_key(tuple(change.key.get(f) for f in kf)))
    return DBDiff(datasets=out, key_fields=key_fields, unpaired=dict(sorted(lists_unpaired.items()))), m


def compare_deltas(
    base_delta: DBDiff,
    target_delta: DBDiff,
    config: NormalizeConfig,
    *,
    fixed: Iterable[str] = frozenset(),
    unordered: Mapping[str, Iterable[str]] | None = None,
    declared: Mapping[str, Iterable[str]] | None = None,
    noise: Mapping[str, Iterable[str]] | None = None,
) -> DBDiff:
    """Compare what changed in base's own database against what changed in target's own database.

    With separate databases per version, comparing final states directly
    is meaningless — the records live in different databases entirely. What
    we can compare is each version's *delta*: what it inserted, deleted,
    and modified relative to its own identical starting seed. A record both
    versions inserted/modified/deleted identically cancels out; only
    genuine behavioral divergence between the two deltas remains.

    Records are paired by the identity-aware matcher (engine/matching.py),
    never by position: a key both sides share as a fixed identifier anchors a
    pair, and generated ids (each version mints its own) pair only through a
    one-to-one mapping that holds across every record using them. The whole
    database comparison is one identity scope. fixed names the identifier
    values known to be the same in both environments (see
    matching.collect_fixed).

    A record is compared the way a response body is: unordered (per dataset,
    the record lists calibration measured as unordered, in star form) and
    declared (per dataset, the manifest's database.unordered_lists patterns)
    name the lists matched as bags, whatever their order; an element changed
    inside one is named at "[*]". Any other list is ordered, and when only its
    order differs the one changed path is "<list>[order]".

    noise names, per dataset, the record paths calibration measured as
    unstable: records pair without them, so two records that differ only in
    measured noise are the same record. Every path is still compared; the
    comparator decides which differences that noise excuses.

    A group whose matching ends with unpaired records on both sides is named
    in DBDiff.unpaired: its inserted and deleted records may be one record
    seen twice. So is an unordered list inside paired records whose elements
    end unpaired on both sides, as "<dataset> <kind> <list>[*]".

    Polarity reads from base to target:
      - a record only target inserted -> inserted; only base inserted -> deleted
      - deletes mirror this, since "only base deleted this record" means the
        record still exists in target's database
      - a paired record whose values differ -> modified, with the changed
        paths (relative to the record) in RecordChange.changed_paths
      - a record only one side modified -> modified, before/after being that
        side's change, oriented base to target
    """
    for dataset in sorted(set(base_delta.datasets) | set(target_delta.datasets)):
        base_key = base_delta.key_fields.get(dataset)
        target_key = target_delta.key_fields.get(dataset)
        if base_key is not None and target_key is not None and base_key != target_key:
            raise DatastoreObserverError(
                f"dataset {dataset!r}: key fields differ between deltas "
                f"(base={base_key}, target={target_key})"
            )
        if not (base_key or target_key):
            raise DatastoreObserverError(f"dataset {dataset!r}: no key fields available to compare deltas")
    datasets = set(base_delta.datasets) | set(target_delta.datasets)
    diff, m = match_deltas(base_delta, target_delta, Identity(config, fixed), dataset_bags(datasets, unordered, declared),
                           dataset_noise(noise))
    diff.matching_exhausted = m.exhausted
    diff.unpaired = dict(sorted(
        ({group.replace("\x00", " "): counts for group, counts in m.unpaired.items()} | diff.unpaired).items()
    ))
    return diff


def _diff_dataset(
    dataset: str, key_fields: list[str], before_records: list[dict[str, Any]], after_records: list[dict[str, Any]]
) -> DatasetDiff:
    before_by_key = {_key_tuple(key_fields, dataset, record): record for record in before_records}
    after_by_key = {_key_tuple(key_fields, dataset, record): record for record in after_records}

    def order(records: dict[tuple[Any, ...], dict[str, Any]]) -> Any:
        # Sorted by the key values as they read, the order records always had.
        return lambda key: _key_sort_key(tuple(records[key][field] for field in key_fields))

    inserted_keys = sorted(after_by_key.keys() - before_by_key.keys(), key=order(after_by_key))
    deleted_keys = sorted(before_by_key.keys() - after_by_key.keys(), key=order(before_by_key))
    common_keys = sorted(before_by_key.keys() & after_by_key.keys(), key=order(before_by_key))

    inserted = [after_by_key[key] for key in inserted_keys]
    deleted = [before_by_key[key] for key in deleted_keys]
    modified = [
        RecordChange(
            key={field: before_by_key[key][field] for field in key_fields},
            before=before_by_key[key],
            after=after_by_key[key],
        )
        for key in common_keys
        if not strictly_equal(before_by_key[key], after_by_key[key])
    ]
    return DatasetDiff(inserted=inserted, deleted=deleted, modified=modified)


def _key_tuple(key_fields: list[str], dataset: str, record: dict[str, Any]) -> tuple[Any, ...]:
    """The record's key as a hashable value that tells key values apart exactly as the database does.

    Each key value is tagged with its kind (identity.kind_of), so a bool and
    an int never collide (true and 1 are different keys), nor an id and the
    plain string it prints as. A document or list used as a key (a MongoDB
    _id may be either) becomes a nested tuple; a document keeps its field
    order, since {a: 1, b: 2} and {b: 2, a: 1} are different keys there.
    """
    try:
        return tuple(_hashable_key(record[field]) for field in key_fields)
    except KeyError as exc:
        raise DatastoreObserverError(f"dataset {dataset!r}: record missing key field {exc}: {record}") from exc
    except TypeError as exc:
        raise DatastoreObserverError(f"dataset {dataset!r}: a key value can't be used as a key ({exc}): {record}") from exc


def _hashable_key(value: Any) -> tuple[Any, ...]:
    if isinstance(value, dict):
        return ("object", tuple((key, _hashable_key(item)) for key, item in value.items()))
    if isinstance(value, list):
        return ("array", tuple(_hashable_key(item) for item in value))
    hash(value)  # a value of some other unhashable type fails here, with its type named
    return (kind_of(value), value)
