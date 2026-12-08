"""Unit tests for the orchestrator, mocking the Docker SDK, subprocess, psycopg,
and httpx so no Docker daemon or real network access is required.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import docker.errors
import psycopg
import pytest
import yaml

from engine import orchestrator as orch_module
from engine.datastores import mysql as mysql_adapter
from engine.datastores import postgres as pg_adapter
from engine.manifest import Manifest, load_manifest, parse_manifest
from engine.observers.proxy import ProxyObserverError
from engine.orchestrator import Orchestrator, OrchestratorError, RunHandles


def _manifest_dict(with_database: bool = True) -> dict[str, Any]:
    data: dict[str, Any] = {
        "app": {
            "name": "my-app",
            "start": "uvicorn app.main:app --host 0.0.0.0 --port 8000",
            "port": 8000,
            "healthcheck": "/health",
        },
        "compare": {"base_ref": "main", "target_ref": "feature-branch", "repo": "."},
        "workflows": [
            {"name": "smoke", "steps": [{"method": "GET", "path": "/health"}]},
        ],
    }
    if with_database:
        data["database"] = {
            "type": "postgres",
            "seed": "seed.sql",
            "observe_datasets": ["orders"],
        }
    return data


def _manifest(with_database: bool = True) -> Manifest:
    return parse_manifest(_manifest_dict(with_database))


def _make_container(name: str, container_port: int, host_port: int, status: str = "running") -> MagicMock:
    container = MagicMock()
    container.name = name
    container.status = status
    container.ports = {f"{container_port}/tcp": [{"HostPort": str(host_port)}]}
    container.logs.return_value = b"some log output"
    return container


def _make_client(run_results: list[MagicMock]) -> MagicMock:
    client = MagicMock()
    network = MagicMock()
    network.name = "behaviordiff-test-network"
    client.networks.create.return_value = network

    results = iter(run_results)
    client.containers.run.side_effect = lambda *a, **k: next(results)
    client.images.build.return_value = (MagicMock(), iter([]))
    return client


def _mock_psycopg_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.__exit__.return_value = False
    # The adapter refuses Postgres older than 13 (server_version_num).
    conn.info.server_version = 160004
    monkeypatch.setattr(pg_adapter.psycopg, "connect", MagicMock(return_value=conn))


def _quiet_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(orch_module.time, "sleep", lambda *_: None)
    monkeypatch.setattr(orch_module, "_HEALTHCHECK_TIMEOUT_S", 0.05)
    monkeypatch.setattr(orch_module, "_HEALTHCHECK_INTERVAL_S", 0.0)
    monkeypatch.setattr(pg_adapter, "_POSTGRES_READY_TIMEOUT_S", 0.05)
    monkeypatch.setattr(pg_adapter, "_POSTGRES_READY_INTERVAL_S", 0.0)


class TestHappyPath:
    def test_start_builds_both_versions_and_returns_handles(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / "seed.sql").write_text("insert into orders default values;")
        manifest = _manifest(with_database=True)

        base_pg = _make_container("pg-base", 5432, 55432)
        target_pg = _make_container("pg-target", 5432, 55433)
        base_container = _make_container("base", 8000, 18000)
        target_container = _make_container("target", 8000, 18001)
        client = _make_client([base_pg, target_pg, base_container, target_container])

        orch = Orchestrator(manifest, docker_client=client)

        monkeypatch.setattr(orch_module.subprocess, "run", MagicMock(return_value=MagicMock(returncode=0)))
        _mock_psycopg_ok(monkeypatch)
        monkeypatch.setattr(orch_module.httpx, "get", MagicMock(return_value=MagicMock(status_code=200)))
        _quiet_waits(monkeypatch)

        handles = orch.start()

        assert isinstance(handles, RunHandles)
        assert handles.base_url == "http://localhost:18000"
        assert handles.target_url == "http://localhost:18001"

        # Each version gets its own database, on its own host port.
        assert handles.base_database_dsn is not None
        assert handles.target_database_dsn is not None
        assert "55432" in handles.base_database_dsn
        assert "55433" in handles.target_database_dsn
        assert handles.base_database_dsn != handles.target_database_dsn

        assert client.networks.create.call_count == 1
        assert client.containers.run.call_count == 4
        assert client.images.build.call_count == 2

    def test_each_postgres_container_is_named_for_its_version(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / "seed.sql").write_text("insert into orders default values;")
        manifest = _manifest(with_database=True)

        client = _make_client(
            [
                _make_container("pg-base", 5432, 55432),
                _make_container("pg-target", 5432, 55433),
                _make_container("base", 8000, 18000),
                _make_container("target", 8000, 18001),
            ]
        )

        orch = Orchestrator(manifest, docker_client=client)

        monkeypatch.setattr(orch_module.subprocess, "run", MagicMock(return_value=MagicMock(returncode=0)))
        _mock_psycopg_ok(monkeypatch)
        monkeypatch.setattr(orch_module.httpx, "get", MagicMock(return_value=MagicMock(status_code=200)))
        _quiet_waits(monkeypatch)

        orch.start()

        names = [call.kwargs["name"] for call in client.containers.run.call_args_list]
        assert names[0] == f"behaviordiff-{orch.run_id}-postgres-base"
        assert names[1] == f"behaviordiff-{orch.run_id}-postgres-target"

    def test_each_app_is_wired_to_its_own_postgres(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / "seed.sql").write_text("insert into orders default values;")
        manifest = _manifest(with_database=True)

        client = _make_client(
            [
                _make_container("pg-base", 5432, 55432),
                _make_container("pg-target", 5432, 55433),
                _make_container("base", 8000, 18000),
                _make_container("target", 8000, 18001),
            ]
        )

        orch = Orchestrator(manifest, docker_client=client)

        monkeypatch.setattr(orch_module.subprocess, "run", MagicMock(return_value=MagicMock(returncode=0)))
        _mock_psycopg_ok(monkeypatch)
        monkeypatch.setattr(orch_module.httpx, "get", MagicMock(return_value=MagicMock(status_code=200)))
        _quiet_waits(monkeypatch)

        orch.start()

        # containers.run calls 2 and 3 are the app containers, in base/target order.
        base_env = client.containers.run.call_args_list[2].kwargs["environment"]
        target_env = client.containers.run.call_args_list[3].kwargs["environment"]

        assert base_env["PGHOST"] == "pg-base"
        assert target_env["PGHOST"] == "pg-target"
        assert "pg-base" in base_env["DATABASE_URL"]
        assert "pg-target" in target_env["DATABASE_URL"]
        assert base_env["DATABASE_URL"] != target_env["DATABASE_URL"]

    def test_start_without_database_skips_postgres(self, monkeypatch: pytest.MonkeyPatch) -> None:
        manifest = _manifest(with_database=False)

        base_container = _make_container("base", 8000, 18000)
        target_container = _make_container("target", 8000, 18001)
        client = _make_client([base_container, target_container])

        orch = Orchestrator(manifest, docker_client=client)

        monkeypatch.setattr(orch_module.subprocess, "run", MagicMock(return_value=MagicMock(returncode=0)))
        connect_mock = MagicMock()
        monkeypatch.setattr(pg_adapter.psycopg, "connect", connect_mock)
        monkeypatch.setattr(orch_module.httpx, "get", MagicMock(return_value=MagicMock(status_code=200)))
        _quiet_waits(monkeypatch)

        handles = orch.start()

        assert handles.base_database_dsn is None
        assert handles.target_database_dsn is None
        connect_mock.assert_not_called()
        assert client.containers.run.call_count == 2


class TestFailureModes:
    def test_git_clone_failure_raises_orchestrator_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        manifest = _manifest(with_database=False)
        client = _make_client([])

        orch = Orchestrator(manifest, docker_client=client)

        failing_run = MagicMock(
            side_effect=subprocess.CalledProcessError(1, ["git", "clone"], stderr="fatal: repository not found")
        )
        monkeypatch.setattr(orch_module.subprocess, "run", failing_run)
        _quiet_waits(monkeypatch)

        with pytest.raises(OrchestratorError, match="git command failed"):
            orch.start()

    def test_docker_build_failure_raises_orchestrator_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        manifest = _manifest(with_database=False)
        client = _make_client([])
        client.images.build.side_effect = docker.errors.BuildError(reason="bad Dockerfile", build_log=[])

        orch = Orchestrator(manifest, docker_client=client)
        monkeypatch.setattr(orch_module.subprocess, "run", MagicMock(return_value=MagicMock(returncode=0)))
        _quiet_waits(monkeypatch)

        with pytest.raises(OrchestratorError, match="docker build failed"):
            orch.start()

    def test_postgres_never_ready_raises_and_cleans_up_both(self, monkeypatch: pytest.MonkeyPatch) -> None:
        manifest = _manifest(with_database=True)
        base_pg = _make_container("pg-base", 5432, 55432)
        target_pg = _make_container("pg-target", 5432, 55433)
        client = _make_client([base_pg, target_pg])

        orch = Orchestrator(manifest, docker_client=client)
        monkeypatch.setattr(orch_module.subprocess, "run", MagicMock(return_value=MagicMock(returncode=0)))
        monkeypatch.setattr(
            pg_adapter.psycopg, "connect", MagicMock(side_effect=psycopg.OperationalError("connection refused"))
        )
        _quiet_waits(monkeypatch)

        with pytest.raises(OrchestratorError, match="base postgres did not become ready"):
            orch.start()

        # Both databases are started before either is waited on, so both
        # must be torn down even though only the first one was checked.
        base_pg.remove.assert_called_once_with(force=True, v=True)
        target_pg.remove.assert_called_once_with(force=True, v=True)
        client.networks.create.return_value.remove.assert_called_once()

    def test_healthcheck_timeout_raises_and_cleans_up(self, monkeypatch: pytest.MonkeyPatch) -> None:
        manifest = _manifest(with_database=False)
        base_container = _make_container("base", 8000, 18000)
        target_container = _make_container("target", 8000, 18001)
        client = _make_client([base_container, target_container])

        orch = Orchestrator(manifest, docker_client=client)
        monkeypatch.setattr(orch_module.subprocess, "run", MagicMock(return_value=MagicMock(returncode=0)))
        monkeypatch.setattr(orch_module.httpx, "get", MagicMock(return_value=MagicMock(status_code=503)))
        _quiet_waits(monkeypatch)

        with pytest.raises(OrchestratorError, match="healthcheck"):
            orch.start()

        base_container.remove.assert_called_once_with(force=True, v=True)
        target_container.remove.assert_called_once_with(force=True, v=True)
        assert client.images.remove.call_count == 2
        client.networks.create.return_value.remove.assert_called_once()

    def test_container_exits_before_healthy_raises_with_logs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        manifest = _manifest(with_database=False)
        base_container = _make_container("base", 8000, 18000, status="exited")
        target_container = _make_container("target", 8000, 18001)
        client = _make_client([base_container, target_container])

        orch = Orchestrator(manifest, docker_client=client)
        monkeypatch.setattr(orch_module.subprocess, "run", MagicMock(return_value=MagicMock(returncode=0)))
        monkeypatch.setattr(orch_module.httpx, "get", MagicMock(return_value=MagicMock(status_code=200)))
        _quiet_waits(monkeypatch)

        with pytest.raises(OrchestratorError, match="exited before becoming healthy"):
            orch.start()

    def test_missing_published_port_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        manifest = _manifest(with_database=False)
        base_container = _make_container("base", 8000, 18000)
        base_container.ports = {}
        client = _make_client([base_container])

        orch = Orchestrator(manifest, docker_client=client)
        monkeypatch.setattr(orch_module.subprocess, "run", MagicMock(return_value=MagicMock(returncode=0)))
        _quiet_waits(monkeypatch)

        with pytest.raises(OrchestratorError, match="no published host port"):
            orch.start()


class TestSeedResolution:
    """database.seed resolves against the app directory, never the caller's cwd.

    The regression: seed was read as Path(manifest.database.seed), so a manifest
    saying `seed: seed.sql` only worked when the engine happened to be invoked
    from the one directory holding that file. Every run from anywhere else died
    with "seed file not found" before starting a container.
    """

    SEED_SQL = "insert into orders default values;"

    def _project(self, tmp_path: Path) -> Path:
        """A manifest in one directory, the app (and its seed) in a sibling one."""
        app_dir = tmp_path / "project" / "shop-api"
        app_dir.mkdir(parents=True)
        (app_dir / "seed.sql").write_text(self.SEED_SQL)
        (app_dir / "Dockerfile").write_text("FROM python:3.12-slim\n")

        manifest_dir = tmp_path / "project" / "manifests"
        manifest_dir.mkdir(parents=True)
        manifest_path = manifest_dir / "scenario.yaml"
        data = _manifest_dict(with_database=True)
        data["compare"]["repo"] = "../shop-api"
        manifest_path.write_text(yaml.safe_dump(data))

        (tmp_path / "elsewhere").mkdir()
        return manifest_path

    def _start(self, manifest: Manifest, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
        """Run start() with Docker/psycopg/httpx mocked; hands back the psycopg conn."""
        client = _make_client(
            [
                _make_container("pg-base", 5432, 55432),
                _make_container("pg-target", 5432, 55433),
                _make_container("base", 8000, 18000),
                _make_container("target", 8000, 18001),
            ]
        )
        conn = MagicMock()
        conn.__enter__.return_value = conn
        conn.__exit__.return_value = False
        # The adapter refuses Postgres older than 13 (server_version_num).
        conn.info.server_version = 160004
        monkeypatch.setattr(pg_adapter.psycopg, "connect", MagicMock(return_value=conn))
        monkeypatch.setattr(orch_module.subprocess, "run", MagicMock(return_value=MagicMock(returncode=0)))
        monkeypatch.setattr(orch_module.httpx, "get", MagicMock(return_value=MagicMock(status_code=200)))
        _quiet_waits(monkeypatch)

        orch = Orchestrator(manifest, docker_client=client)
        self.client = client
        orch.start()
        return conn

    def test_seed_is_found_from_an_unrelated_cwd(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        manifest_path = self._project(tmp_path)
        # Nothing about the cwd points at the app: no seed.sql, no manifest.
        monkeypatch.chdir(tmp_path / "elsewhere")
        manifest = load_manifest(manifest_path)

        conn = self._start(manifest, monkeypatch)

        # Both databases were seeded, from the app directory's seed file.
        executed = [call.args[0] for call in conn.execute.call_args_list]
        assert executed.count(self.SEED_SQL) == 2

    def test_repo_checkout_uses_the_same_anchor_as_the_seed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        manifest_path = self._project(tmp_path)
        monkeypatch.chdir(tmp_path / "elsewhere")
        manifest = load_manifest(manifest_path)

        self._start(manifest, monkeypatch)

        app_dir = (tmp_path / "project" / "shop-api").resolve()
        clones = [
            call.args[0]
            for call in orch_module.subprocess.run.call_args_list
            if call.args[0][:2] == ["git", "clone"]
        ]
        assert len(clones) == 2
        assert all(app_dir.samefile(args[3]) for args in clones)

    def test_missing_seed_names_the_path_it_looked_in(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        manifest_path = self._project(tmp_path)
        (tmp_path / "project" / "shop-api" / "seed.sql").unlink()
        monkeypatch.chdir(tmp_path / "elsewhere")
        manifest = load_manifest(manifest_path)

        # A cwd-local seed file must not rescue a manifest pointing elsewhere.
        (tmp_path / "elsewhere" / "seed.sql").write_text(self.SEED_SQL)

        with pytest.raises(OrchestratorError, match="seed file not found") as excinfo:
            self._start(manifest, monkeypatch)

        message = str(excinfo.value)
        assert str((tmp_path / "project" / "shop-api").resolve()) in message

    def test_absolute_seed_path_is_taken_as_given(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        manifest_path = self._project(tmp_path)
        absolute_seed = tmp_path / "somewhere-else" / "custom-seed.sql"
        absolute_seed.parent.mkdir()
        absolute_seed.write_text(self.SEED_SQL)

        data = yaml.safe_load(manifest_path.read_text())
        data["database"]["seed"] = str(absolute_seed)
        manifest_path.write_text(yaml.safe_dump(data))

        monkeypatch.chdir(tmp_path / "elsewhere")
        manifest = load_manifest(manifest_path)

        assert manifest.seed_path == absolute_seed
        conn = self._start(manifest, monkeypatch)
        assert [call.args[0] for call in conn.execute.call_args_list].count(self.SEED_SQL) == 2

    def test_manifest_from_a_dict_still_anchors_on_the_cwd(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # No source file to anchor to, so the cwd is all there is — the
        # behaviour a caller that hands over a dict has always had.
        monkeypatch.chdir(tmp_path)
        (tmp_path / "seed.sql").write_text(self.SEED_SQL)
        manifest = _manifest(with_database=True)

        assert manifest.source_path is None
        assert manifest.seed_path == (tmp_path / "seed.sql").resolve()


class TestOutboundProxies:
    """Each version's outbound calls go to a proxy of its own, and are recorded there."""

    def _manifest_with_outbound(self) -> Manifest:
        data = _manifest_dict(with_database=False)
        data["outbound"] = {
            "services": [
                {
                    "name": "payment-provider",
                    "base_url": "https://api.payments.example.com",
                    "mock_responses": {"POST /v1/authorize": {"status": 200, "body": {"ok": True}}},
                }
            ]
        }
        return parse_manifest(data)

    def _start(self, manifest: Manifest, monkeypatch: pytest.MonkeyPatch) -> tuple[Orchestrator, MagicMock]:
        client = _make_client(
            [
                _make_container("base", 8000, 18000),
                _make_container("target", 8000, 18001),
            ]
        )
        orch = Orchestrator(manifest, docker_client=client)
        monkeypatch.setattr(orch_module.subprocess, "run", MagicMock(return_value=MagicMock(returncode=0)))
        monkeypatch.setattr(orch_module.httpx, "get", MagicMock(return_value=MagicMock(status_code=200)))
        _quiet_waits(monkeypatch)
        return orch, client

    def test_each_version_gets_its_own_proxy(self, monkeypatch: pytest.MonkeyPatch) -> None:
        orch, _client = self._start(self._manifest_with_outbound(), monkeypatch)
        try:
            handles = orch.start()

            assert len(handles.base_proxy_observers) == 1
            assert len(handles.target_proxy_observers) == 1
            base_proxy = handles.base_proxy_observers[0]
            target_proxy = handles.target_proxy_observers[0]
            assert base_proxy.service.name == "payment-provider"
            # Separate ports: a shared proxy could not attribute a recorded
            # call to the version that made it.
            assert base_proxy.address[1] != target_proxy.address[1]
        finally:
            orch.cleanup()

    def test_each_app_is_pointed_at_its_own_proxy(self, monkeypatch: pytest.MonkeyPatch) -> None:
        orch, client = self._start(self._manifest_with_outbound(), monkeypatch)
        try:
            handles = orch.start()

            base_env = client.containers.run.call_args_list[0].kwargs["environment"]
            target_env = client.containers.run.call_args_list[1].kwargs["environment"]
            var = "OUTBOUND_PAYMENT_PROVIDER_URL"

            base_port = handles.base_proxy_observers[0].address[1]
            target_port = handles.target_proxy_observers[0].address[1]
            assert base_env[var] == f"http://host.docker.internal:{base_port}"
            assert target_env[var] == f"http://host.docker.internal:{target_port}"
        finally:
            orch.cleanup()

    def test_a_service_naming_its_env_var_is_pointed_through_that_name(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The app under test already reads PAYMENT_URL; the derived name is one
        # only an app written for BehaviorDiff would look at, so a service that
        # names its variable has to win.
        data = _manifest_dict(with_database=False)
        data["outbound"] = {
            "services": [
                {
                    "name": "payment-provider",
                    "base_url": "https://api.payments.example.com",
                    "env_var": "PAYMENT_URL",
                }
            ]
        }
        orch, client = self._start(parse_manifest(data), monkeypatch)
        try:
            handles = orch.start()

            base_env = client.containers.run.call_args_list[0].kwargs["environment"]
            target_env = client.containers.run.call_args_list[1].kwargs["environment"]

            base_port = handles.base_proxy_observers[0].address[1]
            target_port = handles.target_proxy_observers[0].address[1]
            assert base_env["PAYMENT_URL"] == f"http://host.docker.internal:{base_port}"
            assert target_env["PAYMENT_URL"] == f"http://host.docker.internal:{target_port}"
            assert "OUTBOUND_PAYMENT_PROVIDER_URL" not in base_env
        finally:
            orch.cleanup()

    def test_no_outbound_config_starts_no_proxies(self, monkeypatch: pytest.MonkeyPatch) -> None:
        orch, client = self._start(_manifest(with_database=False), monkeypatch)
        try:
            handles = orch.start()

            assert handles.base_proxy_observers == []
            assert handles.target_proxy_observers == []
            env = client.containers.run.call_args_list[0].kwargs["environment"]
            assert not [key for key in env if key.startswith("OUTBOUND_")]
        finally:
            orch.cleanup()

    def test_cleanup_stops_every_proxy(self, monkeypatch: pytest.MonkeyPatch) -> None:
        orch, _client = self._start(self._manifest_with_outbound(), monkeypatch)
        handles = orch.start()
        proxies = [*handles.base_proxy_observers, *handles.target_proxy_observers]

        orch.cleanup()

        for proxy in proxies:
            # address raises once the server is closed, which is how a stopped
            # proxy is observable from outside.
            with pytest.raises(ProxyObserverError):
                proxy.address

    def test_cleanup_tolerates_a_proxy_that_fails_to_stop(self, monkeypatch: pytest.MonkeyPatch) -> None:
        manifest = _manifest(with_database=False)
        orch = Orchestrator(manifest, docker_client=_make_client([]))

        broken = MagicMock()
        broken.service.name = "payment-provider"
        broken.stop.side_effect = OSError("socket already closed")
        healthy = MagicMock()
        healthy.service.name = "payment-provider"
        orch._base_proxy_observers = [broken]
        orch._target_proxy_observers = [healthy]

        orch.cleanup()

        healthy.stop.assert_called_once()
        assert orch._base_proxy_observers == []


class TestCleanup:
    def test_cleanup_removes_all_tracked_resources_and_is_idempotent(self) -> None:
        manifest = _manifest(with_database=False)
        client = _make_client([])
        orch = Orchestrator(manifest, docker_client=client)

        container_a = MagicMock()
        container_b = MagicMock()
        network = MagicMock()
        orch._containers = [container_a, container_b]
        orch._images = ["behaviordiff-tag-a", "behaviordiff-tag-b"]
        orch._network = network

        orch.cleanup()

        container_a.remove.assert_called_once_with(force=True, v=True)
        container_b.remove.assert_called_once_with(force=True, v=True)
        assert client.images.remove.call_count == 2
        network.remove.assert_called_once()

        orch.cleanup()

        container_a.remove.assert_called_once()
        container_b.remove.assert_called_once()
        assert client.images.remove.call_count == 2
        network.remove.assert_called_once()

    def test_cleanup_tolerates_already_removed_resources(self) -> None:
        manifest = _manifest(with_database=False)
        client = _make_client([])
        orch = Orchestrator(manifest, docker_client=client)

        container = MagicMock()
        container.remove.side_effect = docker.errors.NotFound("already gone")
        orch._containers = [container]

        orch.cleanup()

        container.remove.assert_called_once_with(force=True, v=True)


# -- database type dispatch ------------------------------------------------------


def _mysql_manifest() -> Manifest:
    data = _manifest_dict(with_database=True)
    data["database"]["type"] = "mysql"
    return parse_manifest(data)


def _mock_pymysql(monkeypatch: pytest.MonkeyPatch) -> tuple[MagicMock, MagicMock]:
    cursor = MagicMock()
    cursor.__enter__.return_value = cursor
    cursor.__exit__.return_value = False
    cursor.nextset.return_value = None
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.__exit__.return_value = False
    # The adapter refuses Postgres older than 13 (server_version_num).
    conn.info.server_version = 160004
    conn.cursor.return_value = cursor
    connect = MagicMock(return_value=conn)
    monkeypatch.setattr(mysql_adapter.pymysql, "connect", connect)
    return connect, cursor


def _start_mysql_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> tuple[MagicMock, MagicMock, MagicMock, RunHandles]:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "seed.sql").write_text("CREATE TABLE orders (id INT PRIMARY KEY);\nINSERT INTO orders VALUES (1);")
    client = _make_client(
        [
            _make_container("my-base", 3306, 33306),
            _make_container("my-target", 3306, 33307),
            _make_container("base", 8000, 18000),
            _make_container("target", 8000, 18001),
        ]
    )
    monkeypatch.setattr(orch_module.subprocess, "run", MagicMock(return_value=MagicMock(returncode=0)))
    psycopg_connect = MagicMock(side_effect=AssertionError("postgres must not be touched for a mysql run"))
    monkeypatch.setattr(pg_adapter.psycopg, "connect", psycopg_connect)
    connect, cursor = _mock_pymysql(monkeypatch)
    monkeypatch.setattr(orch_module.httpx, "get", MagicMock(return_value=MagicMock(status_code=200)))
    _quiet_waits(monkeypatch)
    monkeypatch.setattr(mysql_adapter, "_MYSQL_READY_TIMEOUT_S", 0.05)
    monkeypatch.setattr(mysql_adapter, "_MYSQL_READY_INTERVAL_S", 0.0)

    handles = Orchestrator(_mysql_manifest(), docker_client=client).start()
    return client, connect, cursor, handles


