"""Orchestrator: manages the Docker lifecycle for a comparison run.

Given a parsed Manifest, this stands up an isolated environment: a Docker
network, one database instance per version (Postgres or MySQL, per the
manifest's database.type) seeded identically from the manifest, and two app containers built from the base_ref and target_ref
checkouts. It waits for both apps to report healthy and hands back the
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
import psycopg
import pymysql
import pymysql.constants.CLIENT
import structlog
from docker import DockerClient
from docker.errors import APIError, BuildError, DockerException, ImageNotFound, NotFound
from docker.models.containers import Container
from docker.models.images import Image
from docker.models.networks import Network

from engine.manifest import Manifest
from engine.observers.proxy import ProxyObserver

log = structlog.get_logger(__name__)

_POSTGRES_IMAGE = "postgres:16-alpine"
_POSTGRES_USER = "behaviordiff"
_POSTGRES_PASSWORD = "behaviordiff"
_POSTGRES_DB = "behaviordiff"
_POSTGRES_PORT = 5432

_MYSQL_IMAGE = "mysql:8.4"
_MYSQL_USER = "behaviordiff"
_MYSQL_PASSWORD = "behaviordiff"
_MYSQL_ROOT_PASSWORD = "behaviordiff-root"
_MYSQL_DB = "behaviordiff"
_MYSQL_PORT = 3306

_POSTGRES_READY_TIMEOUT_S = 30.0
_POSTGRES_READY_INTERVAL_S = 0.5
# MySQL initializes its data directory on first boot (behind a temporary,
# network-less server) before it accepts TCP connections, which takes far
# longer than Postgres does.
_MYSQL_READY_TIMEOUT_S = 120.0
_MYSQL_READY_INTERVAL_S = 1.0
_HEALTHCHECK_TIMEOUT_S = 60.0
_HEALTHCHECK_INTERVAL_S = 0.5

# Containers reach the proxies running on the engine's host through Docker's
# special DNS name for the host machine.
_DOCKER_HOST_GATEWAY = "host.docker.internal"

# Published database ports are bound to loopback only: the engine is the only
# thing on the host that needs to reach them, and the seeded credentials are
# fixed and public.
_LOOPBACK = "127.0.0.1"


class OrchestratorError(Exception):
    """Raised when the orchestrator fails to stand up or tear down a run."""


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
    # Host-side DSNs for each version's database — postgresql:// or mysql://,
    # whichever manifest.database.type names.
    base_database_dsn: str | None
    target_database_dsn: str | None
    # One proxy per manifest outbound service, per version, in manifest order:
    # the two lists are positionally paired so a service's base and target
    # recordings can be diffed against each other.
    base_proxy_observers: list[ProxyObserver] = field(default_factory=list)
    target_proxy_observers: list[ProxyObserver] = field(default_factory=list)


class Orchestrator:
    """Manages the Docker lifecycle for one comparison run of a Manifest."""

    def __init__(self, manifest: Manifest, docker_client: DockerClient | None = None) -> None:
        self.manifest = manifest
        self.client = docker_client or docker.from_env()
        self.run_id = uuid.uuid4().hex[:8]

        self._network: Network | None = None
        self._base_db_container: Container | None = None
        self._base_db_host_port: int | None = None
        self._target_db_container: Container | None = None
        self._target_db_host_port: int | None = None
        self._containers: list[Container] = []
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
                self._base_db_container, self._base_db_host_port = self._start_database("base")
                self._target_db_container, self._target_db_host_port = self._start_database("target")

                for label in ("base", "target"):
                    self._wait_for_database(label)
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
            base_db_dsn = self._database_dsn(host=_LOOPBACK, port=self._base_db_host_port)
            target_db_dsn = self._database_dsn(host=_LOOPBACK, port=self._target_db_host_port)
        return RunHandles(
            base_url=f"http://localhost:{base_port}",
            target_url=f"http://localhost:{target_port}",
            base_database_dsn=base_db_dsn,
            target_database_dsn=target_db_dsn,
            base_proxy_observers=list(self._base_proxy_observers),
            target_proxy_observers=list(self._target_proxy_observers),
        )

    def cleanup(self) -> None:
        """Stop and remove all containers, the network, images, and checkout dirs.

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
        self._base_db_container = None
        self._base_db_host_port = None
        self._target_db_container = None
        self._target_db_host_port = None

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
    # One database container per version, of whichever type the manifest
    # names. Everything type-specific — image, credentials, readiness probe,
    # seeding, DSN shape, and the env vars the app reads — dispatches on
    # manifest.database.type here; nothing else in the orchestrator knows.

    @property
    def _db_type(self) -> str:
        assert self.manifest.database is not None
        return self.manifest.database.type

    def _start_database(self, label: str) -> tuple[Container, int]:
        """Start the database instance dedicated to one version.

        Returns the container and its published host port; the caller owns
        storing them under the right label.
        """
        assert self._network is not None
        db_type = self._db_type
        if db_type == "postgres":
            image, container_port = _POSTGRES_IMAGE, _POSTGRES_PORT
            environment = {
                "POSTGRES_USER": _POSTGRES_USER,
                "POSTGRES_PASSWORD": _POSTGRES_PASSWORD,
                "POSTGRES_DB": _POSTGRES_DB,
            }
        elif db_type == "mysql":
            image, container_port = _MYSQL_IMAGE, _MYSQL_PORT
            environment = {
                "MYSQL_ROOT_PASSWORD": _MYSQL_ROOT_PASSWORD,
                "MYSQL_USER": _MYSQL_USER,
                "MYSQL_PASSWORD": _MYSQL_PASSWORD,
                "MYSQL_DATABASE": _MYSQL_DB,
            }
        else:
            raise OrchestratorError(f"unsupported database type {db_type!r}")

        name = f"behaviordiff-{self.run_id}-{db_type}-{label}"
        log.info("starting database", type=db_type, label=label, name=name)
        try:
            container = self.client.containers.run(
                image,
                name=name,
                detach=True,
                network=self._network.name,
                environment=environment,
                # Loopback only, on an OS-assigned port.
                ports={f"{container_port}/tcp": (_LOOPBACK,)},
                labels=self._labels(),
            )
        except (APIError, ImageNotFound, DockerException) as exc:
            raise OrchestratorError(f"failed to start {label} {db_type} container: {exc}") from exc

        # Track for cleanup before anything else can fail.
        self._containers.append(container)
        return container, self._published_port(container, container_port)

    def _database_handles(self, label: str) -> tuple[Container | None, int | None]:
        """Look up the container and host port belonging to one version."""
        if label == "base":
            return self._base_db_container, self._base_db_host_port
        if label == "target":
            return self._target_db_container, self._target_db_host_port
        raise OrchestratorError(f"unknown version label {label!r}: expected 'base' or 'target'")

    def _wait_for_database(self, label: str) -> None:
        container, host_port = self._database_handles(label)
        assert host_port is not None
        db_type = self._db_type
        if db_type == "mysql":
            timeout_s, interval_s = _MYSQL_READY_TIMEOUT_S, _MYSQL_READY_INTERVAL_S
        else:
            timeout_s, interval_s = _POSTGRES_READY_TIMEOUT_S, _POSTGRES_READY_INTERVAL_S
        deadline = time.monotonic() + timeout_s
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                self._probe_database(host_port)
                return
            except (psycopg.OperationalError, pymysql.err.OperationalError) as exc:
                last_error = exc
                time.sleep(interval_s)

        logs = self._tail_logs(container)
        raise OrchestratorError(
            f"{label} {db_type} did not become ready within {timeout_s}s "
            f"(last error: {last_error}).\ncontainer logs:\n{logs}"
        )

    def _probe_database(self, host_port: int) -> None:
        """One readiness attempt: connect as the app user and run a trivial query."""
        if self._db_type == "mysql":
            conn = pymysql.connect(**self._mysql_connect_kwargs(host_port), connect_timeout=2)
            with conn, conn.cursor() as cur:
                cur.execute("SELECT 1")
            return
        with psycopg.connect(self._database_dsn(host=_LOOPBACK, port=host_port), connect_timeout=2) as conn:
            conn.execute("SELECT 1")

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

        _container, host_port = self._database_handles(label)
        assert host_port is not None
        sql = seed_path.read_text()
        log.info("seeding database", type=self._db_type, label=label, seed=str(seed_path))
        if self._db_type == "mysql":
            self._seed_mysql(label, seed_path, sql, host_port)
            return
        dsn = self._database_dsn(host=_LOOPBACK, port=host_port)
        try:
            with psycopg.connect(dsn, autocommit=True) as conn:
                conn.execute(sql)
        except psycopg.Error as exc:
            raise OrchestratorError(f"failed to run seed SQL {seed_path} for {label}: {exc}") from exc

    def _recreate_database(self, label: str) -> None:
        """Drop one version's database and create it empty, ready for the seed.

        Done from an administrative connection rather than inside the app's
        database, so the seed runs against exactly what a fresh container
        hands it — whatever schemas, sequences, or triggers the last run left
        behind go with the database.
        """
        _container, host_port = self._database_handles(label)
        assert host_port is not None
        log.info("recreating database", type=self._db_type, label=label)
        if self._db_type == "mysql":
            try:
                conn = pymysql.connect(
                    host=_LOOPBACK,
                    port=host_port,
                    user="root",
                    password=_MYSQL_ROOT_PASSWORD,
                    autocommit=True,
                )
                with conn, conn.cursor() as cur:
                    cur.execute(f"DROP DATABASE IF EXISTS `{_MYSQL_DB}`")
                    cur.execute(f"CREATE DATABASE `{_MYSQL_DB}`")
                    cur.execute(f"GRANT ALL PRIVILEGES ON `{_MYSQL_DB}`.* TO '{_MYSQL_USER}'@'%'")
            except pymysql.MySQLError as exc:
                raise OrchestratorError(f"failed to recreate {label} mysql database: {exc}") from exc
            return
        admin_dsn = (
            f"postgresql://{_POSTGRES_USER}:{_POSTGRES_PASSWORD}@{_LOOPBACK}:{host_port}/postgres"
        )
        try:
            with psycopg.connect(admin_dsn, autocommit=True) as conn:
                # FORCE ends any session still open on it; the apps are stopped,
                # but a pool can outlive its process by a moment.
                conn.execute(f'DROP DATABASE IF EXISTS "{_POSTGRES_DB}" WITH (FORCE)')
                conn.execute(f'CREATE DATABASE "{_POSTGRES_DB}" OWNER "{_POSTGRES_USER}"')
        except psycopg.Error as exc:
            raise OrchestratorError(f"failed to recreate {label} postgres database: {exc}") from exc

    def _seed_mysql(self, label: str, seed_path: Path, sql: str, host_port: int) -> None:
        """Run a whole seed file against MySQL in one round trip.

        MySQL rejects more than one statement per query unless the connection
        opts in to CLIENT.MULTI_STATEMENTS. With it, the server runs the file
        statement by statement and reports each statement's result in turn;
        draining every result set is what surfaces an error in any statement
        after the first, instead of silently stopping there. Client-side
        commands such as DELIMITER are not SQL and are not supported.
        """
        try:
            conn = pymysql.connect(
                **self._mysql_connect_kwargs(host_port),
                client_flag=pymysql.constants.CLIENT.MULTI_STATEMENTS,
                autocommit=True,
            )
            with conn, conn.cursor() as cur:
                cur.execute(sql)
                while cur.nextset():
                    pass
        except pymysql.MySQLError as exc:
            raise OrchestratorError(f"failed to run seed SQL {seed_path} for {label}: {exc}") from exc

    def _mysql_connect_kwargs(self, host_port: int) -> dict[str, object]:
        return {
            "host": _LOOPBACK,
            "port": host_port,
            "user": _MYSQL_USER,
            "password": _MYSQL_PASSWORD,
            "database": _MYSQL_DB,
        }

    def _database_dsn(self, host: str, port: int | None) -> str:
        if self._db_type == "mysql":
            p = port if port is not None else _MYSQL_PORT
            return f"mysql://{_MYSQL_USER}:{_MYSQL_PASSWORD}@{host}:{p}/{_MYSQL_DB}"
        p = port if port is not None else _POSTGRES_PORT
        return f"postgresql://{_POSTGRES_USER}:{_POSTGRES_PASSWORD}@{host}:{p}/{_POSTGRES_DB}"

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
        """The env vars an app conventionally reads to find its database.

        DATABASE_URL for both types, plus each driver family's own variables
        (libpq's PG* for Postgres; MYSQL_* for MySQL), so an app can use
        whichever its framework already reads.
        """
        if self.manifest.database is None:
            return {}
        container, _host_port = self._database_handles(label)
        if container is None:
            return {}
        # Apps reach their database over the run's docker network, by container name.
        host = container.name
        if self._db_type == "mysql":
            return {
                "DATABASE_URL": self._database_dsn(host=host, port=_MYSQL_PORT),
                "MYSQL_HOST": host,
                "MYSQL_PORT": str(_MYSQL_PORT),
                "MYSQL_USER": _MYSQL_USER,
                "MYSQL_PASSWORD": _MYSQL_PASSWORD,
                "MYSQL_DATABASE": _MYSQL_DB,
            }
        return {
            "DATABASE_URL": self._database_dsn(host=host, port=_POSTGRES_PORT),
            "PGHOST": host,
            "PGPORT": str(_POSTGRES_PORT),
            "PGUSER": _POSTGRES_USER,
            "PGPASSWORD": _POSTGRES_PASSWORD,
            "PGDATABASE": _POSTGRES_DB,
        }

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
        container.reload()
        bindings = container.ports.get(f"{container_port}/tcp")
        if not bindings:
            raise OrchestratorError(
                f"container {container.name!r} has no published host port for {container_port}/tcp"
            )
        return int(bindings[0]["HostPort"])

    def _tail_logs(self, container: Container | None, tail: int = 50) -> str:
        if container is None:
            return ""
        try:
            return container.logs(tail=tail).decode("utf-8", errors="replace")
        except (APIError, DockerException) as exc:
            return f"<failed to fetch logs: {exc}>"

    def _labels(self) -> dict[str, str]:
        return {"behaviordiff.run_id": self.run_id}

    def _safe_remove_container(self, container: Container) -> None:
        try:
            container.remove(force=True, v=True)
        except NotFound:
            pass
        except (APIError, DockerException) as exc:
            log.warning("failed to remove container", container=getattr(container, "name", "?"), error=str(exc))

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
