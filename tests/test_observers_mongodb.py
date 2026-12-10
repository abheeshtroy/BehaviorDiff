"""The MongoDB observer and adapter, without a server.

What a live server adds (transactions on the replica set, reads back of real
documents, reset across databases) is covered by tests/test_integration_mongodb.py
and the benchmark's cases 38-48.
"""

from __future__ import annotations

import datetime as dt
import decimal
import json
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from bson import Binary, Code, DBRef, MaxKey, MinKey, Regex, Timestamp
from bson.decimal128 import Decimal128
from bson.int64 import Int64
from bson.objectid import ObjectId
from bson.tz_util import utc as bson_utc

from engine.comparator import compare
from engine.datastores import mongodb as adapter_module
from engine.datastores.base import ProvisionContext
from engine.datastores.mongodb import MongoAdapter, MongoInstance, load_seed, seed_object_id
from engine.errors import OrchestratorError
from engine.identity import Identity, Overlay, diff_paths, kind_of, same_value, strictly_equal
from engine.manifest import NormalizeConfig
from engine.observers.datastore import DatastoreObserver, Snapshot, UnobservableDatasetError
from engine.observers.mongodb import MongoObserver, MongoObserverError, ObjectIdStr, UuidStr, convert, parse_dsn

HEX = "64b000000000000000000001"


# -- conversion ------------------------------------------------------------------


def test_each_bson_type_converts_to_its_comparison_value() -> None:
    when = dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=bson_utc)
    u = uuid.UUID("12345678-1234-5678-1234-567812345678")
    doc = convert(
        {
            "_id": ObjectId(HEX),
            "i32": 5,
            "i64": Int64(5),
            "dbl": 5.0,
            "dec": Decimal128("1.10"),
            "at": when,
            "u": u,
            "flag": True,
            "nested": {"ids": [ObjectId(HEX)]},
        }
    )
    assert type(doc["_id"]) is ObjectIdStr and doc["_id"] == HEX
    assert type(doc["i32"]) is int
    assert type(doc["i64"]) is Int64 and doc["i64"] == 5
    assert type(doc["dbl"]) is float
    assert doc["dec"] == decimal.Decimal("1.10") and type(doc["dec"]) is decimal.Decimal
    assert doc["at"] == when and doc["at"].tzinfo == dt.timezone.utc
    assert type(doc["u"]) is UuidStr and doc["u"] == str(u)
    assert doc["flag"] is True
    assert type(doc["nested"]["ids"][0]) is ObjectIdStr


@pytest.mark.parametrize(
    ("value", "tag"),
    [
        (Timestamp(1, 2), "$timestamp"),
        (Binary(b"\x01\x02", 0), "$binary"),
        (b"\x01\x02", "$binary"),
        (Regex("^a", "i"), "$regularExpression"),
        (Code("x = 1"), "$code"),
        (DBRef("orders", ObjectId(HEX)), "$ref"),
        (MinKey(), "$minKey"),
        (MaxKey(), "$maxKey"),
    ],
)
def test_other_bson_types_become_their_relaxed_extended_json(value: Any, tag: str) -> None:
    converted = convert(value)
    assert isinstance(converted, dict) and tag in converted
    json.dumps(converted)  # serializable as it stands


def test_registered_kinds_are_checked_before_the_builtins_they_extend() -> None:
    assert kind_of(ObjectIdStr(HEX)) == "objectId"
    assert kind_of(Int64(1)) == "int64"
    assert kind_of(UuidStr(str(uuid.uuid4()))) == "uuid"
    assert kind_of(HEX) == "string"
    assert kind_of(1) == "int"


def test_a_typed_id_is_not_the_same_value_as_the_string_it_prints_as() -> None:
    assert not same_value(ObjectIdStr(HEX), HEX)
    assert not same_value(Int64(5), 5)
    assert not strictly_equal({"stock": Int64(5)}, {"stock": 5})
    assert strictly_equal({"_id": ObjectIdStr(HEX)}, {"_id": ObjectIdStr(HEX)})


def test_typed_ids_are_always_identifiers() -> None:
    i = Identity(NormalizeConfig())  # no adapter shape: only the registered kind makes it one
    assert i.is_identifier("anything", ObjectIdStr(HEX))
    assert i.is_identifier("anything", UuidStr(str(uuid.uuid4())))
    assert not i.is_identifier("anything", HEX)