class TestDatabaseTypeDispatch:
    def test_mysql_manifest_starts_mysql_containers(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
        client, _connect, _cursor, _handles = _start_mysql_run(monkeypatch, tmp_path)

        db_calls = client.containers.run.call_args_list[:2]
        for call, label in zip(db_calls, ("base", "target"), strict=True):
            assert call.args[0] == "mysql:8.4"
            assert call.kwargs["name"].endswith(f"-mysql-{label}")
            env = call.kwargs["environment"]
            assert env["MYSQL_DATABASE"] and env["MYSQL_USER"] and env["MYSQL_PASSWORD"] and env["MYSQL_ROOT_PASSWORD"]
            assert call.kwargs["ports"] == {"3306/tcp": ("127.0.0.1",)}

    def test_mysql_run_hands_back_mysql_dsns_on_loopback(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
        _client, _connect, _cursor, handles = _start_mysql_run(monkeypatch, tmp_path)

        assert handles.base_database_dsn == "mysql://behaviordiff:behaviordiff@127.0.0.1:33306/behaviordiff"
        assert handles.target_database_dsn == "mysql://behaviordiff:behaviordiff@127.0.0.1:33307/behaviordiff"

    def test_mysql_seed_runs_as_one_multi_statement_query_and_drains_every_result(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        _client, connect, cursor, _handles = _start_mysql_run(monkeypatch, tmp_path)

        seed_calls = [c for c in connect.call_args_list if "client_flag" in c.kwargs]
        assert len(seed_calls) == 2  # once per version
        for call in seed_calls:
            assert call.kwargs["client_flag"] & mysql_adapter.pymysql.constants.CLIENT.MULTI_STATEMENTS
            assert call.kwargs["autocommit"] is True
        seed_sql = (tmp_path / "seed.sql").read_text()
        assert [c.args[0] for c in cursor.execute.call_args_list].count(seed_sql) == 2
        assert cursor.nextset.called

    def test_mysql_apps_get_mysql_env_pointing_at_their_own_database(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        client, _connect, _cursor, _handles = _start_mysql_run(monkeypatch, tmp_path)

        base_env = client.containers.run.call_args_list[2].kwargs["environment"]
        target_env = client.containers.run.call_args_list[3].kwargs["environment"]
        assert base_env["DATABASE_URL"] == "mysql://behaviordiff:behaviordiff@my-base:3306/behaviordiff"
        assert target_env["MYSQL_HOST"] == "my-target"
        assert base_env["MYSQL_PORT"] == "3306"
        assert "PGHOST" not in base_env

    def test_mysql_seed_error_in_a_later_statement_fails_loudly(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / "seed.sql").write_text("SELECT 1; INSERT INTO missing VALUES (1);")
        client = _make_client([_make_container("my-base", 3306, 33306), _make_container("my-target", 3306, 33307)])
        monkeypatch.setattr(orch_module.subprocess, "run", MagicMock(return_value=MagicMock(returncode=0)))
        _connect, cursor = _mock_pymysql(monkeypatch)
        cursor.nextset.side_effect = mysql_adapter.pymysql.err.ProgrammingError(1146, "Table 'missing' doesn't exist")
        _quiet_waits(monkeypatch)

        with pytest.raises(OrchestratorError, match="failed to run seed SQL .* for base: .*missing"):
            Orchestrator(_mysql_manifest(), docker_client=client).start()

    def test_mysql_never_ready_raises(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / "seed.sql").write_text("SELECT 1;")
        client = _make_client([_make_container("my-base", 3306, 33306), _make_container("my-target", 3306, 33307)])
        monkeypatch.setattr(
            mysql_adapter.pymysql,
            "connect",
            MagicMock(side_effect=mysql_adapter.pymysql.err.OperationalError(2003, "connection refused")),
        )
        _quiet_waits(monkeypatch)
        monkeypatch.setattr(mysql_adapter, "_MYSQL_READY_TIMEOUT_S", 0.05)
        monkeypatch.setattr(mysql_adapter, "_MYSQL_READY_INTERVAL_S", 0.0)

        with pytest.raises(OrchestratorError, match="base mysql did not become ready"):
            Orchestrator(_mysql_manifest(), docker_client=client).start()

    def test_postgres_ports_are_bound_to_loopback(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / "seed.sql").write_text("select 1;")
        client = _make_client(
            [
                _make_container("pg-base", 5432, 55432),
                _make_container("pg-target", 5432, 55433),
                _make_container("base", 8000, 18000),
                _make_container("target", 8000, 18001),
            ]
        )
        monkeypatch.setattr(orch_module.subprocess, "run", MagicMock(return_value=MagicMock(returncode=0)))
        _mock_psycopg_ok(monkeypatch)
        monkeypatch.setattr(orch_module.httpx, "get", MagicMock(return_value=MagicMock(status_code=200)))
        _quiet_waits(monkeypatch)

        handles = Orchestrator(_manifest(with_database=True), docker_client=client).start()

        for call in client.containers.run.call_args_list[:2]:
            assert call.args[0] == "postgres:16-alpine"
            assert call.kwargs["ports"] == {"5432/tcp": ("127.0.0.1",)}
        assert handles.base_database_dsn is not None and handles.base_database_dsn.startswith("postgresql://")
        assert "@127.0.0.1:55432/" in handles.base_database_dsn


class TestReset:
    """reset() returns both versions to their seeded, freshly started state."""

    def _start_postgres(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> tuple[Orchestrator, list[MagicMock], MagicMock]:
        monkeypatch.chdir(tmp_path)
        (tmp_path / "seed.sql").write_text("insert into orders default values;")
        containers = [
            _make_container("pg-base", 5432, 55432),
            _make_container("pg-target", 5432, 55433),
            _make_container("base", 8000, 18000),
            _make_container("target", 8000, 18001),
        ]
        orch = Orchestrator(_manifest(with_database=True), docker_client=_make_client(containers))
        monkeypatch.setattr(orch_module.subprocess, "run", MagicMock(return_value=MagicMock(returncode=0)))
        conn = MagicMock()
        conn.__enter__.return_value = conn
        conn.__exit__.return_value = False
        # The adapter refuses Postgres older than 13 (server_version_num).
        conn.info.server_version = 160004
        connect = MagicMock(return_value=conn)
        monkeypatch.setattr(pg_adapter.psycopg, "connect", connect)
        monkeypatch.setattr(orch_module.httpx, "get", MagicMock(return_value=MagicMock(status_code=200)))
        _quiet_waits(monkeypatch)
        orch.start()
        return orch, containers, connect

    def test_reset_recreates_and_reseeds_each_database_and_restarts_the_apps(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        orch, containers, connect = self._start_postgres(monkeypatch, tmp_path)
        _pg_base, _pg_target, base_app, target_app = containers
        connect.reset_mock()
        conn = connect.return_value

        handles = orch.reset()

        base_app.stop.assert_called_once()
        target_app.stop.assert_called_once()
        base_app.start.assert_called_once()
        target_app.start.assert_called_once()
        statements = [c.args[0] for c in conn.execute.call_args_list]
        assert statements.count('DROP DATABASE IF EXISTS "behaviordiff" WITH (FORCE)') == 2
        assert statements.count('CREATE DATABASE "behaviordiff" OWNER "behaviordiff"') == 2
        assert statements.count("insert into orders default values;") == 2
        # The drop runs from the maintenance database, never the one being dropped.
        admin_dsns = [c.args[0] for c in connect.call_args_list if c.args[0].endswith("/postgres")]
        assert len(admin_dsns) == 2
        assert handles.base_url == "http://localhost:18000"
        assert "55432" in (handles.base_database_dsn or "")

    def test_reset_reads_the_app_ports_again(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
        orch, containers, _connect = self._start_postgres(monkeypatch, tmp_path)
        containers[2].ports = {"8000/tcp": [{"HostPort": "19000"}]}

        handles = orch.reset()

        assert handles.base_url == "http://localhost:19000"

    def test_reset_clears_what_the_proxies_recorded(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
        orch, _containers, _connect = self._start_postgres(monkeypatch, tmp_path)
        proxy = MagicMock()
        orch._base_proxy_observers.append(proxy)

        orch.reset()

        proxy.reset.assert_called_once()

    def test_reset_before_start_fails_loudly(self) -> None:
        orch = Orchestrator(_manifest(with_database=False), docker_client=MagicMock())

        with pytest.raises(OrchestratorError, match="before start"):
            orch.reset()

    def test_mysql_reset_recreates_the_database_as_root(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
        # Sets up the mocks for a mysql run; the orchestrator itself is built here so reset() can be called.
        _start_mysql_run(monkeypatch, tmp_path)
        orch = Orchestrator(
            _mysql_manifest(),
            docker_client=_make_client(
                [
                    _make_container("my-base", 3306, 33306),
                    _make_container("my-target", 3306, 33307),
                    _make_container("base", 8000, 18000),
                    _make_container("target", 8000, 18001),
                ]
            ),
        )
        orch.start()
        connect = mysql_adapter.pymysql.connect
        cursor = connect.return_value.cursor.return_value
        connect.reset_mock()
        cursor.execute.reset_mock()

        orch.reset()

        root_calls = [c for c in connect.call_args_list if c.kwargs.get("user") == "root"]
        assert len(root_calls) == 2
        statements = [c.args[0] for c in cursor.execute.call_args_list]
        assert statements.count("DROP DATABASE IF EXISTS `behaviordiff`") == 2
        assert statements.count("CREATE DATABASE `behaviordiff`") == 2
