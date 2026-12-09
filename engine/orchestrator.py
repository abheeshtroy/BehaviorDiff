"""Orchestrator: manages the Docker lifecycle for a comparison run.

Given a parsed Manifest, this stands up an isolated environment: a Docker
network, one database instance per version (run by the datastore adapter
for the manifest's database.type, see engine/datastores/) seeded identically
from the manifest, and two app containers built from the base_ref and
target_ref checkouts. It waits for both apps to report healthy and hands back the
connection details the runner needs. Every resource it creates is tracked
so cleanup() can tear it all back down, even if setup fails partway
through.

Each version gets its own database. Sharing one would let the two versions
write over each other's records, so a difference in the final state could not
be attributed to either version. Separate databases also mean both sides
start from the same sequence values, so corresponding records get the same
generated ids and can be matched by key when diffing.
"""

from __future__ import annotations

import shlex
import shutil
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import docker
import httpx
import structlog
from docker import DockerClient
from docker.errors import APIError, BuildError, DockerException, ImageNotFound, NotFound
from docker.models.containers import Container
from docker.models.images import Image
from docker.models.networks import Network
from docker.models.volumes import Volume

from engine.containers import published_port, tail_logs
from engine.datastores.base import DatastoreAdapter, Instance, ProvisionContext
from engine.datastores.registry import get_adapter
from engine.errors import OrchestratorError
from engine.manifest import Manifest
from engine.observers.proxy import ProxyObserver

log = structlog.get_logger(__name__)

_HEALTHCHECK_TIMEOUT_S = 60.0
_HEALTHCHECK_INTERVAL_S = 0.5

# Containers reach the proxies running on the engine's host through Docker's
# special DNS name for the host machine.
_DOCKER_HOST_GATEWAY = "host.docker.internal"

__all__ = ["Orchestrator", "OrchestratorError", "RunHandles"]


def _outbound_env_var(service_name: str) -> str:
    """Env var an app reads to find the proxy standing in for one service.

    "payment-provider" becomes OUTBOUND_PAYMENT_PROVIDER_URL: anything that
    isn't alphanumeric becomes an underscore, since service names are free-form
    manifest strings and env var names are not.
    """
    slug = "".join(char if char.isalnum() else "_" for char in service_name).upper()
    return f"OUTBOUND_{slug}_URL"


@dataclass
class RunHandles:
    """Connection details for a live comparison run."""

    base_url: str
    target_url: str
    # Host-side DSNs for each version's database, in the form the adapter for
    # manifest.database.type gives them.
    base_database_dsn: str | None
    target_database_dsn: str | None
    # One proxy per manifest outbound service, per version, in manifest order:
    # the two lists are positionally paired so a service's base and target
    # recordings can be diffed against each other.
    base_proxy_observers: list[ProxyObserver] = field(default_factory=list)
    target_proxy_observers: list[ProxyObserver] = field(default_factory=list)
    # The image both versions' databases run from; None without a database.
    database_image: str | None = None


