"""MongoDB adapter: one mongod per version, each a single-node replica set.

Snapshots are read by engine.observers.mongodb.MongoObserver.

mongod runs as a replica set (--replSet rs0) because transactions and change
streams need one: a standalone server rejects a transaction outright, so an
app that uses with_transaction would fail under the engine and pass in
production.

Authentication is off. With a replica set, authentication also requires a
keyFile shared by the members, and the credentials the engine set up would be
public anyway (they would sit in this file). The server's port is published on
loopback only, as every adapter's is, so nothing off the host can reach it.

Every connection string carries directConnection=true: a driver handed a
replica set member otherwise tries to discover the set's other members by the
host names the set was initiated with, which only resolve on the run's Docker
network.

The seed is MongoDB Extended JSON (seed.json, read with bson.json_util):

    {"collections": {"<name>": {"documents": [...],
                                "indexes": [{"keys": [["sku", 1]], "unique": true}]}}}

Each collection, in file order, is created (even with no documents), given its
indexes, and has its documents inserted in order. A document without an _id is
given one by the engine, never by the server: an ObjectId whose timestamp is
2020-01-01T00:00Z, whose middle five bytes are fixed, and whose counter is the
document's position in the whole file (from 0). Both versions, and every
reseed, so get identical ids, which the comparison treats as fixed ids; and
ids increase in file order, as ids of real inserts would.
"""

from __future__ import annotations

import datetime as dt
import re
import time
from dataclasses import dataclass
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from bson import json_util
from bson.objectid import ObjectId
from pymongo import MongoClient
from pymongo.errors import OperationFailure, PyMongoError

from engine.containers import tail_logs
from engine.datastores._server import LOOPBACK, ServerInstance, start_server_container
from engine.datastores._onboarding import literal_hits
from engine.datastores.base import (
    DEFAULT_DATABASE_NAME,
    DatastoreAdapter,
    DatastoreDsnError,
    Instance,
    LocationHint,
    OnboardingSignals,
    ProvisionContext,
)
from engine.errors import OrchestratorError
from engine.observers.datastore import DatastoreObserver, DatastoreObserverError
from engine.observers.mongodb import SYSTEM_DATABASES, MongoObserver, parse_dsn

_MONGO_IMAGE = "mongo:8.0"
_MONGO_PORT = 27017
_REPLICA_SET = "rs0"

_MONGO_READY_TIMEOUT_S = 60.0
_MONGO_READY_INTERVAL_S = 0.5
_CONNECT_TIMEOUT_MS = 2_000

# An ObjectId of the engine's own, for a seeded document without an _id:
# timestamp 2020-01-01T00:00:00Z, five fixed bytes, then a 3-byte counter.
_SEED_ID_TIMESTAMP = int(dt.datetime(2020, 1, 1, tzinfo=dt.timezone.utc).timestamp())
_SEED_ID_MIDDLE = b"bdiff"
_SEED_ID_MAX_COUNTER = 0xFFFFFF

# The ObjectId shape, as a plain string in a response or an outbound body.
_OBJECT_ID_HEX = re.compile(r"^[0-9a-f]{24}\Z")

# What a database name may not contain, on any platform MongoDB runs on.
_DATABASE_NAME_FORBIDDEN = set('/\\. "$*<>:|?\x00')
_DATABASE_NAME_MAX_BYTES = 63

