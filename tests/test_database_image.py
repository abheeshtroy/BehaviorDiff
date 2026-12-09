"""database.image: which image a run's databases come from, and where that is recorded.

Also the Postgres adapter's refusal of a server too old for its reset.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from engine import orchestrator as orch_module
from engine.comparator import compare
from engine.datastores import postgres as pg_adapter
from engine.datastores.postgres import check_server_version
from engine.manifest import Manifest, ManifestError, NormalizeConfig, parse_manifest
from engine.observers.datastore import DBDiff
from engine.orchestrator import Orchestrator, OrchestratorError
from engine.report import render_report


def _manifest_dict(image: str | None = None) -> dict[str, Any]:
    database: dict[str, Any] = {"type": "postgres", "seed": "seed.sql", "observe_datasets": ["orders"]}
    if image is not None:
        database["image"] = image
    return {
        "app": {"name": "app", "start": "serve", "port": 8000, "healthcheck": "/health"},
        "database": database,
        "compare": {"base_ref": "main", "target_ref": "feature", "repo": "."},
        "workflows": [{"name": "smoke", "steps": [{"method": "GET", "path": "/health"}]}],
    }


def _container(name: str, port: int, host_port: int) -> MagicMock:
    container = MagicMock()
    container.name = name
    container.status = "running"
    container.ports = {f"{port}/tcp": [{"HostPort": str(host_port)}]}
    container.logs.return_value = b""
    return container


def _start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, manifest: Manifest, server_version: int = 160004
) -> tuple[MagicMock, Any]:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "seed.sql").write_text("select 1;")
    client = MagicMock()
    client.networks.create.return_value.name = "net"
    client.images.build.return_value = (MagicMock(), iter([]))
    runs = iter(
        [
            _container("pg-base", 5432, 55432),
            _container("pg-target", 5432, 55433),
            _container("base", 8000, 18000),
            _container("target", 8000, 18001),
        ]
    )
    client.containers.run.side_effect = lambda *a, **k: next(runs)
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.__exit__.return_value = False
    conn.info.server_version = server_version
    monkeypatch.setattr(pg_adapter.psycopg, "connect", MagicMock(return_value=conn))
    monkeypatch.setattr(orch_module.subprocess, "run", MagicMock(return_value=MagicMock(returncode=0)))
    monkeypatch.setattr(orch_module.httpx, "get", MagicMock(return_value=MagicMock(status_code=200)))
    monkeypatch.setattr(orch_module.time, "sleep", lambda *_: None)
    orch = Orchestrator(manifest, docker_client=client)
    return client, orch


class TestManifest:
    def test_image_is_optional(self) -> None:
        assert parse_manifest(_manifest_dict()).database.image is None

    def test_image_is_read(self) -> None:
        assert parse_manifest(_manifest_dict("postgres:13-alpine")).database.image == "postgres:13-alpine"

    def test_a_blank_image_is_refused(self) -> None:
        with pytest.raises(ManifestError, match="image"):
            parse_manifest(_manifest_dict("  "))


class TestOrchestrator:
    def test_without_an_image_the_adapters_default_runs(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        client, orch = _start(monkeypatch, tmp_path, parse_manifest(_manifest_dict()))
        handles = orch.start()

        db_images = [c.args[0] for c in client.containers.run.call_args_list[:2]]
        assert db_images == ["postgres:16-alpine", "postgres:16-alpine"]
        assert handles.database_image == "postgres:16-alpine"

    def test_the_manifests_image_runs_for_both_versions(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        client, orch = _start(monkeypatch, tmp_path, parse_manifest(_manifest_dict("postgres:13-alpine")))
        handles = orch.start()

        db_images = [c.args[0] for c in client.containers.run.call_args_list[:2]]
        assert db_images == ["postgres:13-alpine", "postgres:13-alpine"]
        assert handles.database_image == "postgres:13-alpine"

    def test_a_postgres_older_than_13_fails_before_any_app_starts(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        client, orch = _start(
            monkeypatch, tmp_path, parse_manifest(_manifest_dict("postgres:12-alpine")), server_version=120022
        )

        with pytest.raises(OrchestratorError, match=r"Postgres 13 or later is required: reset uses DROP DATABASE \.\.\. WITH \(FORCE\)"):
            orch.start()

        # Only the two database containers ran, and both were removed again.
        assert client.containers.run.call_count == 2
        assert orch._containers == []
        client.images.build.assert_not_called()


class TestCheckServerVersion:
    @pytest.mark.parametrize("version_num", [130000, 130016, 160004, 170000])
    def test_13_and_later_pass(self, version_num: int) -> None:
        check_server_version(version_num, "base")

    @pytest.mark.parametrize("version_num", [90624, 120022, 129999])
    def test_older_is_refused_naming_the_version(self, version_num: int) -> None:
        with pytest.raises(OrchestratorError) as excinfo:
            check_server_version(version_num, "target")
        message = str(excinfo.value)
        assert message.startswith("Postgres 13 or later is required: reset uses DROP DATABASE ... WITH (FORCE)")
        assert f"the target database reports server_version_num {version_num}" in message


def _compare(**kwargs: Any) -> Any:
    return compare(
        http_diffs=[],
        outbound_diff=None,
        normalize_config=NormalizeConfig(),
        total_workflows=1,
        total_steps=1,
        duration_seconds=0.1,
        **kwargs,
    )


class TestMetadataAndReport:
    def test_the_image_is_recorded_with_the_database_type(self) -> None:
        result = _compare(database_diff=DBDiff(datasets={}), database_type="mysql", database_image="mariadb:11.4")
        assert result.metadata.database_type == "mysql"
        assert result.metadata.database_image == "mariadb:11.4"

    def test_no_image_is_recorded_without_a_database_surface(self) -> None:
        result = _compare(database_diff=None, database_image="postgres:16-alpine")
        assert result.metadata.database_image is None

    def test_the_report_shows_the_image_beside_the_label(self) -> None:
        payload = {
            "findings": [],
            "metadata": {
                "total_workflows": 1,
                "duration_seconds": 0.1,
                "database_type": "mysql",
                "database_image": "mariadb:11.4",
            },
        }
        assert "<small>Database</small>MySQL · mariadb:11.4" in render_report(payload)

    def test_a_version_is_recorded_only_with_a_database_surface(self) -> None:
        result = _compare(database_diff=DBDiff(datasets={}), database_type="sqlite", database_version="3.49.2")
        assert result.metadata.database_version == "3.49.2"
        assert _compare(database_diff=None, database_version="3.49.2").metadata.database_version is None

    def test_the_report_shows_the_version_after_the_image(self) -> None:
        payload = {
            "findings": [],
            "metadata": {
                "total_workflows": 1,
                "database_type": "sqlite",
                "database_image": "python:3.12-alpine",
                "database_version": "3.49.2",
            },
        }
        assert "<small>Database</small>SQLite · python:3.12-alpine · 3.49.2" in render_report(payload)

    def test_the_report_shows_the_label_alone_for_a_run_without_an_image(self) -> None:
        payload = {"findings": [], "metadata": {"total_workflows": 1, "database_type": "postgres"}}
        assert "<small>Database</small>Postgres</span>" in render_report(payload)
