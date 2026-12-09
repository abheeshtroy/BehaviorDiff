"""Tests for the datastore observer seam.

The diff and compare_deltas behavior itself is covered exhaustively by
test_observers_postgres.py through PostgresObserver; these only pin the seam:
the shared logic is reachable without any datastore, and each datastore
observer is a DatastoreObserver that inherits it unchanged.
"""

from __future__ import annotations

import pytest

from engine.identity import strictly_equal
from engine.manifest import NormalizeConfig
from engine.observers import datastore
from engine.observers.datastore import DatastoreObserver, DatastoreObserverError, Snapshot, _key_tuple, diff
from engine.observers.postgres import PostgresObserver, PostgresObserverError


def test_datastore_observer_cannot_be_instantiated_without_snapshot() -> None:
    with pytest.raises(TypeError):
        DatastoreObserver()  # type: ignore[abstract]


def test_postgres_observer_is_a_datastore_observer() -> None:
    assert issubclass(PostgresObserver, DatastoreObserver)


def test_shared_diff_runs_without_any_datastore() -> None:
    before = Snapshot(datasets={"orders": [{"id": 1, "status": "pending"}]}, key_fields={"orders": ["id"]})
    after = Snapshot(datasets={"orders": [{"id": 1, "status": "paid"}]}, key_fields={"orders": ["id"]})

    result = datastore.diff(before, after)

    [change] = result.datasets["orders"].modified
    assert change.before["status"] == "pending"
    assert change.after["status"] == "paid"
    assert PostgresObserver.diff(before, after) == result


def test_postgres_error_still_catches_shared_diff_errors() -> None:
    before = Snapshot(datasets={"orders": []}, key_fields={"orders": ["id"]})
    after = Snapshot(datasets={"payments": []}, key_fields={"payments": ["id"]})

    with pytest.raises(PostgresObserverError):
        datastore.diff(before, after)
    assert PostgresObserverError is DatastoreObserverError


# -- settled_snapshot --------------------------------------------------------------


class _Fake(DatastoreObserver):
    """A datastore with nothing to discover; subclasses script snapshot()."""

    def list_datasets(self) -> list[str]:
        return []

    def key_fields(self, datasets: list[str]) -> dict[str, list[str]]:
        return {}


class _ScriptedObserver(_Fake):
    """Returns one scripted dataset state per read, repeating the last."""

    def __init__(self, states: list[list[dict]]) -> None:
        self.states = states
        self.reads = 0

    def snapshot(self, datasets: list[str]) -> Snapshot:
        state = self.states[min(self.reads, len(self.states) - 1)]
        self.reads += 1
        return Snapshot(datasets={"jobs": state}, key_fields={"jobs": ["id"]})


def test_settled_snapshot_waits_for_a_late_write() -> None:
    observer = _ScriptedObserver([[], [{"id": 1}], [{"id": 1}]])

    snapshot = observer.settled_snapshot(["jobs"], timeout_s=5.0, interval_s=0.0)

    assert snapshot.datasets["jobs"] == [{"id": 1}]
    assert observer.reads == 3


def test_settled_snapshot_stops_at_two_matching_reads() -> None:
    observer = _ScriptedObserver([[{"id": 1}]])

    observer.settled_snapshot(["jobs"], timeout_s=5.0, interval_s=0.0)

    assert observer.reads == 2


def test_settled_snapshot_ignores_record_order() -> None:
    observer = _ScriptedObserver([[{"id": 1}, {"id": 2}], [{"id": 2}, {"id": 1}]])

    observer.settled_snapshot(["jobs"], timeout_s=5.0, interval_s=0.0)

    assert observer.reads == 2


def test_settled_snapshot_with_no_timeout_reads_once() -> None:
    observer = _ScriptedObserver([[], [{"id": 1}]])

    snapshot = observer.settled_snapshot(["jobs"], timeout_s=0, interval_s=0.1)

    assert snapshot.datasets["jobs"] == []
    assert observer.reads == 1


