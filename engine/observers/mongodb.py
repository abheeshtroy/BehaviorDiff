"""MongoDB observer: snapshots selected collections from a live MongoDB database.

The MongoDB half of the datastore seam. Collections are the seam's datasets,
documents its records, and every collection's key field is _id. Diffing is
shared with every other datastore and lives in engine.observers.datastore.

Documents are free-typed and nested, so every value is converted at read time
into something the comparison can tell apart type for type, and that survives
a saved run:

    ObjectId          ObjectIdStr: a str holding the 24-char lowercase hex;
                      kind "objectId", always an identifier
    int32             int
    Int64             kept as bson's Int64 (an int subclass); kind "int64"
    double            float
    Decimal128        decimal.Decimal
    datetime          datetime, in UTC
    UUID (subtype 4)  UuidStr: a str holding the canonical form; kind "uuid",
                      always an identifier
    anything else     its relaxed Extended JSON document ({"$timestamp": ...},
                      {"$binary": ...}, {"$regularExpression": ...}), so it
                      is distinct by structure and serializable

The three kinds are registered with engine.identity, so a type-only change
(an ObjectId written back as its hex string, an int32 promoted to an int64)
is a change, and a saved run's evidence shows both kinds.
"""

from __future__ import annotations

import datetime as dt
import decimal
import json
import uuid
from typing import Any
from urllib.parse import unquote, urlsplit

import structlog
from bson import json_util
from bson.codec_options import CodecOptions
from bson.decimal128 import Decimal128
from bson.int64 import Int64
from bson.objectid import ObjectId
from bson.binary import UuidRepresentation
from pymongo import MongoClient
from pymongo.database import Database
from pymongo.errors import PyMongoError

from engine.identity import ValueKind, register_value_kind
from engine.observers.datastore import DatastoreObserver, DatastoreObserverError, Snapshot, UnobservableDatasetError

log = structlog.get_logger(__name__)

# Databases MongoDB keeps for itself: never the app's data, never dropped.
SYSTEM_DATABASES = frozenset({"admin", "local", "config"})

# How long one observation waits for the server before failing.
_SERVER_SELECTION_TIMEOUT_MS = 10_000

CODEC_OPTIONS: CodecOptions = CodecOptions(tz_aware=True, uuid_representation=UuidRepresentation.STANDARD)

# Notice codes this observer can raise (see engine.comparator.NOTICE_MESSAGES).
NOTICE_UNOBSERVED_COLLECTION = "unobserved_collection"
NOTICE_UNOBSERVED_DATABASE_WRITTEN = "unobserved_database_written"

# A collection key-field list: every collection is keyed by its _id.
_KEY_FIELDS = ["_id"]


class MongoObserverError(DatastoreObserverError):
    """Raised when a MongoDB collection can't be snapshotted."""


class ObjectIdStr(str):
    """An ObjectId, as the 24-char lowercase hex it prints as, but never equal in kind to that plain string."""

    __slots__ = ()


class UuidStr(str):
    """A BSON UUID (binary subtype 4), as its canonical text form, but never equal in kind to that plain string."""

    __slots__ = ()


register_value_kind(ValueKind(ObjectIdStr, "objectId", lambda v: {"$oid": str.__str__(v)}, identifier=True))
register_value_kind(ValueKind(Int64, "int64", lambda v: {"$numberLong": str(int(v))}))
register_value_kind(ValueKind(UuidStr, "uuid", lambda v: {"$uuid": str.__str__(v)}, identifier=True))


def convert(value: Any) -> Any:
    """One value read from MongoDB, as the comparison sees it (see the module docstring)."""
    if isinstance(value, dict):
        return {key: convert(item) for key, item in value.items()}
    if isinstance(value, list):
        return [convert(item) for item in value]
    # Exact types: bson's Code is a str and its Int64 an int, and neither may
    # pass as the builtin it extends.
    if value is None or type(value) in (bool, str, int, float):
        return value
    if type(value) is Int64:
        return value
    if isinstance(value, ObjectId):
        return ObjectIdStr(str(value))
    if isinstance(value, Decimal128):
        return value.to_decimal()
    if isinstance(value, dt.datetime):
        return value.astimezone(dt.timezone.utc)
    if isinstance(value, uuid.UUID):
        return UuidStr(str(value))
    if isinstance(value, decimal.Decimal):
        return value
    # Binary of another subtype, bytes, Timestamp, Regex, Code, DBRef, MinKey,
    # MaxKey: the relaxed Extended JSON document says what it is.
    return json.loads(json_util.dumps(value, json_options=json_util.RELAXED_JSON_OPTIONS))


