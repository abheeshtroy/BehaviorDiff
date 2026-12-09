"""SQLite observer: snapshots selected tables of a SQLite database file.

The SQLite half of the datastore seam. Tables are the seam's datasets, rows
its records, and the declared primary key columns its key fields. Diffing is
shared with every other datastore and lives in engine.observers.datastore.

There is no server to connect to: the database is a file. Every read runs
engine.observers.sqlite_script, which copies the database with the backup API
and returns each value tagged with its storage class. Where it runs depends on
the dsn:

    sqlite+docker://<container>/data/app.db   inside that container, through the
                                              Docker SDK (orchestrated runs: the
                                              file lives in a Docker volume)
    sqlite:////absolute/path/app.db           in this process, on a host file
                                              (attach mode)

The file of an orchestrated run is never read from the host. Sharing it through
a bind mount would put Docker Desktop's file sharing between SQLite and the
file, which breaks SQLite's locking, and a WAL-mode database needs shared
memory that cannot cross it.

Values are compared by the storage class SQLite holds them in, not by the
column's declared type: a column declared without a type stores 2 and "2" as
different values, and a change from one to the other is a change. Tags decode
to int (integer), float (real), str (text), BlobBytes (blob) and None (null).

A column whose declared type is JSON (any case) has its text values parsed, so
its records compare field by field, as Postgres JSONB does: a noisy field
inside the JSON is set aside alone, and a re-serialization (key order,
spacing) is no change. Text that does not parse stays a string, and the run
gets a notice naming the table, column and key. Text in any other column is
never parsed.

A table without a declared primary key is not keyed: its rowids can be
reassigned (VACUUM renumbers them), so a rowid never identifies a row across
snapshots.
"""

from __future__ import annotations

import base64
import functools
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import docker
import structlog
from docker.errors import DockerException, NotFound

from engine.identity import ValueKind, register_value_kind
from engine.observers import sqlite_script
from engine.observers.datastore import DatastoreObserver, DatastoreObserverError, Snapshot, UnobservableDatasetError

log = structlog.get_logger(__name__)

DOCKER_SCHEME = "sqlite+docker://"
HOST_SCHEME = "sqlite:///"

# Notice codes this observer can raise (see engine.comparator.NOTICE_MESSAGES).
NOTICE_UNOBSERVED_VIEW = "unobserved_view"
NOTICE_JSON_UNPARSED = "json_unparsed"

# The source run inside the reader container.
SCRIPT_SOURCE = Path(sqlite_script.__file__).read_text(encoding="utf-8")


class SqliteObserverError(DatastoreObserverError):
    """Raised when a SQLite database can't be read."""


class BlobBytes(bytes):
    """A SQLite blob. Its own kind, so a saved run shows it as base64 rather than as text."""

    __slots__ = ()


register_value_kind(ValueKind(BlobBytes, "blob", lambda v: {"$base64": base64.b64encode(v).decode("ascii")}))


@dataclass(frozen=True)
class SqliteLocation:
    """Where a dsn's database file is: a path inside a container, or on this host when container is None."""

    path: str
    container: str | None = None


def parse_dsn(dsn: str) -> SqliteLocation:
    """sqlite+docker://<container>/<absolute path>, or sqlite:///<absolute host path>."""
    if dsn.startswith(DOCKER_SCHEME):
        container, _, path = dsn[len(DOCKER_SCHEME):].partition("/")
        if not container or not path:
            raise SqliteObserverError(
                f"a sqlite+docker dsn names a container and a path in it: sqlite+docker://<container>/data/app.db "
                f"(got {dsn!r})"
            )
        return SqliteLocation(path="/" + path, container=container)
    if dsn.startswith(HOST_SCHEME):
        path = dsn[len(HOST_SCHEME):]
        if not path.startswith("/"):
            raise SqliteObserverError(
                f"a sqlite dsn names an absolute path, as sqlite:////absolute/path/app.db (got {dsn!r})"
            )
        return SqliteLocation(path=path)
    raise SqliteObserverError(f"expected a sqlite:////absolute/path dsn, got {dsn!r}")


@functools.lru_cache(maxsize=1)
def _docker_client() -> docker.DockerClient:
    return docker.from_env()


def run_script(location: SqliteLocation, request: dict[str, Any]) -> dict[str, Any]:
    """Carry out one sqlite_script request where location's file is; raises SqliteObserverError on failure."""
    request = {**request, "path": location.path}
    if location.container is None:
        try:
            return sqlite_script.handle(request)
        except (sqlite_script.ScriptError, OSError) as exc:
            raise SqliteObserverError(str(exc)) from exc

    try:
        container = _docker_client().containers.get(location.container)
        exit_code, (stdout, stderr) = container.exec_run(
            ["python3", "-c", SCRIPT_SOURCE, json.dumps(request)], demux=True
        )
    except NotFound as exc:
        raise SqliteObserverError(f"SQLite reader container {location.container!r} not found") from exc
    except DockerException as exc:
        raise SqliteObserverError(f"could not run the SQLite reader in {location.container!r}: {exc}") from exc

    out = (stdout or b"").decode("utf-8", "replace")
    err = (stderr or b"").decode("utf-8", "replace").strip()
    try:
        reply = json.loads(out)
    except ValueError:
        reply = None
    if not isinstance(reply, dict) or exit_code not in (0, 1):
        detail = (out.strip() + ("\n" + err if err else "")).strip() or "no output"
        raise SqliteObserverError(
            f"the SQLite reader in {location.container!r} failed (exit {exit_code}): {detail}"
        )
    if "error" in reply:
        raise SqliteObserverError(str(reply["error"]))
    return reply["result"]


