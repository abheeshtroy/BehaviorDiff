"""The SQLite adapter: volumes, reader containers, the app's view of the file, and dsns.

Docker is mocked; every call into the reader goes through run_script, which is
replaced here by a recorder. The reading code itself is tested on real files
in tests/test_observers_sqlite.py.
"""

from __future__ import annotations

import io
import tarfile
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from engine import orchestrator as orch_module
from engine.datastores import sqlite as sqlite_adapter
from engine.datastores.base import DatastoreDsnError, ProvisionContext
from engine.datastores.registry import get_adapter
from engine.datastores.sqlite import SqliteAdapter, SqliteInstance
from engine.errors import OrchestratorError
from engine.manifest import ManifestError, parse_manifest
from engine.observers.sqlite import SqliteLocation, SqliteObserverError
from engine.orchestrator import Orchestrator


class _Reader:
    """Stands in for run_script: records each request, answers as the script would."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.fail: dict[str, str] = {}

    def __call__(self, location: SqliteLocation, request: dict[str, Any]) -> dict[str, Any]:
        self.requests.append((location.container or "", request))
        if request["op"] in self.fail:
            raise SqliteObserverError(self.fail[request["op"]])
        if request["op"] == "probe":
            return {"sqlite_version": "3.49.2", "python_version": "3.12.8"}
        return {}


@pytest.fixture
def reader(monkeypatch: pytest.MonkeyPatch) -> _Reader:
    fake = _Reader()
    monkeypatch.setattr(sqlite_adapter, "run_script", fake)
    monkeypatch.setattr(sqlite_adapter.time, "sleep", lambda *_: None)
    return fake


def _named(name: str) -> MagicMock:
    mock = MagicMock()
    mock.name = name
    mock.status = "running"
    return mock


def _context(client: MagicMock, created: list[Any], image: str = "python:3.12-alpine") -> ProvisionContext:
    return ProvisionContext(
        client=client, network="net", run_id="r1", labels={"behaviordiff": "1"}, image=image,
        register_container=created.append, register_volume=created.append,
    )


def _provisioned(label: str = "base") -> tuple[SqliteInstance, MagicMock, list[Any]]:
    client = MagicMock()
    client.volumes.create.side_effect = lambda name, labels: _named(name)
    client.containers.run.side_effect = lambda image, **kwargs: _named(kwargs["name"])
    created: list[Any] = []
    instance = SqliteAdapter().provision(_context(client, created), label)
    return instance, client, created


class TestProvision:
    def test_one_volume_and_one_reader_per_version_both_registered(self) -> None:
        instance, client, created = _provisioned("target")
        client.volumes.create.assert_called_once_with(name="behaviordiff-r1-sqlite-target", labels={"behaviordiff": "1"})
        (image,), kwargs = client.containers.run.call_args
        assert image == "python:3.12-alpine"
        assert kwargs["command"] == ["sleep", "infinity"]
        assert kwargs["volumes"] == {"behaviordiff-r1-sqlite-target": {"bind": "/data", "mode": "rw"}}
        assert created == [instance.volume, instance.reader]

    def test_base_and_target_get_separate_volumes(self) -> None:
        base, _, _ = _provisioned("base")
        target, _, _ = _provisioned("target")
        adapter = SqliteAdapter()
        assert adapter.app_mounts(base) != adapter.app_mounts(target)
        assert adapter.host_dsn(base) != adapter.host_dsn(target)

    def test_the_app_mounts_the_same_volume_at_data_and_is_told_the_file(self) -> None:
        instance, _, _ = _provisioned()
        adapter = SqliteAdapter()
        assert adapter.app_mounts(instance) == {"behaviordiff-r1-sqlite-base": {"bind": "/data", "mode": "rw"}}
        assert adapter.app_environment(instance) == {
            "DATABASE_URL": "sqlite:////data/app.db",
            "SQLITE_PATH": "/data/app.db",
            "DATABASE_PATH": "/data/app.db",
        }
        assert adapter.host_dsn(instance) == "sqlite+docker://behaviordiff-r1-sqlite-base/data/app.db"


class TestReady:
    def test_it_records_the_readers_sqlite_version(self, reader: _Reader) -> None:
        instance, _, _ = _provisioned()
        SqliteAdapter().wait_ready(instance)
        assert instance.sqlite_version == "3.49.2"
        assert reader.requests == [("behaviordiff-r1-sqlite-base", {"op": "probe"})]

    def test_an_image_without_python3_and_sqlite3_fails_clearly(self, reader: _Reader) -> None:
        reader.fail["probe"] = "the SQLite reader failed (exit 127): python3: not found"
        instance, _, _ = _provisioned()
        with pytest.raises(OrchestratorError, match="must provide python3 with the sqlite3 module"):
            SqliteAdapter().wait_ready(instance)

    def test_a_reader_that_stops_fails_with_its_logs(self, reader: _Reader) -> None:
        instance, _, _ = _provisioned()
        instance.reader.status = "exited"
        instance.reader.logs.return_value = b"sleep: invalid number 'infinity'"
        with pytest.raises(OrchestratorError, match="(?s)stopped.*sleep infinity.*invalid number"):
            SqliteAdapter().wait_ready(instance)


class TestSeedAndReset:
    def test_seed_copies_the_script_into_the_reader_and_runs_it_there(self, reader: _Reader, tmp_path: Path) -> None:
        instance, _, _ = _provisioned()
        seed = tmp_path / "seed.sql"
        seed.write_text("CREATE TABLE t (id INTEGER PRIMARY KEY);")
        SqliteAdapter().seed(instance, seed)

        directory, data = instance.reader.put_archive.call_args.args
        assert directory == "/tmp"
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            member = tar.getmember("behaviordiff-seed.sql")
            assert tar.extractfile(member).read() == seed.read_bytes()  # type: ignore[union-attr]
        assert reader.requests == [("behaviordiff-r1-sqlite-base", {"op": "seed", "script": "/tmp/behaviordiff-seed.sql"})]

    def test_a_seed_error_carries_sqlites_message(self, reader: _Reader, tmp_path: Path) -> None:
        reader.fail["seed"] = "SQLite: near \"CREAT\": syntax error"
        instance, _, _ = _provisioned()
        seed = tmp_path / "seed.sql"
        seed.write_text("CREAT TABLE t;")
        with pytest.raises(OrchestratorError, match=r'seed .*seed.sql failed for base: SQLite: near "CREAT"'):
            SqliteAdapter().seed(instance, seed)

    def test_reset_runs_in_the_reader(self, reader: _Reader) -> None:
        instance, _, _ = _provisioned()
        SqliteAdapter().reset(instance)
        assert reader.requests == [("behaviordiff-r1-sqlite-base", {"op": "reset"})]


class TestDsn:
    def test_attach_mode_takes_an_absolute_host_path(self) -> None:
        get_adapter("sqlite").validate_dsn("sqlite:////Users/me/app.db")

    def test_the_docker_form_is_for_orchestrated_runs_only(self) -> None:
        with pytest.raises(DatastoreDsnError, match="for the engine's own orchestrated runs"):
            get_adapter("sqlite").validate_dsn("sqlite+docker://reader/data/app.db")

    @pytest.mark.parametrize("dsn", ["sqlite:///app.db", "postgresql://u:p@h/db"])
    def test_anything_else_is_refused(self, dsn: str) -> None:
        with pytest.raises(DatastoreDsnError, match="database.type is 'sqlite'"):
            get_adapter("sqlite").validate_dsn(dsn)

    def test_it_runs_only_a_database_of_the_default_name(self) -> None:
        with pytest.raises(ManifestError, match="does not support database.name"):
            parse_manifest(
                {
                    "app": {"name": "a", "start": "s", "port": 1, "healthcheck": "/h"},
                    "database": {"type": "sqlite", "seed": "seed.sql", "name": "tasks"},
                    "compare": {"base_ref": "a", "target_ref": "b"},
                    "workflows": [{"name": "w", "steps": [{"method": "GET", "path": "/"}]}],
                }
            )


class TestOrchestratedReset:
    """Orchestrator.reset stops both apps before any SQLite reset or reseed, and starts them after."""

    def test_reset_never_runs_while_an_app_container_is_running(
        self, reader: _Reader, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(orch_module.subprocess, "run", MagicMock(return_value=MagicMock(returncode=0)))
        monkeypatch.setattr(orch_module.httpx, "get", MagicMock(return_value=MagicMock(status_code=200)))
        monkeypatch.setattr(orch_module.time, "sleep", lambda *_: None)
        (tmp_path / "seed.sql").write_text("CREATE TABLE t (id INTEGER PRIMARY KEY);")
        manifest = parse_manifest(
            {
                "app": {"name": "app", "start": "serve", "port": 8000, "healthcheck": "/health"},
                "database": {"type": "sqlite", "seed": "seed.sql"},
                "compare": {"base_ref": "main", "target_ref": "feature", "repo": "."},
                "workflows": [{"name": "smoke", "steps": [{"method": "GET", "path": "/health"}]}],
            }
        )

        apps: list[MagicMock] = []

        def app(name: str) -> MagicMock:
            container = _named(name)
            container.ports = {"8000/tcp": [{"HostPort": str(18000 + len(apps))}]}
            container.stop.side_effect = lambda **_: setattr(container, "status", "exited")
            container.start.side_effect = lambda: setattr(container, "status", "running")
            apps.append(container)
            return container

        client = MagicMock()
        client.networks.create.return_value = _named("net")
        client.images.build.return_value = (MagicMock(), iter([]))
        client.volumes.create.side_effect = lambda name, labels: _named(name)
        client.containers.run.side_effect = lambda image, **kwargs: (
            _named(kwargs["name"]) if image == "python:3.12-alpine" else app(kwargs["name"])
        )

        orch = Orchestrator(manifest, docker_client=client)
        orch.start()
        assert [a.status for a in apps] == ["running", "running"]
        reader.requests.clear()

        running_during: list[tuple[str, list[str]]] = []
        record = reader.__call__

        def watching(location: SqliteLocation, request: dict[str, Any]) -> dict[str, Any]:
            running_during.append((request["op"], [a.name for a in apps if a.status == "running"]))
            return record(location, request)

        monkeypatch.setattr(sqlite_adapter, "run_script", watching)
        orch.reset()

        assert [op for op, _ in running_during] == ["reset", "seed", "reset", "seed"]
        assert all(running == [] for _, running in running_during)
        assert [a.status for a in apps] == ["running", "running"]