_NAME = r"[A-Za-z_][\w.-]*"
_ONBOARDING = OnboardingSignals(
    dependency_patterns=tuple(
        re.compile(p)
        for p in (
            r"pymongo",
            r"motor",
            r"mongoengine",
            r"beanie",
            r"odmantic",
            r"mongodb",  # the Node driver
            r"mongoose",
            r"mongo(id)?",  # the Ruby driver and ODM
            r"go\.mongodb\.org/mongo-driver(/v\d+)?",
        )
    ),
    image_patterns=(re.compile(r"(.*/)?(mongo|mongodb|mongodb-community-server|mongodb-enterprise-server)"),),
    url_patterns=(re.compile(r"\bmongodb(?:\+srv)?://"),),
    weak_patterns=(re.compile(r"^\s*(?:import|from)\s+(?:pymongo|motor|bson)\b", re.MULTILINE),),
    dataset_patterns=(
        # db["orders"], database()["orders"]
        re.compile(rf"""\b(?:db|database)(?:\(\))?\s*\[\s*['"](?P<dataset>{_NAME})['"]\s*\]"""),
        # db.get_collection("orders"), db.collection("orders") (Node), db.Collection("orders") (Go)
        re.compile(rf"""\.(?:get_collection|collection|Collection)\s*\(\s*['"](?P<dataset>{_NAME})['"]"""),
        # db.orders.insert_one(...), database().orders.find(...)
        re.compile(
            r"\b(?:db|database\(\))\.(?P<dataset>[A-Za-z_]\w*)\."
            r"(?:find|insert|update|delete|replace|aggregate|count|distinct|bulk_write|create_index)\w*\s*\("
        ),
    ),
    env_names=("DATABASE_URL", "MONGODB_URI", "MONGODB_URL", "MONGO_URL", "MONGO_URI", "MONGODB_DB", "MONGO_DB"),
    seed_suffixes=(".json",),
    default_seed="seed.json",
)

# A database named by a literal: client["shop"], MongoClient(...)["shop"],
# client.get_database("shop"), client.db("shop") (Node), client.Database("shop")
# (Go), or a mongodb:// URL with a database path.
_LITERAL_NAMES = (
    re.compile(rf"""(?:\b\w*client\w*|MongoClient\([^)]*\))\s*\[\s*['"](?P<name>{_NAME})['"]\s*\]""", re.IGNORECASE),
    re.compile(rf"""\.(?:get_database|db|Database)\s*\(\s*['"](?P<name>{_NAME})['"]"""),
    re.compile(r"""\bmongodb(?:\+srv)?://[^/'"\s]+/(?P<name>[A-Za-z_][\w-]*)"""),
)


@dataclass
class MongoInstance(ServerInstance):
    """One version's mongod, and the database the app and the engine use on it."""

    database_name: str = DEFAULT_DATABASE_NAME
    # replSetInitiate runs once per container, on its first wait_ready.
    initiated: bool = False