def decode(tagged: list[Any]) -> Any:
    """One ["<storage class>", payload] pair as the comparison sees it."""
    storage_class, payload = tagged
    if storage_class == "null":
        return None
    if storage_class == "integer":
        return int(payload)
    if storage_class == "real":
        return float(payload)
    if storage_class == "text":
        return str(payload)
    if storage_class == "blob":
        return BlobBytes(base64.b64decode(payload))
    raise SqliteObserverError(f"unknown SQLite storage class {storage_class!r}")


def _reject_constant(name: str) -> Any:
    # SQLite's own JSON functions refuse NaN and Infinity; so does this.
    raise ValueError(f"{name} is not JSON")


def parse_json(text: str) -> tuple[bool, Any]:
    """(True, value) if text is JSON, else (False, text)."""
    try:
        return True, json.loads(text, parse_constant=_reject_constant)
    except ValueError:
        return False, text


def is_json_column(declared_type: str) -> bool:
    return declared_type.strip().upper() == "JSON"


class SqliteObserver(DatastoreObserver):
    """Snapshots selected tables of one SQLite database file."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self.location = parse_dsn(dsn)

    def _read(self, tables: list[str]) -> dict[str, Any]:
        return run_script(self.location, {"op": "read", "tables": list(tables)})

    def snapshot(self, datasets: list[str]) -> Snapshot:
        """Read every row of the given tables, keyed by table name.

        Raises UnobservableDatasetError for a table that doesn't exist, is a
        view, or has no declared primary key.
        """
        data = self._read(datasets)
        key_fields: dict[str, list[str]] = {}
        records: dict[str, list[dict[str, Any]]] = {}
        for table in datasets:
            if table not in data["tables"]:
                found = "a view, not a table: it has no rows of its own to diff" if table in data["views"] \
                    else "no such table in the database; check the name"
                raise UnobservableDatasetError(f"{table!r}: {found}. Remove or fix it in observe_datasets")
            keys = _key_fields(data["tables"][table])
            if not keys:
                raise UnobservableDatasetError(
                    f"table {table!r} has no declared primary key, so its rows can't be told apart across "
                    "snapshots: SQLite's rowid is never used as a key, since it can be reassigned (VACUUM "
                    f"renumbers rows). Declare a PRIMARY KEY on {table!r}, or remove it from observe_datasets"
                )
            key_fields[table] = keys
            records[table], unparsed = _records(data["tables"][table], data["rows"][table], keys)
            if unparsed:
                log.warning("JSON column values that do not parse are compared as text", table=table,
                            values=[f"{column} {key}" for column, key in unparsed])
        log.info("snapshot taken", datasets=datasets, record_counts={d: len(r) for d, r in records.items()})
        return Snapshot(datasets=records, key_fields=key_fields)

    def list_datasets(self) -> list[str]:
        """Every table that is not one of SQLite's own (sqlite_*); views are left out (unobserved() names them)."""
        return sorted(self._read([])["tables"])

    def key_fields(self, datasets: list[str]) -> dict[str, list[str]]:
        tables = self._read([])["tables"]
        return {name: _key_fields(tables[name]) if name in tables else [] for name in datasets}

    def sqlite_version(self) -> str:
        return str(run_script(self.location, {"op": "probe"})["sqlite_version"])

    def unobserved(self) -> dict[str, list[str]]:
        """What the database holds that a run does not observe as it is, as notice code -> names.

        unobserved_view: its views. json_unparsed: each value in a JSON column
        of a keyed table that is not JSON, as "table.column [key]"; it is
        compared as text.
        """
        schema = self._read([])
        notices: dict[str, list[str]] = {}
        if schema["views"]:
            notices[NOTICE_UNOBSERVED_VIEW] = list(schema["views"])
        with_json = sorted(
            name for name, table in schema["tables"].items()
            if _key_fields(table) and any(is_json_column(column["type"]) for column in table["columns"])
        )
        unparsed: list[str] = []
        if with_json:
            data = self._read(with_json)
            for name in with_json:
                _, bad = _records(data["tables"][name], data["rows"][name], _key_fields(data["tables"][name]))
                unparsed.extend(f"{name}.{column} {key}" for column, key in bad)
        if unparsed:
            notices[NOTICE_JSON_UNPARSED] = unparsed
        return notices


def _key_fields(table: dict[str, Any]) -> list[str]:
    """The declared primary key columns, in key order; [] when there is none (never the rowid)."""
    return [column["name"] for column in sorted(table["columns"], key=lambda c: c["pk"]) if column["pk"] > 0]


def _records(
    table: dict[str, Any], rows: dict[str, Any], keys: list[str]
) -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
    """Decoded records, and (column, "[key=value, ...]") for each JSON column value that did not parse."""
    json_columns = {column["name"] for column in table["columns"] if is_json_column(column["type"])}
    records: list[dict[str, Any]] = []
    unparsed: list[tuple[str, str]] = []
    for row in rows["rows"]:
        record = {name: decode(value) for name, value in zip(rows["columns"], row)}
        for column in json_columns & record.keys():
            if type(record[column]) is str:
                parsed, record[column] = parse_json(record[column])
                if not parsed:
                    key = ", ".join(f"{field}={record.get(field)!r}" for field in keys)
                    unparsed.append((column, f"[{key}]"))
        records.append(record)
    return records, unparsed