def test_a_generated_typed_id_that_turns_into_a_plain_string_is_a_change() -> None:
    # Both sides are generated ids that map one-to-one; only the kind changed.
    i = Identity(NormalizeConfig())
    i.config._identifier_pattern = MongoAdapter().identifier_pattern()
    changed = diff_paths({"_id": ObjectIdStr("aa" * 12)}, {"_id": "bb" * 12}, i, Overlay(i))
    assert changed == ["_id"]
    assert sorted(changed[0].kinds) == [("objectId", "string")]
    # The same kind on both sides binds as before.
    assert diff_paths({"_id": ObjectIdStr("aa" * 12)}, {"_id": ObjectIdStr("bb" * 12)}, i, Overlay(i)) == []


# -- saved runs ------------------------------------------------------------------


def _type_only_finding(before: Any, after: Any) -> dict[str, Any]:
    """The saved-run form of the one finding target's type-only rewrite of a seeded record produces."""
    seeded = Snapshot(datasets={"products": [{"_id": ObjectIdStr(HEX), "v": before}]}, key_fields={"products": ["_id"]})
    written = Snapshot(datasets={"products": [{"_id": ObjectIdStr(HEX), "v": after}]}, key_fields={"products": ["_id"]})
    base_delta = DatastoreObserver.diff(seeded, seeded)
    target_delta = DatastoreObserver.diff(seeded, written)
    db_diff = DatastoreObserver.compare_deltas(base_delta, target_delta, NormalizeConfig(), fixed={HEX})
    result = compare(
        http_diffs=[], database_diff=db_diff, outbound_diff=None, normalize_config=NormalizeConfig(),
        total_workflows=1, total_steps=1, duration_seconds=0.0, database_type="mongodb",
    )
    (finding,) = result.findings
    saved = json.loads(json.dumps(result.model_dump(mode="json")))
    return saved["findings"][0] | {"_changed_paths": finding.changed_paths}


@pytest.mark.parametrize(
    ("before", "after", "saved_before", "saved_after"),
    [
        (ObjectIdStr(HEX), HEX, {"$oid": HEX}, HEX),
        (5, Int64(5), 5, {"$numberLong": "5"}),
        (1200, 1200.0, 1200, 1200.0),
        (UuidStr("12345678-1234-5678-1234-567812345678"), "12345678-1234-5678-1234-567812345678",
         {"$uuid": "12345678-1234-5678-1234-567812345678"}, "12345678-1234-5678-1234-567812345678"),
    ],
)
def test_a_type_only_change_is_a_finding_whose_saved_evidence_shows_both_kinds(
    before: Any, after: Any, saved_before: Any, saved_after: Any
) -> None:
    finding = _type_only_finding(before, after)
    assert finding["_changed_paths"] == ["v"]
    assert finding["evidence_base"]["v"] == saved_before
    assert finding["evidence_target"]["v"] == saved_after
    assert finding["evidence_base"]["_id"] == {"$oid": HEX}


def test_every_converted_value_survives_the_saved_run() -> None:
    doc = convert(
        {
            "_id": ObjectId(HEX), "n": Int64(3), "d": Decimal128("2.5"), "at": dt.datetime(2026, 1, 1, tzinfo=bson_utc),
            "u": uuid.UUID(int=1), "ts": Timestamp(1, 1), "re": Regex("x"),
        }
    )
    finding = _type_only_finding(doc, {**doc, "n": 3})
    assert finding["evidence_base"]["v"]["n"] == {"$numberLong": "3"}
    assert finding["evidence_target"]["v"]["n"] == 3
    assert finding["evidence_base"]["v"]["d"] == "2.5"


# -- connection strings ----------------------------------------------------------


def test_parse_dsn_returns_the_database_in_the_path() -> None:
    assert parse_dsn("mongodb://127.0.0.1:1/shop?directConnection=true") == "shop"
    assert parse_dsn("mongodb+srv://u:p@c.example.net/a%20b") == "a b"
    with pytest.raises(MongoObserverError, match="must name the database"):
        parse_dsn("mongodb://127.0.0.1:1/")
    with pytest.raises(MongoObserverError, match="scheme 'mysql'"):
        parse_dsn("mysql://u:p@h/db")


# -- seed --------------------------------------------------------------------------


def _write_seed(tmp_path: Path, data: Any) -> Path:
    path = tmp_path / "seed.json"
    path.write_text(data if isinstance(data, str) else json.dumps(data))
    return path


