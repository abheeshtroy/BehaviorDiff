"""Everything the engine does to a SQLite database file, as one stdlib-only script.

A SQLite database is a file its app opens itself, with no server in between.
In an orchestrated run the file lives in a Docker volume, and every read or
write the engine makes happens inside Docker, in the version's reader
container: this module's source is sent there and run as

    python3 -c <this file> '<request as JSON>'

and it prints one JSON object on stdout: {"result": ...}, or {"error": "..."}
with exit status 1. In attach mode the engine calls handle() on a host file
directly, so both ways run the same code.

It must stay runnable on any python3 that has the sqlite3 module: the standard
library only, and nothing from the engine.

Requests (each names the database file as "path"):

    {"op": "probe"}                         the reader's SQLite and Python versions
    {"op": "seed", "script": "<file>"}      run a SQL script on a new database file
    {"op": "reset"}                         delete the database file and its -wal, -shm, -journal
    {"op": "read", "tables": [...]}         the schema, and every row of the named tables

A read works on a copy taken with the backup API, so it is consistent even
while the app is writing, and it sees what a WAL-mode app has committed but
not yet checkpointed. The source is opened read-only. Every value is tagged
with the storage class SQLite holds it in, never the column's declared type:
["integer", 2], ["real", 2.5], ["text", "2"], ["blob", "<base64>"],
["null", null].
"""

import base64
import json
import os
import sqlite3
import sys
from urllib.parse import quote

# Besides the database file itself: what SQLite may keep beside it.
_SIDE_FILES = ("-wal", "-shm", "-journal")


class ScriptError(Exception):
    """A request that could not be carried out; its message is the whole explanation."""


def _quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _tag(value: object) -> list:
    # Exact types: the sqlite3 module returns each value as its storage class.
    if value is None:
        return ["null", None]
    if type(value) is int:
        return ["integer", value]
    if type(value) is float:
        return ["real", value]
    if type(value) is str:
        return ["text", value]
    if type(value) is bytes:
        return ["blob", base64.b64encode(value).decode("ascii")]
    raise ScriptError("unexpected value of type %s from sqlite3" % type(value).__name__)


def _probe(request: dict) -> dict:
    return {"sqlite_version": sqlite3.sqlite_version, "python_version": sys.version.split()[0]}


def _seed(request: dict) -> dict:
    path = request["path"]
    if os.path.exists(path):
        raise ScriptError("%s already exists: the database is seeded only into a new file" % path)
    with open(request["script"], encoding="utf-8") as handle:
        script = handle.read()
    conn = sqlite3.connect(path)
    try:
        conn.executescript(script)
        conn.commit()
    except sqlite3.Error as exc:
        raise ScriptError("SQLite: %s" % exc)
    finally:
        conn.close()
    return {"path": path}


def _reset(request: dict) -> dict:
    path = request["path"]
    removed = []
    for candidate in [path] + [path + suffix for suffix in _SIDE_FILES]:
        if os.path.exists(candidate):
            os.remove(candidate)
            removed.append(candidate)
    return {"removed": removed}


def _consistent_copy(path: str) -> sqlite3.Connection:
    """An in-memory copy of the database at path, taken with the backup API from a read-only connection."""
    if not os.path.isfile(path):
        raise ScriptError("no database file at %s" % path)
    source = sqlite3.connect("file:%s?mode=ro" % quote(path), uri=True)
    copy = sqlite3.connect(":memory:")
    try:
        source.backup(copy)
    finally:
        source.close()
    return copy


def _read(request: dict) -> dict:
    try:
        copy = _consistent_copy(request["path"])
    except sqlite3.Error as exc:
        raise ScriptError("SQLite: cannot read %s: %s" % (request["path"], exc))
    try:
        objects = {}
        for name, kind in copy.execute(
            "SELECT name, type FROM sqlite_master WHERE type IN ('table', 'view') "
            "AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' ORDER BY name"
        ):
            objects[name] = kind
        tables = {}
        for name in sorted(n for n, kind in objects.items() if kind == "table"):
            columns = [
                {"name": column, "type": declared or "", "pk": pk}
                for _, column, declared, _, _, pk in copy.execute("SELECT * FROM pragma_table_info(?)", (name,))
            ]
            tables[name] = {"columns": columns}
        rows = {}
        for name in request.get("tables", []):
            if objects.get(name) != "table":
                found = "a view" if name in objects else "no such table"
                raise ScriptError("%r: %s in %s" % (name, found, request["path"]))
            cursor = copy.execute("SELECT * FROM %s" % _quote_identifier(name))
            names = [description[0] for description in cursor.description]
            rows[name] = {"columns": names, "rows": [[_tag(value) for value in row] for row in cursor]}
    except sqlite3.Error as exc:
        raise ScriptError("SQLite: cannot read %s: %s" % (request["path"], exc))
    finally:
        copy.close()
    return {
        "sqlite_version": sqlite3.sqlite_version,
        "views": sorted(n for n, kind in objects.items() if kind == "view"),
        "tables": tables,
        "rows": rows,
    }


_OPS = {"probe": _probe, "seed": _seed, "reset": _reset, "read": _read}


def handle(request: dict) -> dict:
    """Carry out one request; raises ScriptError with the reason if it can't be."""
    op = request.get("op")
    if op not in _OPS:
        raise ScriptError("unknown op %r" % (op,))
    return _OPS[op](request)


def main(argv: list) -> int:
    try:
        if len(argv) != 2:
            raise ScriptError("expected one argument, the request as JSON")
        result = handle(json.loads(argv[1]))
    except ScriptError as exc:
        sys.stdout.write(json.dumps({"error": str(exc)}))
        return 1
    except (OSError, ValueError, KeyError) as exc:
        sys.stdout.write(json.dumps({"error": "%s: %s" % (type(exc).__name__, exc)}))
        return 1
    sys.stdout.write(json.dumps({"result": result}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