def parse_dsn(dsn: str) -> str:
    """The database a mongodb:// or mongodb+srv:// connection string names; it must name one."""
    parts = urlsplit(dsn)
    if parts.scheme not in ("mongodb", "mongodb+srv"):
        raise MongoObserverError(f"expected a mongodb:// or mongodb+srv:// dsn, got scheme {parts.scheme!r}")
    if not parts.netloc:
        raise MongoObserverError("mongodb dsn must name a host: mongodb://host:port/database")
    database = unquote(parts.path.lstrip("/"))
    if not database:
        raise MongoObserverError(
            "mongodb dsn must name the database in its path: mongodb://host:port/database"
        )
    return database


class MongoObserver(DatastoreObserver):
    """Snapshots selected MongoDB collections for a comparison run."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self.database_name = parse_dsn(dsn)

    def _client(self) -> MongoClient:
        return MongoClient(self.dsn, serverSelectionTimeoutMS=_SERVER_SELECTION_TIMEOUT_MS)

    def _database(self, client: MongoClient) -> Database:
        return client.get_database(self.database_name, codec_options=CODEC_OPTIONS)

    def snapshot(self, datasets: list[str]) -> Snapshot:
        """Read every document of the given collections, keyed by collection name.

        A collection that doesn't exist reads as empty, as it does in MongoDB.
        A view or time-series collection named here is refused: it has no
        documents of its own to diff.
        """
        records: dict[str, list[dict[str, Any]]] = {}
        try:
            with self._client() as client:
                db = self._database(client)
                types = _collection_types(db)
                for name in datasets:
                    kind = types.get(name, "collection")
                    if kind != "collection":
                        raise UnobservableDatasetError(
                            f"{name!r} is a {kind}, not a collection: it has no documents of its own to diff; "
                            "remove it from observe_datasets"
                        )
                    records[name] = [convert(document) for document in db[name].find({})]
        except PyMongoError as exc:
            raise MongoObserverError(f"failed to snapshot collections {datasets}: {exc}") from exc

        log.info("snapshot taken", datasets=datasets, record_counts={d: len(r) for d, r in records.items()})
        return Snapshot(datasets=records, key_fields={name: list(_KEY_FIELDS) for name in datasets})

    def list_datasets(self) -> list[str]:
        """Collections of type "collection" in the dsn's database, without system.* ones.

        Views and time-series collections are left out; unobserved() names them.
        """
        try:
            with self._client() as client:
                types = _collection_types(self._database(client))
        except PyMongoError as exc:
            raise MongoObserverError(f"failed to list collections: {exc}") from exc
        return sorted(name for name, kind in types.items() if kind == "collection")

    def key_fields(self, datasets: list[str]) -> dict[str, list[str]]:
        return {name: list(_KEY_FIELDS) for name in datasets}

    def unobserved(self) -> dict[str, list[str]]:
        """What this server holds that a run of the dsn's database does not observe, as notice code -> names.

        unobserved_collection: views and time-series collections in the
        database. unobserved_database_written: every other database that is
        not one of MongoDB's own (a database exists only once something was
        written to it).
        """
        try:
            with self._client() as client:
                types = _collection_types(self._database(client))
                others = sorted(
                    name
                    for name in client.list_database_names()
                    if name not in SYSTEM_DATABASES and name != self.database_name
                )
        except PyMongoError as exc:
            raise MongoObserverError(f"failed to list what the server holds: {exc}") from exc
        notices: dict[str, list[str]] = {}
        unobserved = sorted(f"{name} ({kind})" for name, kind in types.items() if kind != "collection")
        if unobserved:
            notices[NOTICE_UNOBSERVED_COLLECTION] = unobserved
        if others:
            notices[NOTICE_UNOBSERVED_DATABASE_WRITTEN] = others
        return notices


def _collection_types(db: Database) -> dict[str, str]:
    """Each collection in db, other than system.* ones, and its type: collection, view or timeseries."""
    return {
        spec["name"]: spec.get("type", "collection")
        for spec in db.list_collections()
        if not spec["name"].startswith("system.")
    }