class MongoAdapter(DatastoreAdapter):
    name = "mongodb"
    label = "MongoDB"
    default_image = _MONGO_IMAGE

    def provision(self, ctx: ProvisionContext, version_label: str) -> MongoInstance:
        server = start_server_container(
            ctx,
            self.name,
            version_label,
            {},
            _MONGO_PORT,
            command=["mongod", "--replSet", _REPLICA_SET, "--bind_ip_all"],
        )
        return MongoInstance(
            label=server.label,
            container=server.container,
            host_port=server.host_port,
            database_name=ctx.database_name,
        )

    def wait_ready(self, instance: Instance) -> None:
        """Wait for ping, initiate the one-member replica set once, then wait until it is a writable primary."""
        server = _server(instance)
        deadline = time.monotonic() + _MONGO_READY_TIMEOUT_S
        stage = "ping"
        last_error: BaseException | None = None
        while time.monotonic() < deadline:
            try:
                with self._client(server) as client:
                    client.admin.command("ping")
                    if not server.initiated:
                        stage = "replSetInitiate"
                        self._initiate(client, server)
                        server.initiated = True
                    stage = "primary"
                    if client.admin.command("hello").get("isWritablePrimary"):
                        return
                    last_error = None
            except PyMongoError as exc:
                last_error = exc
            time.sleep(_MONGO_READY_INTERVAL_S)

        raise OrchestratorError(
            f"{server.label} {self.name} did not become a writable replica set primary within "
            f"{_MONGO_READY_TIMEOUT_S}s (waiting on: {stage}; last error: {last_error}).\n"
            f"container logs:\n{tail_logs(server.container)}"
        )

    def _initiate(self, client: MongoClient, server: MongoInstance) -> None:
        config = {"_id": _REPLICA_SET, "members": [{"_id": 0, "host": f"{server.container.name}:{_MONGO_PORT}"}]}
        try:
            client.admin.command("replSetInitiate", config)
        except OperationFailure as exc:
            # A retry after a timed-out first attempt: the set already exists.
            if exc.code != 23:  # AlreadyInitialized
                raise

    def seed(self, instance: Instance, seed_path: Path) -> None:
        server = _server(instance)
        collections = load_seed(seed_path)
        try:
            with self._client(server) as client:
                db = client[server.database_name]
                for name, spec in collections.items():
                    try:
                        db.create_collection(name)
                        for index in spec["indexes"]:
                            options = {key: value for key, value in index.items() if key != "keys"}
                            db[name].create_index([tuple(pair) for pair in index["keys"]], **options)
                    except PyMongoError as exc:
                        raise OrchestratorError(
                            f"seed {seed_path}: collection {name!r}: failed to create it or its indexes "
                            f"for {server.label}: {exc}"
                        ) from exc
                    for position, document in spec["documents"]:
                        try:
                            db[name].insert_one(document)
                        except PyMongoError as exc:
                            raise OrchestratorError(
                                f"seed {seed_path}: collection {name!r}, document {position} "
                                f"(position in the file, from 0): insert failed for {server.label}: {exc}"
                            ) from exc
        except PyMongoError as exc:
            raise OrchestratorError(f"failed to seed {server.label} {self.name} from {seed_path}: {exc}") from exc

    def reset(self, instance: Instance) -> None:
        """Drop every database that is not MongoDB's own; the replica set's config (in local) stays.

        Not only the app's database: an app that wrote to another one must not
        carry that state into the next calibration run.
        """
        server = _server(instance)
        try:
            with self._client(server) as client:
                for name in client.list_database_names():
                    if name not in SYSTEM_DATABASES:
                        client.drop_database(name)
        except PyMongoError as exc:
            raise OrchestratorError(f"failed to reset {server.label} {self.name} databases: {exc}") from exc

    def app_environment(self, instance: Instance) -> dict[str, str]:
        """The URI under every name an app commonly reads it from, plus the database name."""
        server = _server(instance)
        # Apps reach their database over the run's docker network, by container name.
        uri = _dsn(server.container.name, _MONGO_PORT, server.database_name)
        env = {name: uri for name in ("DATABASE_URL", "MONGODB_URI", "MONGODB_URL", "MONGO_URL", "MONGO_URI")}
        env.update({"MONGODB_DB": server.database_name, "MONGO_DB": server.database_name})
        return env

    def host_dsn(self, instance: Instance) -> str:
        server = _server(instance)
        return _dsn(LOOPBACK, server.host_port, server.database_name)

    def connection_hint(self) -> str:
        return 'connect with MONGODB_URI (or DATABASE_URL, MONGO_URL) and the database in MONGODB_DB, as the engine sets them'

    def observer(self, dsn: str) -> DatastoreObserver:
        return MongoObserver(dsn)

    def onboarding(self) -> OnboardingSignals:
        return _ONBOARDING

    def location_hints(self, sources: Mapping[str, str]) -> list[LocationHint]:
        """A database the code names itself instead of reading MONGODB_DB; database.name can run it under that name."""
        hints: list[LocationHint] = []
        for pattern in _LITERAL_NAMES:
            for path, line, match in literal_hits(sources, pattern):
                name = match.group("name")
                try:
                    self.validate_database_name(name)
                except ValueError as exc:
                    hints.append(
                        LocationHint(
                            file=path,
                            line=line,
                            message=(
                                f"uses the database {name!r} named in the code, which database.name can't be "
                                f"({exc}); read MONGODB_DB instead"
                            ),
                        )
                    )
                    continue
                hints.append(
                    LocationHint(
                        file=path,
                        line=line,
                        message=(
                            f"uses the database {name!r} named in the code; database.name is set to it, "
                            f"or read MONGODB_DB, which the engine sets to database.name"
                        ),
                        database_name=name,
                    )
                )
        return sorted(hints, key=lambda hint: (hint.file, hint.line))

    def validate_dsn(self, dsn: str) -> None:
        try:
            parse_dsn(dsn)
        except DatastoreObserverError as exc:
            raise DatastoreDsnError(f"database.type is {self.name!r}: {exc}") from exc

    def validate_database_name(self, name: str) -> None:
        if not name:
            raise ValueError("database.name must not be empty")
        if name in SYSTEM_DATABASES:
            raise ValueError(f"database.name {name!r} is one of MongoDB's own databases; choose another")
        forbidden = sorted(set(name) & _DATABASE_NAME_FORBIDDEN)
        if forbidden:
            raise ValueError(f"database.name {name!r} contains characters MongoDB forbids: {forbidden}")
        if len(name.encode()) > _DATABASE_NAME_MAX_BYTES:
            raise ValueError(f"database.name {name!r} is longer than {_DATABASE_NAME_MAX_BYTES} bytes")

    def identifier_pattern(self) -> re.Pattern[str]:
        # An ObjectId reaches a response or an outbound body as its hex string,
        # which only this shape can recognize. Scoped to MongoDB runs: with
        # calibration_runs of 1, a value that is not in the seed can't be told
        # apart from a generated id, so every shape recognized as an id is one
        # more kind of value whose real change could be bound away as two ids
        # mapping to each other. Other databases' runs never need this one.
        return _OBJECT_ID_HEX

    def run_notices(self, dsn: str) -> dict[str, list[str]]:
        return MongoObserver(dsn).unobserved()

    def _client(self, server: MongoInstance) -> MongoClient:
        return MongoClient(
            _dsn(LOOPBACK, server.host_port, server.database_name),
            serverSelectionTimeoutMS=_CONNECT_TIMEOUT_MS,
            connectTimeoutMS=_CONNECT_TIMEOUT_MS,
        )