def test_settled_snapshot_gives_up_at_the_cap_and_logs_it() -> None:
    from structlog.testing import capture_logs

    class _NeverQuiet(_Fake):
        def __init__(self) -> None:
            self.reads = 0

        def snapshot(self, datasets: list[str]) -> Snapshot:
            self.reads += 1
            return Snapshot(datasets={"jobs": [{"id": self.reads}]}, key_fields={"jobs": ["id"]})

    observer = _NeverQuiet()
    with capture_logs() as logs:
        snapshot = observer.settled_snapshot(["jobs"], timeout_s=0.2, interval_s=0.05)

    assert snapshot.datasets["jobs"] == [{"id": observer.reads}]
    assert any("did not settle" in entry["event"] and entry["log_level"] == "warning" for entry in logs)



# -- discover_datasets -----------------------------------------------------------------


class _Catalog(_Fake):
    def __init__(self, keys: dict[str, list[str]]) -> None:
        self.keys = keys

    def snapshot(self, datasets: list[str]) -> Snapshot:
        raise AssertionError("discovery must not snapshot")

    def list_datasets(self) -> list[str]:
        return sorted(self.keys)

    def key_fields(self, datasets: list[str]) -> dict[str, list[str]]:
        return {dataset: self.keys[dataset] for dataset in datasets}


def test_discover_datasets_returns_every_keyed_dataset() -> None:
    assert _Catalog({"orders": ["id"], "carts": ["id"]}).discover_datasets() == ["carts", "orders"]


def test_a_discovered_dataset_without_key_fields_is_skipped_with_a_warning() -> None:
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        datasets = _Catalog({"orders": ["id"], "audit_log": []}).discover_datasets()

    assert datasets == ["orders"]
    [warning] = [entry for entry in logs if entry["log_level"] == "warning"]
    assert warning["datasets"] == ["audit_log"]


# -- type-strict deltas --------------------------------------------------------------
#
# Whether a seeded record changed is decided type-strictly, like every other
# comparison: Python's == says True == 1 and 2 == 2.0, which would leave a
# record whose value changed type alone out of the delta, so no finding could
# ever name it.


def _settings(value: object) -> Snapshot:
    return Snapshot(datasets={"settings": [{"key": "gift_wrap", "value": value}]}, key_fields={"settings": ["key"]})


def _changed_paths(seeded: object, written: object) -> list[str] | None:
    """The changed paths of the one modified record target's delta holds against an unchanged base, or None."""
    target_delta = datastore.diff(_settings(seeded), _settings(written))
    base_delta = datastore.diff(_settings(seeded), _settings(seeded))
    result = datastore.compare_deltas(base_delta, target_delta, NormalizeConfig())
    modified = result.datasets["settings"].modified
    assert result.datasets["settings"].inserted == [] and result.datasets["settings"].deleted == []
    if not target_delta.datasets["settings"].modified:
        assert modified == []
        return None
    [change] = modified
    return change.changed_paths


@pytest.mark.parametrize(
    ("seeded", "written", "path"),
    [
        (True, 1, "value"),
        (2, 2.0, "value"),
        (1, "1", "value"),
        ({"a": 1}, {"a": 1.0}, "value.a"),
        ({"outer": {"a": True}}, {"outer": {"a": 1}}, "value.outer.a"),
        ([1], [1.0], "value[0]"),
    ],
)
def test_a_value_whose_type_alone_changed_is_a_modified_record(seeded: object, written: object, path: str) -> None:
    assert _changed_paths(seeded, written) == [path]


@pytest.mark.parametrize(
    "value",
    [True, 1, 2.0, "1", None, {"a": 1, "b": [True, 2.5]}, [1, "x", {"k": False}]],
)
def test_the_same_value_and_type_is_no_change(value: object) -> None:
    assert _changed_paths(value, value) is None


def test_dict_key_order_alone_is_no_change() -> None:
    assert _changed_paths({"a": 1, "b": {"x": True, "y": 2.0}}, {"b": {"y": 2.0, "x": True}, "a": 1}) is None


def test_list_order_is_a_change() -> None:
    assert _changed_paths([1, 2], [2, 1]) is not None


