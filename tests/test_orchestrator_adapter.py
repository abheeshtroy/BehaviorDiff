"""The orchestrator drives any datastore adapter through the contract alone.

A fake adapter, registered only here, stands in for a real database. The
orchestrator must provision, wait for and seed it, hand its environment and
mounts to the app containers, reset and reseed it on reset(), and remove every
container and volume it registered on cleanup(), including when provisioning
fails halfway.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import MagicMock

import pytest

from engine import orchestrator as orch_module
from engine.datastores.base import DatastoreAdapter, Instance, ProvisionContext
from engine.datastores.registry import register_adapter, unregister_adapter
from engine.manifest import Manifest, parse_manifest
from engine.observers.datastore import DatastoreObserver
from engine.orchestrator import Orchestrator, OrchestratorError

_MOUNT = {"behaviordiff-fake-volume": {"bind": "/data", "mode": "rw"}}


@dataclass
class _FakeInstance(Instance):
    container: Any
    volume: Any


class _FakeAdapter(DatastoreAdapter):
    name = "fakedb"
    label = "FakeDB"
    default_image = "fakedb:1"

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.contexts: list[ProvisionContext] = []
        self.created: list[Any] = []
        # Provision fails for this label, after registering what it created.
        self.fail_provision_for: str | None = None

    def provision(self, ctx: ProvisionContext, version_label: str) -> _FakeInstance:
        self.calls.append(("provision", version_label))
        self.contexts.append(ctx)
        volume = MagicMock(name=f"volume-{version_label}")
        ctx.register_volume(volume)
        container = ctx.client.containers.run(ctx.image, name=f"fakedb-{version_label}")
        ctx.register_container(container)
        self.created += [volume, container]
        if self.fail_provision_for == version_label:
            raise OrchestratorError(f"fakedb {version_label} failed halfway")
        return _FakeInstance(label=version_label, container=container, volume=volume)

    def wait_ready(self, instance: Instance) -> None:
        self.calls.append(("wait_ready", instance.label))

    def seed(self, instance: Instance, seed_path: Path) -> None:
        self.calls.append(("seed", instance.label))

    def reset(self, instance: Instance) -> None:
        self.calls.append(("reset", instance.label))

    def app_environment(self, instance: Instance) -> dict[str, str]:
        return {"FAKEDB_URL": f"fake://{instance.label}"}

    def app_mounts(self, instance: Instance) -> dict[str, dict[str, Any]]:
        return _MOUNT

    def host_dsn(self, instance: Instance) -> str:
        return f"fake://host/{instance.label}"

    def observer(self, dsn: str) -> DatastoreObserver:
        raise NotImplementedError

    def validate_dsn(self, dsn: str) -> None:
        return None


@pytest.fixture
def adapter() -> Iterator[_FakeAdapter]:
    fake = _FakeAdapter()
    register_adapter(fake)
    try:
        yield fake
    finally:
        unregister_adapter(fake.name)


def _manifest(tmp_path: Path) -> Manifest:
    (tmp_path / "seed.txt").write_text("fake seed")
    return parse_manifest(
        {
            "app": {"name": "app", "start": "serve", "port": 8000, "healthcheck": "/health"},
            "database": {"type": "fakedb", "seed": "seed.txt"},
            "compare": {"base_ref": "main", "target_ref": "feature", "repo": "."},
            "workflows": [{"name": "smoke", "steps": [{"method": "GET", "path": "/health"}]}],
        }
    )


def _container(name: str, port: int | None = None) -> MagicMock:
    container = MagicMock()
    container.name = name
    container.status = "running"
    container.ports = {"8000/tcp": [{"HostPort": str(port)}]} if port else {}
    return container


def _client() -> MagicMock:
    client = MagicMock()
    network = MagicMock()
    network.name = "behaviordiff-test-network"
    client.networks.create.return_value = network
    client.images.build.return_value = (MagicMock(), iter([]))
    apps = iter([_container("app-base", 18000), _container("app-target", 18001)])

    def run(image: str, **kwargs: Any) -> MagicMock:
        if image == _FakeAdapter.default_image:
            return _container(kwargs["name"])
        return next(apps)

    client.containers.run.side_effect = run
    return client


@pytest.fixture
def quiet(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(orch_module.subprocess, "run", MagicMock(return_value=MagicMock(returncode=0)))
    monkeypatch.setattr(orch_module.httpx, "get", MagicMock(return_value=MagicMock(status_code=200)))
    monkeypatch.setattr(orch_module.time, "sleep", lambda *_: None)


def _app_runs(client: MagicMock) -> list[Any]:
    return [c for c in client.containers.run.call_args_list if c.args[0] != _FakeAdapter.default_image]


def test_start_provisions_waits_and_seeds_each_version(adapter: _FakeAdapter, quiet: None, tmp_path: Path) -> None:
    client = _client()
    handles = Orchestrator(_manifest(tmp_path), docker_client=client).start()

    assert adapter.calls == [
        ("provision", "base"),
        ("provision", "target"),
        ("wait_ready", "base"),
        ("seed", "base"),
        ("wait_ready", "target"),
        ("seed", "target"),
    ]
    ctx = adapter.contexts[0]
    assert ctx.image == "fakedb:1"
    assert ctx.network == "behaviordiff-test-network"
    assert handles.base_database_dsn == "fake://host/base"
    assert handles.target_database_dsn == "fake://host/target"


def test_each_app_container_gets_its_databases_env_and_mounts(
    adapter: _FakeAdapter, quiet: None, tmp_path: Path
) -> None:
    client = _client()
    Orchestrator(_manifest(tmp_path), docker_client=client).start()

    base_run, target_run = _app_runs(client)
    assert base_run.kwargs["environment"]["FAKEDB_URL"] == "fake://base"
    assert target_run.kwargs["environment"]["FAKEDB_URL"] == "fake://target"
    assert base_run.kwargs["volumes"] == _MOUNT
    assert target_run.kwargs["volumes"] == _MOUNT


def test_reset_resets_then_seeds_each_database(adapter: _FakeAdapter, quiet: None, tmp_path: Path) -> None:
    orch = Orchestrator(_manifest(tmp_path), docker_client=_client())
    orch.start()
    adapter.calls.clear()

    orch.reset()

    assert adapter.calls == [("reset", "base"), ("seed", "base"), ("reset", "target"), ("seed", "target")]


def test_cleanup_removes_every_registered_container_and_volume(
    adapter: _FakeAdapter, quiet: None, tmp_path: Path
) -> None:
    orch = Orchestrator(_manifest(tmp_path), docker_client=_client())
    orch.start()
    containers = list(orch._containers)
    volumes = list(orch._volumes)
    assert len(volumes) == 2

    orch.cleanup()

    for container in containers:
        container.remove.assert_called_once_with(force=True, v=True)
    for volume in volumes:
        volume.remove.assert_called_once_with(force=True)


def test_provision_failing_halfway_still_removes_what_it_registered(
    adapter: _FakeAdapter, quiet: None, tmp_path: Path
) -> None:
    adapter.fail_provision_for = "target"
    client = _client()
    orch = Orchestrator(_manifest(tmp_path), docker_client=client)
    with pytest.raises(OrchestratorError, match="fakedb target failed halfway"):
        orch.start()

    # Both versions' resources, including the half-provisioned target's.
    volumes, containers = adapter.created[0::2], adapter.created[1::2]
    assert len(volumes) == 2 and len(containers) == 2
    for container in containers:
        container.remove.assert_called_once_with(force=True, v=True)
    for volume in volumes:
        volume.remove.assert_called_once_with(force=True)
    assert orch._containers == [] and orch._volumes == []
    client.networks.create.return_value.remove.assert_called_once()
    # Nothing past provisioning ran.
    assert ("wait_ready", "base") not in adapter.calls
    assert _app_runs(client) == []


def test_an_adapter_without_mounts_adds_no_volumes_to_the_app(
    adapter: _FakeAdapter, quiet: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(adapter, "app_mounts", lambda instance: {})
    client = _client()
    Orchestrator(_manifest(tmp_path), docker_client=client).start()

    for run in _app_runs(client):
        assert "volumes" not in run.kwargs
