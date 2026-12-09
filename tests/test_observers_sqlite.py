"""The SQLite observer and the script it runs, on real database files on this host.

Attach mode reads a host file in this process with the same script an
orchestrated run sends to the reader container, so these tests cover the
reading code itself: storage classes, JSON columns, keys, views, the WAL file.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from engine import comparator
from engine.identity import kind_of, tagged_value
from engine.observers import sqlite as sqlite_observer
from engine.observers import sqlite_script
from engine.observers.datastore import DatastoreObserver, UnobservableDatasetError
from engine.observers.sqlite import (
    BlobBytes,
    SqliteLocation,
    SqliteObserver,
    SqliteObserverError,
    parse_dsn,
    run_script,
)


def _database(tmp_path: Path, script: str) -> str:
    path = tmp_path / "app.db"
    conn = sqlite3.connect(path)
    conn.executescript(script)
    conn.close()
    return f"sqlite:///{path}"


TASKS = """
CREATE TABLE tasks (id TEXT PRIMARY KEY, priority, labels JSON, note TEXT, data BLOB, score REAL);
INSERT INTO tasks VALUES ('a', 2, '{"tags": ["x"], "n": 1}', '{"not": "parsed"}', x'00ff', 1.5);
INSERT INTO tasks VALUES ('b', '2', NULL, NULL, NULL, NULL);
"""


class TestDsn:
    def test_a_docker_dsn_names_the_reader_and_the_path_in_it(self) -> None:
        assert parse_dsn("sqlite+docker://reader-1/data/app.db") == SqliteLocation("/data/app.db", "reader-1")

    def test_a_host_dsn_names_an_absolute_path(self) -> None:
        assert parse_dsn("sqlite:////Users/me/app.db") == SqliteLocation("/Users/me/app.db")

    @pytest.mark.parametrize(
        ("dsn", "message"),
        [
            ("sqlite:///app.db", "absolute path"),
            ("sqlite+docker://reader", "names a container and a path"),
            ("postgresql://u:p@h/db", "expected a sqlite"),
        ],
    )
    def test_anything_else_is_refused(self, dsn: str, message: str) -> None:
        with pytest.raises(SqliteObserverError, match=message):
            parse_dsn(dsn)


class TestValues:
    def test_each_value_keeps_its_storage_class_not_the_declared_type(self, tmp_path: Path) -> None:
        snapshot = SqliteObserver(_database(tmp_path, TASKS)).snapshot(["tasks"])
        a, b = sorted(snapshot.datasets["tasks"], key=lambda r: r["id"])
        # priority is declared without a type: 2 and "2" are stored as given.
        assert type(a["priority"]) is int and a["priority"] == 2
        assert type(b["priority"]) is str and b["priority"] == "2"
        assert type(a["score"]) is float
        assert a["data"] == b"\x00\xff" and isinstance(a["data"], BlobBytes)
        assert b["labels"] is None and b["data"] is None

    def test_a_blob_has_its_own_kind_and_saves_as_base64(self) -> None:
        assert kind_of(BlobBytes(b"\x00")) == "blob"
        assert tagged_value({"data": BlobBytes(b"\x00\xff")}) == {"data": {"$base64": "AP8="}}

    def test_a_json_column_is_parsed_and_text_elsewhere_is_not(self, tmp_path: Path) -> None:
        snapshot = SqliteObserver(_database(tmp_path, TASKS)).snapshot(["tasks"])
        a = next(r for r in snapshot.datasets["tasks"] if r["id"] == "a")
        assert a["labels"] == {"tags": ["x"], "n": 1}
        assert a["note"] == '{"not": "parsed"}'

    def test_the_json_type_is_matched_without_regard_to_case(self, tmp_path: Path) -> None:
        dsn = _database(tmp_path, "CREATE TABLE t (id INTEGER PRIMARY KEY, j json); INSERT INTO t VALUES (1, '[1]');")
        assert SqliteObserver(dsn).snapshot(["t"]).datasets["t"] == [{"id": 1, "j": [1]}]

    def test_reserialized_json_reads_the_same(self, tmp_path: Path) -> None:
        loose = _database(tmp_path, """CREATE TABLE t (id INTEGER PRIMARY KEY, j JSON);
            INSERT INTO t VALUES (1, '{"b": 1, "a": [1, 2]}');""")
        compact_dir = tmp_path / "compact"
        compact_dir.mkdir()
        compact = _database(compact_dir, """CREATE TABLE t (id INTEGER PRIMARY KEY, j JSON);
            INSERT INTO t VALUES (1, '{"a":[1,2],"b":1}');""")
        before = SqliteObserver(loose).snapshot(["t"])
        after = SqliteObserver(compact).snapshot(["t"])
        assert DatastoreObserver.diff(before, after).datasets["t"].modified == []

    def test_text_in_a_json_column_that_does_not_parse_stays_a_string_with_a_notice(self, tmp_path: Path) -> None:
        dsn = _database(tmp_path, """CREATE TABLE t (id TEXT PRIMARY KEY, j JSON);
            INSERT INTO t VALUES ('k1', '{broken'), ('k2', 'NaN'), ('k3', '{"ok": true}');""")
        observer = SqliteObserver(dsn)
        records = {r["id"]: r["j"] for r in observer.snapshot(["t"]).datasets["t"]}
        assert records == {"k1": "{broken", "k2": "NaN", "k3": {"ok": True}}
        assert observer.unobserved() == {"json_unparsed": ["t.j [id='k1']", "t.j [id='k2']"]}


class TestTables:
    def test_the_key_is_the_declared_primary_key_in_key_order(self, tmp_path: Path) -> None:
        dsn = _database(tmp_path, """
            CREATE TABLE pairs (b TEXT, a TEXT, v, PRIMARY KEY (a, b));
            CREATE TABLE rowid_alias (id INTEGER PRIMARY KEY, v);
            CREATE TABLE no_key (v);""")
        observer = SqliteObserver(dsn)
        assert observer.key_fields(["pairs", "rowid_alias", "no_key", "missing"]) == {
            "pairs": ["a", "b"], "rowid_alias": ["id"], "no_key": [], "missing": [],
        }

    def test_discovery_lists_tables_but_skips_one_without_a_primary_key(self, tmp_path: Path) -> None:
        dsn = _database(tmp_path, """
            CREATE TABLE keyed (id INTEGER PRIMARY KEY);
            CREATE TABLE no_key (v);
            CREATE VIEW keyed_view AS SELECT * FROM keyed;
            CREATE TABLE auto (id INTEGER PRIMARY KEY AUTOINCREMENT);""")
        observer = SqliteObserver(dsn)
        # sqlite_sequence (AUTOINCREMENT's own table) is SQLite's, never listed.
        assert observer.list_datasets() == ["auto", "keyed", "no_key"]
        assert observer.discover_datasets() == ["auto", "keyed"]

    def test_a_named_table_without_a_primary_key_is_an_error_naming_it(self, tmp_path: Path) -> None:
        dsn = _database(tmp_path, "CREATE TABLE audit_log (v); INSERT INTO audit_log VALUES (1);")
        with pytest.raises(UnobservableDatasetError, match=r"table 'audit_log' has no declared primary key.*rowid"):
            SqliteObserver(dsn).snapshot(["audit_log"])

    def test_a_named_view_or_missing_table_is_an_error(self, tmp_path: Path) -> None:
        dsn = _database(tmp_path, "CREATE TABLE t (id INTEGER PRIMARY KEY); CREATE VIEW v AS SELECT * FROM t;")
        with pytest.raises(UnobservableDatasetError, match="'v': a view"):
            SqliteObserver(dsn).snapshot(["v"])
        with pytest.raises(UnobservableDatasetError, match="'nope': no such table"):
            SqliteObserver(dsn).snapshot(["nope"])

    def test_views_get_the_unobserved_notice(self, tmp_path: Path) -> None:
        dsn = _database(tmp_path, "CREATE TABLE t (id INTEGER PRIMARY KEY); CREATE VIEW v AS SELECT * FROM t;")
        assert SqliteObserver(dsn).unobserved() == {"unobserved_view": ["v"]}

    def test_a_missing_file_is_an_error_not_an_empty_database(self, tmp_path: Path) -> None:
        with pytest.raises(SqliteObserverError, match="no database file"):
            SqliteObserver(f"sqlite:///{tmp_path}/missing.db").list_datasets()
        assert not (tmp_path / "missing.db").exists()


class TestWal:
    def test_a_snapshot_sees_rows_a_wal_mode_writer_has_not_checkpointed(self, tmp_path: Path) -> None:
        path = tmp_path / "app.db"
        writer = sqlite3.connect(path)
        try:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
            writer.execute("INSERT INTO t VALUES (1)")
            writer.commit()
            assert (tmp_path / "app.db-wal").exists()
            snapshot = SqliteObserver(f"sqlite:///{path}").snapshot(["t"])
        finally:
            writer.close()
        assert snapshot.datasets["t"] == [{"id": 1}]


class TestScript:
    def test_seed_and_reset_leave_exactly_the_seed(self, tmp_path: Path) -> None:
        location = SqliteLocation(str(tmp_path / "app.db"))
        seed = tmp_path / "seed.sql"
        seed.write_text("CREATE TABLE t (id INTEGER PRIMARY KEY); INSERT INTO t VALUES (1);")
        run_script(location, {"op": "seed", "script": str(seed)})
        conn = sqlite3.connect(location.path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("INSERT INTO t VALUES (2)")
        conn.commit()
        conn.close()
        (tmp_path / "app.db-shm").write_bytes(b"")
        (tmp_path / "app.db-wal").write_bytes(b"")

        run_script(location, {"op": "reset"})
        assert sorted(p.name for p in tmp_path.iterdir()) == ["seed.sql"]
        run_script(location, {"op": "seed", "script": str(seed)})
        snapshot = SqliteObserver(f"sqlite:///{location.path}").snapshot(["t"])
        assert snapshot.datasets["t"] == [{"id": 1}]

    def test_a_seed_error_carries_sqlites_message(self, tmp_path: Path) -> None:
        seed = tmp_path / "seed.sql"
        seed.write_text("CREATE TABLE t (id INTEGER PRIMARY KEY); INSERT INTO nope VALUES (1);")
        with pytest.raises(SqliteObserverError, match="SQLite: no such table: nope"):
            run_script(SqliteLocation(str(tmp_path / "app.db")), {"op": "seed", "script": str(seed)})

    def test_seeding_over_an_existing_file_is_refused(self, tmp_path: Path) -> None:
        dsn = _database(tmp_path, "CREATE TABLE t (id INTEGER PRIMARY KEY);")
        seed = tmp_path / "seed.sql"
        seed.write_text("SELECT 1;")
        with pytest.raises(SqliteObserverError, match="already exists"):
            run_script(parse_dsn(dsn), {"op": "seed", "script": str(seed)})

    def test_the_script_runs_standalone_and_answers_in_json(self, tmp_path: Path) -> None:
        dsn = _database(tmp_path, TASKS)
        request = json.dumps({"op": "read", "path": parse_dsn(dsn).path, "tables": ["tasks"]})
        # -I: isolated, as in the reader container: nothing from the engine is importable.
        done = subprocess.run(
            [sys.executable, "-I", "-c", sqlite_observer.SCRIPT_SOURCE, request], capture_output=True, text=True
        )
        assert done.returncode == 0, done.stdout + done.stderr
        rows = json.loads(done.stdout)["result"]["rows"]["tasks"]
        a = next(row for row in rows["rows"] if row[0] == ["text", "a"])
        assert dict(zip(rows["columns"], a))["priority"] == ["integer", 2]
        assert dict(zip(rows["columns"], a))["data"] == ["blob", "AP8="]

    def test_a_failing_request_exits_1_with_its_error(self) -> None:
        done = subprocess.run(
            [sys.executable, "-I", "-c", sqlite_observer.SCRIPT_SOURCE, json.dumps({"op": "read", "path": "/nope"})],
            capture_output=True, text=True,
        )
        assert done.returncode == 1
        assert json.loads(done.stdout) == {"error": "no database file at /nope"}

    def test_the_script_uses_the_standard_library_only(self) -> None:
        imports = {
            line.split()[1].split(".")[0]
            for line in Path(sqlite_script.__file__).read_text().splitlines()
            if line.startswith(("import ", "from "))
        }
        assert imports <= {"base64", "json", "os", "sqlite3", "sys", "urllib"}


class TestDocker:
    """The docker form goes through the Docker SDK's exec_run, never a docker CLI."""

    def _container(self, monkeypatch: pytest.MonkeyPatch, exit_code: int, stdout: bytes, stderr: bytes = b"") -> MagicMock:
        container = MagicMock()
        container.exec_run.return_value = (exit_code, (stdout, stderr))
        client = MagicMock()
        client.containers.get.return_value = container
        monkeypatch.setattr(sqlite_observer, "_docker_client", lambda: client)
        return container

    def test_it_runs_the_script_with_python3_in_the_reader(self, monkeypatch: pytest.MonkeyPatch) -> None:
        container = self._container(monkeypatch, 0, b'{"result": {"sqlite_version": "3.49.2"}}')
        assert SqliteObserver("sqlite+docker://reader/data/app.db").sqlite_version() == "3.49.2"
        command = container.exec_run.call_args.args[0]
        assert command[:3] == ["python3", "-c", sqlite_observer.SCRIPT_SOURCE]
        assert json.loads(command[3]) == {"op": "probe", "path": "/data/app.db"}

    def test_the_scripts_error_is_raised(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._container(monkeypatch, 1, b'{"error": "SQLite: no such table: nope"}')
        with pytest.raises(SqliteObserverError, match="no such table: nope"):
            SqliteObserver("sqlite+docker://reader/data/app.db").list_datasets()

    def test_an_image_without_python3_fails_clearly(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._container(monkeypatch, 127, b'OCI runtime exec failed: exec: "python3": executable file not found')
        with pytest.raises(SqliteObserverError, match=r"reader in 'reader' failed \(exit 127\).*python3"):
            SqliteObserver("sqlite+docker://reader/data/app.db").sqlite_version()


def test_the_observers_notice_codes_are_the_comparators() -> None:
    assert sqlite_observer.NOTICE_UNOBSERVED_VIEW == comparator.NOTICE_UNOBSERVED_VIEW
    assert sqlite_observer.NOTICE_JSON_UNPARSED == comparator.NOTICE_JSON_UNPARSED