def test_strictly_equal_keeps_json_types_apart_at_any_depth() -> None:
    assert not strictly_equal(True, 1)
    assert not strictly_equal(1, 1.0)
    assert not strictly_equal(0, False)
    assert not strictly_equal({"a": [1]}, {"a": [1.0]})
    assert not strictly_equal([1, 2], [2, 1])
    assert not strictly_equal({"a": 1}, {"a": 1, "b": 2})
    assert strictly_equal({"a": 1, "b": [True]}, {"b": [True], "a": 1})
    assert strictly_equal(None, None)


# -- record keys ---------------------------------------------------------------
#
# A key read from a document store can be any value: a bool, an embedded
# document, a list. _key_tuple must make every one hashable, and tell apart
# exactly the keys the database tells apart.


def _keyed(*records: dict) -> Snapshot:
    return Snapshot(datasets={"things": list(records)}, key_fields={"things": ["_id"]})


def test_a_bool_key_and_an_int_key_never_collide() -> None:
    assert _key_tuple(["_id"], "things", {"_id": True}) != _key_tuple(["_id"], "things", {"_id": 1})
    assert _key_tuple(["_id"], "things", {"_id": 1}) != _key_tuple(["_id"], "things", {"_id": 1.0})

    # true and 1 are two records: replacing one with the other is a delete and an insert.
    delta = diff(_keyed({"_id": True, "v": "a"}), _keyed({"_id": 1, "v": "a"}))
    assert delta.datasets["things"].deleted == [{"_id": True, "v": "a"}]
    assert delta.datasets["things"].inserted == [{"_id": 1, "v": "a"}]
    assert delta.datasets["things"].modified == []


def test_an_embedded_document_works_as_a_key() -> None:
    key = {"region": "eu", "n": 7}
    assert hash(_key_tuple(["_id"], "things", {"_id": key}))

    delta = diff(_keyed({"_id": key, "v": 1}), _keyed({"_id": dict(key), "v": 2}))
    (change,) = delta.datasets["things"].modified
    assert change.key == {"_id": key}
    assert change.before["v"] == 1 and change.after["v"] == 2


def test_an_embedded_document_key_s_field_order_counts() -> None:
    # The database treats {a: 1, b: 2} and {b: 2, a: 1} as different _ids.
    assert _key_tuple(["_id"], "things", {"_id": {"a": 1, "b": 2}}) != _key_tuple(
        ["_id"], "things", {"_id": {"b": 2, "a": 1}}
    )
    delta = diff(_keyed({"_id": {"a": 1, "b": 2}}), _keyed({"_id": {"b": 2, "a": 1}}))
    assert len(delta.datasets["things"].deleted) == 1
    assert len(delta.datasets["things"].inserted) == 1


def test_a_list_key_and_nested_values_are_hashable_and_tagged() -> None:
    assert _key_tuple(["_id"], "t", {"_id": [1, {"x": True}]}) != _key_tuple(["_id"], "t", {"_id": [1, {"x": 1}]})
    assert hash(_key_tuple(["_id"], "t", {"_id": [1, {"x": [True]}]}))


def test_a_key_of_an_unhashable_type_fails_naming_the_dataset() -> None:
    with pytest.raises(DatastoreObserverError, match="dataset 'things'.*can't be used as a key"):
        _key_tuple(["_id"], "things", {"_id": {1, 2}})


def test_plain_keys_still_diff_as_before() -> None:
    delta = diff(
        Snapshot(datasets={"t": [{"id": 2, "v": 1}, {"id": 10, "v": 1}]}, key_fields={"t": ["id"]}),
        Snapshot(datasets={"t": [{"id": 2, "v": 2}, {"id": 10, "v": 2}, {"id": 3, "v": 0}]}, key_fields={"t": ["id"]}),
    )
    assert [c.key for c in delta.datasets["t"].modified] == [{"id": 10}, {"id": 2}]  # sorted as text, as always
    assert delta.datasets["t"].inserted == [{"id": 3, "v": 0}]
