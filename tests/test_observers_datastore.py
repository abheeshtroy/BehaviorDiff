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