class Orchestrator:
    """Manages the Docker lifecycle for one comparison run of a Manifest."""

    def __init__(self, manifest: Manifest, docker_client: DockerClient | None = None) -> None:
        self.manifest = manifest
        self.client = docker_client or docker.from_env()
        self.run_id = uuid.uuid4().hex[:8]

        self._network: Network | None = None
        # One database instance per version label, from the datastore adapter.
        self._db_instances: dict[str, Instance] = {}
        self._containers: list[Container] = []
        self._volumes: list[Volume] = []
        self._app_containers: dict[str, Container] = {}
        self._images: list[str] = []
        self._workdirs: list[Path] = []
        self._base_proxy_observers: list[ProxyObserver] = []
        self._target_proxy_observers: list[ProxyObserver] = []

    def start(self) -> RunHandles:
        """Build both versions, start them alongside their databases, and wait for health.

        Raises OrchestratorError with a clear message on any failure. On
        failure, whatever resources were already created are cleaned up
        before the error propagates.
        """
        try:
            self._create_network()

            if self.manifest.database is not None:
                # Start both before waiting on either, so the two boots overlap.
                self._provision_database("base")
                self._provision_database("target")

                for label in ("base", "target"):
                    self._adapter.wait_ready(self._database_instance(label))
                    self._seed_database(label)

            # Before the apps, so their environment can name the proxy ports.
            self._start_proxies()

            self._app_containers["base"], _ = self._start_app("base", self.manifest.compare.base_ref)
            self._app_containers["target"], _ = self._start_app("target", self.manifest.compare.target_ref)

            handles = self._handles()
            self._wait_for_health("base", self._app_containers["base"], handles.base_url)
            self._wait_for_health("target", self._app_containers["target"], handles.target_url)

            log.info("run ready", run_id=self.run_id, base_url=handles.base_url, target_url=handles.target_url)
            return handles
        except Exception:
            log.error("run setup failed, cleaning up", run_id=self.run_id)
            self.cleanup()
            raise

    def reset(self) -> RunHandles:
        """Return both versions to the state start() left them in, for another run.

        Calibration runs the same workflows several times and needs every run
        to begin from the same place; otherwise state one run leaves behind
        (sequence values, decremented stock, records a later step reads) reads as
        nondeterminism in the next. So: stop both apps, drop and recreate each
        database and run the seed again, forget what the proxies recorded, and
        start the apps again, which also discards any in-process state.

        Returns fresh handles, since an app's published host port can change
        when its container restarts. Raises OrchestratorError on any failure;
        cleanup is left to the caller, which owns the run.
        """
        if not self._app_containers:
            raise OrchestratorError("reset() called before start()")

        for label, container in self._app_containers.items():
            log.info("stopping app for reset", label=label)
            try:
                container.stop(timeout=5)
            except (APIError, DockerException) as exc:
                raise OrchestratorError(f"failed to stop {label} app container for reset: {exc}") from exc

        if self.manifest.database is not None:
            for label in ("base", "target"):
                self._recreate_database(label)
                self._seed_database(label)

        for observer in [*self._base_proxy_observers, *self._target_proxy_observers]:
            observer.reset()

        for label, container in self._app_containers.items():
            try:
                container.start()
            except (APIError, DockerException) as exc:
                raise OrchestratorError(f"failed to restart {label} app container after reset: {exc}") from exc

        handles = self._handles()
        self._wait_for_health("base", self._app_containers["base"], handles.base_url)
        self._wait_for_health("target", self._app_containers["target"], handles.target_url)
        log.info("run reset", run_id=self.run_id, base_url=handles.base_url, target_url=handles.target_url)
        return handles

    def _handles(self) -> RunHandles:
        """Connection details for the run as it stands, reading each app's port afresh."""
        base_port = self._published_port(self._app_containers["base"], self.manifest.app.port)
        target_port = self._published_port(self._app_containers["target"], self.manifest.app.port)
        base_db_dsn = target_db_dsn = None
        if self.manifest.database is not None:
            base_db_dsn = self._adapter.host_dsn(self._database_instance("base"))
            target_db_dsn = self._adapter.host_dsn(self._database_instance("target"))
        return RunHandles(
            base_url=f"http://localhost:{base_port}",
            target_url=f"http://localhost:{target_port}",
            base_database_dsn=base_db_dsn,
            target_database_dsn=target_db_dsn,
            base_proxy_observers=list(self._base_proxy_observers),
            target_proxy_observers=list(self._target_proxy_observers),
            database_image=self._database_image,
        )

    def cleanup(self) -> None:
        """Stop and remove all containers, volumes, the network, images, and checkout dirs.

        Best-effort: a failure removing one resource is logged and does not
        prevent the rest from being cleaned up. Safe to call more than once.
        """
        for observer in [*self._base_proxy_observers, *self._target_proxy_observers]:
            self._safe_stop_proxy(observer)
        self._base_proxy_observers.clear()
        self._target_proxy_observers.clear()

        for container in reversed(self._containers):
            self._safe_remove_container(container)
        self._containers.clear()
        self._app_containers.clear()
        self._db_instances.clear()

        # After the containers, which may still be using them.
        for volume in reversed(self._volumes):
            self._safe_remove_volume(volume)
        self._volumes.clear()

        for tag in reversed(self._images):
            self._safe_remove_image(tag)
        self._images.clear()

        if self._network is not None:
            self._safe_remove_network(self._network)
            self._network = None

        for workdir in self._workdirs:
            shutil.rmtree(workdir, ignore_errors=True)
        self._workdirs.clear()

    # -- network -----------------------------------------------------------

    def _create_network(self) -> None:
        name = f"behaviordiff-{self.run_id}"
        log.info("creating network", name=name)
        try:
            self._network = self.client.networks.create(name, driver="bridge", labels=self._labels())
        except (APIError, DockerException) as exc:
            raise OrchestratorError(f"failed to create docker network {name!r}: {exc}") from exc

    # -- database ------------------------------------------------------------
    #
    # One database per version, run by the adapter for manifest.database.type
    # (engine/datastores/). Everything type-specific — image, credentials,
    # readiness, seeding, reset, DSN shape, and the env vars and mounts the
    # app gets — belongs to the adapter; the orchestrator only sequences it
    # and owns cleanup of what the adapter registers.

    @property
    def _adapter(self) -> DatastoreAdapter:
        assert self.manifest.database is not None
        return get_adapter(self.manifest.database.type)

    def _provision_database(self, label: str) -> None:
        """Start the database dedicated to one version, without waiting for it."""
        assert self._network is not None
        adapter = self._adapter
        ctx = ProvisionContext(
            client=self.client,
            network=self._network.name,
            run_id=self.run_id,
            labels=self._labels(),
            image=self._database_image or adapter.default_image,  # never None with a database
            register_container=self._containers.append,
            register_volume=self._volumes.append,
            database_name=self.manifest.database.name,
        )
        self._db_instances[label] = adapter.provision(ctx, label)

    @property
    def _database_image(self) -> str | None:
        """The image the databases run from: the manifest's database.image, else the adapter's default."""
        if self.manifest.database is None:
            return None
        return self.manifest.database.image or self._adapter.default_image

    def _database_instance(self, label: str) -> Instance:
        """The database instance belonging to one version."""
        if label not in ("base", "target"):
            raise OrchestratorError(f"unknown version label {label!r}: expected 'base' or 'target'")
        instance = self._db_instances.get(label)
        if instance is None:
            raise OrchestratorError(f"no {label} database has been provisioned")
        return instance

    def _seed_database(self, label: str) -> None:
        assert self.manifest.database is not None
        # Resolved against the app directory, not the cwd: the seed sits with the
        # app it seeds, and where the engine was invoked from says nothing about
        # where that is.
        seed_path = self.manifest.seed_path
        assert seed_path is not None  # guaranteed by manifest.database above
        if not seed_path.is_file():
            raise OrchestratorError(
                f"seed file not found: {seed_path} "
                f"(database.seed {self.manifest.database.seed!r} resolved against {self.manifest.app_dir})"
            )
        instance = self._database_instance(label)
        log.info("seeding database", type=self._adapter.name, label=label, seed=str(seed_path))
        self._adapter.seed(instance, seed_path)

    def _recreate_database(self, label: str) -> None:
        """Drop one version's database and create it empty, ready for the seed."""
        instance = self._database_instance(label)
        log.info("recreating database", type=self._adapter.name, label=label)
        self._adapter.reset(instance)

    # -- outbound proxies ------------------------------------------------------

    def _start_proxies(self) -> None:
        """Start one proxy per outbound service, per version.

        Each version gets its own proxy so the calls it makes are recorded
        separately — a shared proxy would interleave both versions' calls into
        one list with no way to attribute them.
        """
        if self.manifest.outbound is None:
            return

        for service in self.manifest.outbound.services:
            for label, observers in (
                ("base", self._base_proxy_observers),
                ("target", self._target_proxy_observers),
            ):
                # Port 0: the OS assigns a free port, read back via .address.
                observer = ProxyObserver(service, port=0)
                # Track before starting can fail, so cleanup owns it either way.
                observers.append(observer)
                try:
                    observer.start()
                except OSError as exc:
                    raise OrchestratorError(
                        f"failed to start {label} proxy for outbound service {service.name!r}: {exc}"
                    ) from exc
                log.info(
                    "proxy listening",
                    label=label,
                    service=service.name,
                    port=observer.address[1],
                )

    def _proxy_observers(self, label: str) -> list[ProxyObserver]:
        if label == "base":
            return self._base_proxy_observers
        if label == "target":
            return self._target_proxy_observers
        raise OrchestratorError(f"unknown version label {label!r}: expected 'base' or 'target'")

    def _outbound_environment(self, label: str) -> dict[str, str]:
        """Point one version's app at its own proxies instead of the real services.

        The app has to read the proxy's address from somewhere, or it reaches
        the real third-party and nothing is recorded. A service that names its
        `env_var` is read there — apps come with their own names for these and
        the engine is in no position to rename them — and one that does not
        falls back to OUTBOUND_{SERVICE_NAME}_URL.
        """
        env: dict[str, str] = {}
        for observer in self._proxy_observers(label):
            _host, port = observer.address
            service = observer.service
            name = service.env_var or _outbound_env_var(service.name)
            env[name] = f"http://{_DOCKER_HOST_GATEWAY}:{port}"
        return env

    def _safe_stop_proxy(self, observer: ProxyObserver) -> None:
        try:
            observer.stop()
        except Exception as exc:  # noqa: BLE001 - cleanup must not mask the real failure
            log.warning("failed to stop proxy", service=observer.service.name, error=str(exc))

    # -- app images and containers -------------------------------------------

    def _start_app(self, label: str, ref: str) -> tuple[Container, int]:
        assert self._network is not None
        workdir = Path(tempfile.mkdtemp(prefix=f"behaviordiff-{self.run_id}-{label}-"))
        self._workdirs.append(workdir)

        log.info("checking out ref", label=label, ref=ref)
        self._clone_and_checkout(ref, workdir)

        tag = f"behaviordiff-{self.run_id}-{label}"
        log.info("building image", label=label, ref=ref, tag=tag)
        self._build_image(workdir, self.manifest.app.dockerfile, tag)

        log.info("starting container", label=label, tag=tag)
        run_kwargs: dict[str, object] = {}
        mounts = self._database_mounts(label)
        if mounts:
            run_kwargs["volumes"] = mounts
        try:
            container = self.client.containers.run(
                tag,
                name=tag,
                command=self.manifest.app.start,
                detach=True,
                network=self._network.name,
                environment=self._app_environment(label),
                ports={f"{self.manifest.app.port}/tcp": None},
                labels=self._labels(),
                **run_kwargs,
            )
        except (APIError, ImageNotFound, DockerException) as exc:
            raise OrchestratorError(f"failed to start {label} container from {tag!r}: {exc}") from exc

        self._containers.append(container)
        host_port = self._published_port(container, self.manifest.app.port)
        return container, host_port

    def _app_environment(self, label: str) -> dict[str, str]:
        """Point one version's app at the database and proxies reserved for it."""
        return {**self._database_environment(label), **self._outbound_environment(label)}

    def _database_environment(self, label: str) -> dict[str, str]:
        """The env vars the adapter says an app reads to find its database."""
        if self.manifest.database is None or label not in self._db_instances:
            return {}
        return self._adapter.app_environment(self._db_instances[label])

    def _database_mounts(self, label: str) -> dict[str, dict[str, object]]:
        """The volume mounts the adapter gives one version's app container, if any."""
        if self.manifest.database is None or label not in self._db_instances:
            return {}
        return self._adapter.app_mounts(self._db_instances[label])

    def _clone_and_checkout(self, ref: str, dest: Path) -> None:
        source = self._repo_source()
        self._run_git(["git", "clone", "--quiet", source, str(dest)])
        self._run_git(["git", "checkout", "--quiet", ref], cwd=dest)

    def _repo_source(self) -> str:
        """Where to clone the two versions from: a remote URL, or a local directory.

        A local path is anchored the same way the seed file is, so the checkout
        and the seed can never disagree about which directory the app lives in.
        """
        repo = self.manifest.compare.repo
        if "://" in repo or repo.startswith("git@"):
            return repo
        return str(self.manifest.app_dir)

    def _run_git(self, args: list[str], cwd: Path | None = None) -> None:
        try:
            subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True)
        except subprocess.CalledProcessError as exc:
            raise OrchestratorError(f"git command failed: {shlex.join(args)}\n{exc.stderr}") from exc
        except FileNotFoundError as exc:
            raise OrchestratorError("git executable not found on PATH") from exc

    def _build_image(self, path: Path, dockerfile: str, tag: str) -> Image:
        try:
            image, _build_logs = self.client.images.build(path=str(path), dockerfile=dockerfile, tag=tag, rm=True)
        except BuildError as exc:
            raise OrchestratorError(f"docker build failed for {tag!r}: {exc}") from exc
        except APIError as exc:
            raise OrchestratorError(f"docker API error building {tag!r}: {exc}") from exc
        self._images.append(tag)
        return image

    # -- health ---------------------------------------------------------------

    def _wait_for_health(self, label: str, container: Container, base_url: str) -> None:
        url = base_url.rstrip("/") + self.manifest.app.healthcheck
        deadline = time.monotonic() + _HEALTHCHECK_TIMEOUT_S
        last_error: str | None = None

        while time.monotonic() < deadline:
            container.reload()
            if container.status != "running":
                logs = self._tail_logs(container)
                raise OrchestratorError(
                    f"{label} container exited before becoming healthy (status={container.status}).\n"
                    f"container logs:\n{logs}"
                )
            try:
                response = httpx.get(url, timeout=2.0)
                if response.status_code == 200:
                    log.info("healthcheck passed", label=label, url=url)
                    return
                last_error = f"status {response.status_code}"
            except httpx.HTTPError as exc:
                last_error = str(exc)
            time.sleep(_HEALTHCHECK_INTERVAL_S)

        logs = self._tail_logs(container)
        raise OrchestratorError(
            f"{label} healthcheck at {url!r} did not return 200 within {_HEALTHCHECK_TIMEOUT_S}s "
            f"(last error: {last_error}).\ncontainer logs:\n{logs}"
        )

    # -- helpers ---------------------------------------------------------------

    def _published_port(self, container: Container, container_port: int) -> int:
        return published_port(container, container_port)

    def _tail_logs(self, container: Container | None, tail: int = 50) -> str:
        return tail_logs(container, tail)

    def _labels(self) -> dict[str, str]:
        return {"behaviordiff.run_id": self.run_id}

    def _safe_remove_container(self, container: Container) -> None:
        try:
            container.remove(force=True, v=True)
        except NotFound:
            pass
        except (APIError, DockerException) as exc:
            log.warning("failed to remove container", container=getattr(container, "name", "?"), error=str(exc))

    def _safe_remove_volume(self, volume: Volume) -> None:
        try:
            volume.remove(force=True)
        except NotFound:
            pass
        except (APIError, DockerException) as exc:
            log.warning("failed to remove volume", volume=getattr(volume, "name", "?"), error=str(exc))

    def _safe_remove_image(self, tag: str) -> None:
        try:
            self.client.images.remove(tag, force=True)
        except NotFound:
            pass
        except (APIError, DockerException) as exc:
            log.warning("failed to remove image", image=tag, error=str(exc))

    def _safe_remove_network(self, network: Network) -> None:
        try:
            network.remove()
        except NotFound:
            pass
        except (APIError, DockerException) as exc:
            log.warning("failed to remove network", network=getattr(network, "name", "?"), error=str(exc))
