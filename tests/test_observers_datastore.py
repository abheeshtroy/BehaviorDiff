"""Tests for the datastore observer seam.

The diff and compare_deltas behavior itself is covered exhaustively by
test_observers_postgres.py through PostgresObserver; these only pin the seam:
the shared logic is reachable without any datastore, and each datastore
observer is a DatastoreObserver that inherits it unchanged.
"""

from __future__ import annotations

import pytest

from engine.observers import datastore
from engine.observers.datastore import DatastoreObserver, DatastoreObserverError, Snapshot
from engine.observers.postgres import PostgresObserver, PostgresObserverError


def test_datastore_observer_cannot_be_instantiated_without_snapshot() -> None:
    with pytest.raises(TypeError):
        DatastoreObserver()  # type: ignore[abstract]


def test_postgres_observer_is_a_datastore_observer() -> None:
    assert issubclass(PostgresObserver, DatastoreObserver)


def test_shared_diff_runs_without_any_datastore() -> None:
    before = Snapshot(tables={"orders": [{"id": 1, "status": "pending"}]}, primary_keys={"orders": ["id"]})
    after = Snapshot(tables={"orders": [{"id": 1, "status": "paid"}]}, primary_keys={"orders": ["id"]})

    result = datastore.diff(before, after)

    [change] = result.tables["orders"].modified
    assert change.before["status"] == "pending"
    assert change.after["status"] == "paid"
    assert PostgresObserver.diff(before, after) == result


def test_postgres_error_still_catches_shared_diff_errors() -> None:
    before = Snapshot(tables={"orders": []}, primary_keys={"orders": ["id"]})
    after = Snapshot(tables={"payments": []}, primary_keys={"payments": ["id"]})

    with pytest.raises(PostgresObserverError):
        datastore.diff(before, after)
    assert PostgresObserverError is DatastoreObserverError


# -- settled_snapshot --------------------------------------------------------------


class _Fake(DatastoreObserver):
    """A datastore with nothing to discover; subclasses script snapshot()."""

    def list_tables(self) -> list[str]:
        return []

    def primary_keys(self, tables: list[str]) -> dict[str, list[str]]:
        return {}


class _ScriptedObserver(_Fake):
    """Returns one scripted table state per read, repeating the last."""

    def __init__(self, states: list[list[dict]]) -> None:
        self.states = states
        self.reads = 0

    def snapshot(self, tables: list[str]) -> Snapshot:
        state = self.states[min(self.reads, len(self.states) - 1)]
        self.reads += 1
        return Snapshot(tables={"jobs": state}, primary_keys={"jobs": ["id"]})


def test_settled_snapshot_waits_for_a_late_write() -> None:
    observer = _ScriptedObserver([[], [{"id": 1}], [{"id": 1}]])

    snapshot = observer.settled_snapshot(["jobs"], timeout_s=5.0, interval_s=0.0)

    assert snapshot.tables["jobs"] == [{"id": 1}]
    assert observer.reads == 3


def test_settled_snapshot_stops_at_two_matching_reads() -> None:
    observer = _ScriptedObserver([[{"id": 1}]])

    observer.settled_snapshot(["jobs"], timeout_s=5.0, interval_s=0.0)

    assert observer.reads == 2


def test_settled_snapshot_ignores_row_order() -> None:
    observer = _ScriptedObserver([[{"id": 1}, {"id": 2}], [{"id": 2}, {"id": 1}]])

    observer.settled_snapshot(["jobs"], timeout_s=5.0, interval_s=0.0)

    assert observer.reads == 2


def test_settled_snapshot_with_no_timeout_reads_once() -> None:
    observer = _ScriptedObserver([[], [{"id": 1}]])

    snapshot = observer.settled_snapshot(["jobs"], timeout_s=0, interval_s=0.1)

    assert snapshot.tables["jobs"] == []
    assert observer.reads == 1


def test_settled_snapshot_gives_up_at_the_cap_and_logs_it() -> None:
    from structlog.testing import capture_logs

    class _NeverQuiet(_Fake):
        def __init__(self) -> None:
            self.reads = 0

        def snapshot(self, tables: list[str]) -> Snapshot:
            self.reads += 1
            return Snapshot(tables={"jobs": [{"id": self.reads}]}, primary_keys={"jobs": ["id"]})

    observer = _NeverQuiet()
    with capture_logs() as logs:
        snapshot = observer.settled_snapshot(["jobs"], timeout_s=0.2, interval_s=0.05)

    assert snapshot.tables["jobs"] == [{"id": observer.reads}]
    assert any("did not settle" in entry["event"] and entry["log_level"] == "warning" for entry in logs)



# -- discover_tables -----------------------------------------------------------------


class _Catalog(_Fake):
    def __init__(self, keys: dict[str, list[str]]) -> None:
        self.keys = keys

    def snapshot(self, tables: list[str]) -> Snapshot:
        raise AssertionError("discovery must not snapshot")

    def list_tables(self) -> list[str]:
        return sorted(self.keys)

    def primary_keys(self, tables: list[str]) -> dict[str, list[str]]:
        return {table: self.keys[table] for table in tables}


def test_discover_tables_returns_every_keyed_table() -> None:
    assert _Catalog({"orders": ["id"], "carts": ["id"]}).discover_tables() == ["carts", "orders"]


def test_a_discovered_table_without_a_primary_key_is_skipped_with_a_warning() -> None:
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        tables = _Catalog({"orders": ["id"], "audit_log": []}).discover_tables()

    assert tables == ["orders"]
    [warning] = [entry for entry in logs if entry["log_level"] == "warning"]
    assert warning["tables"] == ["audit_log"]