def test_seed_ids_are_assigned_by_position_in_the_file_and_are_deterministic(tmp_path: Path) -> None:
    seed = _write_seed(
        tmp_path,
        {
            "collections": {
                "a": {"documents": [{"_id": {"$oid": HEX}, "n": 1}, {"n": 2}]},
                "empty": {},
                "b": {"documents": [{"n": 3}], "indexes": [{"keys": [["n", 1]], "unique": True}]},
            }
        },
    )
    first, second = load_seed(seed), load_seed(seed)
    assert list(first) == ["a", "empty", "b"]
    assert first["empty"] == {"documents": [], "indexes": []}
    (_, explicit), (_, assigned) = first["a"]["documents"]
    assert explicit["_id"] == ObjectId(HEX)
    assert assigned["_id"] == seed_object_id(1)
    assert list(assigned) == ["_id", "n"]
    assert first["b"]["documents"][0] == (2, {"_id": seed_object_id(2), "n": 3})
    assert first == second


def test_an_engine_assigned_id_has_the_fixed_timestamp_middle_and_counter() -> None:
    oid = seed_object_id(2)
    assert oid.generation_time == dt.datetime(2020, 1, 1, tzinfo=bson_utc)
    assert oid.binary[4:9] == b"bdiff"
    assert int.from_bytes(oid.binary[9:], "big") == 2
    assert seed_object_id(0) < seed_object_id(1) < seed_object_id(2)


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ("{not json", "not valid MongoDB Extended JSON"),
        ({"products": []}, 'expected {"collections"'),
        ({"collections": {"p": {"rows": []}}}, "collection 'p': expected an object"),
        ({"collections": {"p": {"documents": {}}}}, "collection 'p': \"documents\" must be a list"),
        ({"collections": {"p": {"indexes": [{"unique": True}]}}}, "collection 'p': index 0 needs"),
        ({"collections": {"p": {"documents": [{"n": 1}]}, "q": {"documents": [{}, 7]}}}, "collection 'q', document 2"),
        ({"collections": {"system.x": {}}}, "collection 'system.x': not a valid collection name"),
    ],
)
def test_seed_errors_name_the_collection_and_document_position(tmp_path: Path, data: Any, message: str) -> None:
    with pytest.raises(OrchestratorError, match=message.replace("(", r"\(").replace("{", r"\{").replace('"', '"')):
        load_seed(_write_seed(tmp_path, data))


# -- adapter -----------------------------------------------------------------------


def _instance(name: str = "behaviordiff-run-mongodb-base", database: str = "behaviordiff") -> MongoInstance:
    container = MagicMock()
    container.name = name
    return MongoInstance(label="base", container=container, host_port=49152, database_name=database)


def test_provision_runs_mongod_as_a_single_node_replica_set(monkeypatch: pytest.MonkeyPatch) -> None:
    started: dict[str, Any] = {}

    def fake_start(ctx, type_name, label, environment, port, command=None):  # noqa: ANN001, ANN202
        started.update(type_name=type_name, environment=environment, port=port, command=command)
        return MagicMock(label=label, container=MagicMock(), host_port=1)

    monkeypatch.setattr(adapter_module, "start_server_container", fake_start)
    ctx = ProvisionContext(
        client=MagicMock(), network="n", run_id="r", labels={}, image="mongo:8.0",
        register_container=lambda c: None, register_volume=lambda v: None, database_name="shop",
    )
    instance = MongoAdapter().provision(ctx, "base")
    assert started == {
        "type_name": "mongodb", "environment": {}, "port": 27017,
        "command": ["mongod", "--replSet", "rs0", "--bind_ip_all"],
    }
    assert instance.database_name == "shop"


def test_every_connection_string_connects_directly() -> None:
    adapter, instance = MongoAdapter(), _instance(database="shop")
    assert adapter.host_dsn(instance) == "mongodb://127.0.0.1:49152/shop?directConnection=true"
    env = adapter.app_environment(instance)
    uri = "mongodb://behaviordiff-run-mongodb-base:27017/shop?directConnection=true"
    assert {k: env[k] for k in ("DATABASE_URL", "MONGODB_URI", "MONGODB_URL", "MONGO_URL", "MONGO_URI")} == dict.fromkeys(
        ("DATABASE_URL", "MONGODB_URI", "MONGODB_URL", "MONGO_URL", "MONGO_URI"), uri
    )
    assert env["MONGODB_DB"] == env["MONGO_DB"] == "shop"


def _fake_client(monkeypatch: pytest.MonkeyPatch, **admin_replies: Any) -> MagicMock:
    client = MagicMock()
    client.__enter__.return_value = client

    def command(name: str, *args: Any) -> Any:
        reply = admin_replies.get(name, {"ok": 1})
        if isinstance(reply, BaseException):
            raise reply
        return reply

    client.admin.command.side_effect = command
    monkeypatch.setattr(MongoAdapter, "_client", lambda self, server: client)
    return client