def _dsn(host: str, port: int, database: str) -> str:
    return f"mongodb://{host}:{port}/{database}?directConnection=true"


def seed_object_id(position: int) -> ObjectId:
    """The _id the engine gives the seed's document at position (from 0, across the whole file)."""
    if not 0 <= position <= _SEED_ID_MAX_COUNTER:
        raise OrchestratorError(f"seed document position {position} is out of range for an engine-assigned _id")
    return ObjectId(_SEED_ID_TIMESTAMP.to_bytes(4, "big") + _SEED_ID_MIDDLE + position.to_bytes(3, "big"))


def load_seed(seed_path: Path) -> dict[str, dict[str, Any]]:
    """Parse a seed.json: collection -> {"documents": [(position, document)], "indexes": [...]}, in file order.

    Documents without an _id are given the engine's (seed_object_id). Raises
    OrchestratorError naming the collection and document position for
    anything malformed.
    """
    try:
        data = json_util.loads(seed_path.read_text())
    except (OSError, ValueError) as exc:
        raise OrchestratorError(f"seed {seed_path}: not valid MongoDB Extended JSON: {exc}") from exc
    if not isinstance(data, dict) or set(data) != {"collections"} or not isinstance(data["collections"], dict):
        raise OrchestratorError(
            f'seed {seed_path}: expected {{"collections": {{"<name>": {{"documents": [...], "indexes": [...]}}}}}}'
        )

    parsed: dict[str, dict[str, Any]] = {}
    position = 0
    for name, spec in data["collections"].items():
        where = f"seed {seed_path}: collection {name!r}"
        if not name or name.startswith("system.") or "$" in name or "\x00" in name:
            raise OrchestratorError(f"{where}: not a valid collection name")
        if not isinstance(spec, dict) or not set(spec) <= {"documents", "indexes"}:
            raise OrchestratorError(f'{where}: expected an object with "documents" and/or "indexes"')
        documents = spec.get("documents", [])
        indexes = spec.get("indexes", [])
        if not isinstance(documents, list):
            raise OrchestratorError(f'{where}: "documents" must be a list')
        if not isinstance(indexes, list):
            raise OrchestratorError(f'{where}: "indexes" must be a list')
        for n, index in enumerate(indexes):
            keys = index.get("keys") if isinstance(index, dict) else None
            if not (
                isinstance(keys, list)
                and keys
                and all(isinstance(pair, list) and len(pair) == 2 and isinstance(pair[0], str) for pair in keys)
            ):
                raise OrchestratorError(f'{where}: index {n} needs "keys": [["field", 1], ...]')

        placed: list[tuple[int, dict[str, Any]]] = []
        for document in documents:
            if not isinstance(document, dict):
                raise OrchestratorError(f"{where}, document {position} (position in the file, from 0): not an object")
            if "_id" not in document:
                document = {"_id": seed_object_id(position), **document}
            placed.append((position, document))
            position += 1
        parsed[name] = {"documents": placed, "indexes": indexes}
    return parsed


def _server(instance: Instance) -> MongoInstance:
    if not isinstance(instance, MongoInstance):
        raise TypeError(f"expected the instance MongoAdapter.provision returned, got {type(instance).__name__}")
    return instance