def test_wait_ready_initiates_the_replica_set_once_with_the_container_as_its_member(monkeypatch) -> None:
    client = _fake_client(monkeypatch, hello={"isWritablePrimary": True})
    adapter, instance = MongoAdapter(), _instance()
    adapter.wait_ready(instance)
    adapter.wait_ready(instance)  # a second wait (after a reset, say) does not initiate again
    initiations = [c for c in client.admin.command.call_args_list if c.args[0] == "replSetInitiate"]
    assert len(initiations) == 1
    assert initiations[0].args[1] == {
        "_id": "rs0", "members": [{"_id": 0, "host": "behaviordiff-run-mongodb-base:27017"}]
    }


def test_wait_ready_fails_with_the_container_logs_when_no_primary_appears(monkeypatch) -> None:
    _fake_client(monkeypatch, hello={"isWritablePrimary": False})
    monkeypatch.setattr(adapter_module, "_MONGO_READY_TIMEOUT_S", 0.2)
    monkeypatch.setattr(adapter_module, "_MONGO_READY_INTERVAL_S", 0.05)
    monkeypatch.setattr(adapter_module, "tail_logs", lambda container: "LOGS")
    with pytest.raises(OrchestratorError, match=r"(?s)writable replica set primary.*waiting on: primary.*LOGS"):
        MongoAdapter().wait_ready(_instance())


def test_reset_drops_every_database_but_mongodb_s_own(monkeypatch) -> None:
    client = _fake_client(monkeypatch)
    client.list_database_names.return_value = ["admin", "behaviordiff", "config", "local", "shop"]
    MongoAdapter().reset(_instance())
    assert [c.args[0] for c in client.drop_database.call_args_list] == ["behaviordiff", "shop"]


def test_run_notices_name_views_and_other_databases_holding_data(monkeypatch) -> None:
    client = MagicMock()
    client.__enter__.return_value = client
    client.list_database_names.return_value = ["admin", "behaviordiff", "config", "local", "shop"]
    db = client.get_database.return_value
    db.list_collections.return_value = [
        {"name": "orders", "type": "collection"},
        {"name": "order_totals", "type": "view"},
        {"name": "metrics", "type": "timeseries"},
        {"name": "system.views", "type": "collection"},
        {"name": "system.buckets.metrics", "type": "collection"},
    ]
    monkeypatch.setattr(MongoObserver, "_client", lambda self: client)
    observer = MongoObserver("mongodb://127.0.0.1:1/behaviordiff?directConnection=true")

    assert observer.list_datasets() == ["orders"]
    assert MongoAdapter().run_notices(observer.dsn) == {
        "unobserved_collection": ["metrics (timeseries)", "order_totals (view)"],
        "unobserved_database_written": ["shop"],
    }
    with pytest.raises(UnobservableDatasetError, match="'order_totals' is a view"):
        observer.snapshot(["order_totals"])


def test_run_notices_are_empty_when_everything_is_observed(monkeypatch) -> None:
    client = MagicMock()
    client.__enter__.return_value = client
    client.list_database_names.return_value = ["admin", "config", "local", "behaviordiff"]
    client.get_database.return_value.list_collections.return_value = [{"name": "orders", "type": "collection"}]
    monkeypatch.setattr(MongoObserver, "_client", lambda self: client)
    assert MongoAdapter().run_notices("mongodb://h:1/behaviordiff") == {}


def test_snapshot_keys_every_collection_by_id_and_reads_a_missing_one_as_empty(monkeypatch) -> None:
    client = MagicMock()
    client.__enter__.return_value = client
    db = client.get_database.return_value
    db.list_collections.return_value = [{"name": "products", "type": "collection"}]
    collections = {"products": [{"_id": ObjectId(HEX), "stock": Int64(3)}], "orders": []}
    db.__getitem__.side_effect = lambda name: MagicMock(find=MagicMock(return_value=iter(collections[name])))
    monkeypatch.setattr(MongoObserver, "_client", lambda self: client)

    snap = MongoObserver("mongodb://h:1/behaviordiff").snapshot(["orders", "products"])
    assert snap.key_fields == {"orders": ["_id"], "products": ["_id"]}
    assert snap.datasets["orders"] == []
    (product,) = snap.datasets["products"]
    assert type(product["_id"]) is ObjectIdStr and type(product["stock"]) is Int64
