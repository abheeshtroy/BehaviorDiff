"""SQLite adapter: one database file per version, in a Docker volume, read only inside Docker.

Snapshots are read by engine.observers.sqlite.SqliteObserver.

SQLite has no server: the app opens the database file itself. Each version
gets its own named Docker volume, mounted at /data in the version's app
container, which is told the file is /data/app.db (DATABASE_URL,
SQLITE_PATH, DATABASE_PATH).

The engine never reads that file from the host. A bind mount would share it
through Docker Desktop's file sharing, which breaks SQLite's locking, and WAL
mode keeps shared memory beside the database that cannot cross it. So each
version also gets a reader container: the adapter's default image (or the
manifest's database.image, which must provide python3 with the sqlite3
module) mounting the same volume at /data and running sleep infinity. Seeding,
resetting and every snapshot run inside it (engine.observers.sqlite_script),
through the Docker SDK.

The seed is a SQL script (database.seed, usually seed.sql), run with the
sqlite3 module's executescript on a new /data/app.db. Reset deletes
/data/app.db and its -wal, -shm and -journal files; the orchestrator then seeds
again. It runs only while the apps are stopped (Orchestrator.reset stops them
first), so no app holds the file open across it.
"""

from __future__ import annotations

import io
import re
import tarfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

import structlog
from docker.errors import APIError, DockerException, ImageNotFound

from engine.containers import tail_logs
from engine.datastores._onboarding import SQL_DATASET_PATTERNS, literal_hits
from engine.datastores.base import (
    DatastoreAdapter,
    DatastoreDsnError,
    Instance,
    LocationHint,
    OnboardingSignals,
    ProvisionContext,
)
from engine.errors import OrchestratorError
from engine.observers.datastore import DatastoreObserver
from engine.observers.sqlite import (
    DOCKER_SCHEME,
    SqliteLocation,
    SqliteObserver,
    SqliteObserverError,
    parse_dsn,
    run_script,
)

if TYPE_CHECKING:
    from docker.models.containers import Container
    from docker.models.volumes import Volume

log = structlog.get_logger(__name__)

_READER_IMAGE = "python:3.12-alpine"
# Where the volume is mounted, in the reader and in the app.
DATA_DIR = "/data"
DATABASE_PATH = f"{DATA_DIR}/app.db"
# Where the seed script is copied to in the reader: outside the volume, so the app never sees it.
_SEED_DIR = "/tmp"
_SEED_NAME = "behaviordiff-seed.sql"

_READY_TIMEOUT_S = 60.0
_READY_INTERVAL_S = 0.5

_ONBOARDING = OnboardingSignals(
    dependency_patterns=tuple(
        re.compile(p)
        for p in (
            r"aiosqlite",
            r"sqlite3?",  # Node's sqlite and sqlite3, and the Ruby gem sqlite3
            r"better-sqlite3",
            r"github\.com/mattn/go-sqlite3",
            r"modernc\.org/sqlite",
            r"gorm\.io/driver/sqlite",
        )
    ),
    # SQLite is a library: no server image to find in a compose file.
    # sqlite:/// with a path; sqlite:// alone is SQLAlchemy's in-memory database.
    url_patterns=(re.compile(r"\bsqlite(?:\+\w+)?:///"),),
    # The standard library's module: often a test helper or a cache, not the app's database.
    weak_patterns=(re.compile(r"^\s*(?:import\s+sqlite3\b|from\s+sqlite3\s+import\b)", re.MULTILINE),),
    dataset_patterns=SQL_DATASET_PATTERNS,
    env_names=("DATABASE_URL", "SQLITE_PATH", "DATABASE_PATH"),
    seed_suffixes=(".sql",),
    default_seed="seed.sql",
)

# A database file named by a literal: sqlite3.connect("app.db"), a
# sqlite:///app.db URL, Go's sql.Open("sqlite3", "app.db"), Node's
# new Database("app.db").
_LITERAL_LOCATIONS = (
    re.compile(r"""\bsqlite3\.connect\s*\(\s*[rbu]?(?P<q>['"])(?P<path>[^'"]*)(?P=q)"""),
    re.compile(r"""\bsqlite(?:\+\w+)?:///(?P<path>[^'"\s]*)"""),
    re.compile(r'\bsql\.Open\s*\(\s*"sqlite3?"\s*,\s*"(?P<path>[^"]*)"'),
    re.compile(r"""\bnew\s+(?:sqlite3\.)?Database\s*\(\s*(?P<q>['"])(?P<path>[^'"]*)(?P=q)"""),
)


@dataclass
class SqliteInstance(Instance):
    """One version's database volume and the reader container that mounts it."""

    volume: Volume
    reader: Container
    image: str
    # Filled in by wait_ready, from the reader.
    sqlite_version: str | None = field(default=None)

    @property
    def location(self) -> SqliteLocation:
        return SqliteLocation(path=DATABASE_PATH, container=self.reader.name)


class SqliteAdapter(DatastoreAdapter):
    name = "sqlite"
    label = "SQLite"
    default_image = _READER_IMAGE

    def provision(self, ctx: ProvisionContext, version_label: str) -> SqliteInstance:
        name = f"behaviordiff-{ctx.run_id}-{self.name}-{version_label}"
        log.info("creating database volume", type=self.name, label=version_label, name=name)
        try:
            volume = ctx.client.volumes.create(name=name, labels=ctx.labels)
        except (APIError, DockerException) as exc:
            raise OrchestratorError(f"failed to create the {version_label} {self.name} volume: {exc}") from exc
        ctx.register_volume(volume)

        log.info("starting database reader", type=self.name, label=version_label, image=ctx.image)
        try:
            reader = ctx.client.containers.run(
                ctx.image,
                name=name,
                command=["sleep", "infinity"],
                detach=True,
                volumes={volume.name: {"bind": DATA_DIR, "mode": "rw"}},
                labels=ctx.labels,
            )
        except (APIError, ImageNotFound, DockerException) as exc:
            raise OrchestratorError(
                f"failed to start the {version_label} {self.name} reader from {ctx.image!r}: {exc}"
            ) from exc
        ctx.register_container(reader)
        return SqliteInstance(label=version_label, volume=volume, reader=reader, image=ctx.image)

    def wait_ready(self, instance: Instance) -> None:
        """Wait for the reader to run, then check it has python3 with the sqlite3 module."""
        sqlite = _instance(instance)
        deadline = time.monotonic() + _READY_TIMEOUT_S
        status = "unknown"
        while time.monotonic() < deadline:
            try:
                sqlite.reader.reload()
            except (APIError, DockerException) as exc:
                raise OrchestratorError(f"{sqlite.label} {self.name} reader vanished: {exc}") from exc
            status = sqlite.reader.status
            if status == "running":
                break
            if status in ("exited", "dead"):
                raise OrchestratorError(
                    f"{sqlite.label} {self.name} reader from {sqlite.image!r} stopped ({status}): it must keep "
                    f"running `sleep infinity`.\ncontainer logs:\n{tail_logs(sqlite.reader)}"
                )
            time.sleep(_READY_INTERVAL_S)
        else:
            raise OrchestratorError(
                f"{sqlite.label} {self.name} reader did not start within {_READY_TIMEOUT_S}s (status {status})"
            )

        try:
            probe = run_script(sqlite.location, {"op": "probe"})
        except SqliteObserverError as exc:
            raise OrchestratorError(
                f"database.image {sqlite.image!r} cannot read SQLite: it must provide python3 with the sqlite3 "
                f"module ({exc})"
            ) from exc
        sqlite.sqlite_version = str(probe["sqlite_version"])
        log.info("database reader ready", label=sqlite.label, sqlite_version=sqlite.sqlite_version)

    def seed(self, instance: Instance, seed_path: Path) -> None:
        sqlite = _instance(instance)
        try:
            script = seed_path.read_bytes()
        except OSError as exc:
            raise OrchestratorError(f"seed {seed_path}: cannot read it: {exc}") from exc
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w") as tar:
            info = tarfile.TarInfo(_SEED_NAME)
            info.size = len(script)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(script))
        try:
            if not sqlite.reader.put_archive(_SEED_DIR, archive.getvalue()):
                raise OrchestratorError(f"seed {seed_path}: could not copy it into the {sqlite.label} reader")
        except (APIError, DockerException) as exc:
            raise OrchestratorError(f"seed {seed_path}: could not copy it into the {sqlite.label} reader: {exc}") from exc
        try:
            run_script(sqlite.location, {"op": "seed", "script": f"{_SEED_DIR}/{_SEED_NAME}"})
        except SqliteObserverError as exc:
            raise OrchestratorError(f"seed {seed_path} failed for {sqlite.label}: {exc}") from exc

    def reset(self, instance: Instance) -> None:
        """Delete the database file and the -wal, -shm and -journal files beside it."""
        sqlite = _instance(instance)
        try:
            run_script(sqlite.location, {"op": "reset"})
        except SqliteObserverError as exc:
            raise OrchestratorError(f"failed to reset {sqlite.label} {self.name} database: {exc}") from exc

    def app_environment(self, instance: Instance) -> dict[str, str]:
        _instance(instance)
        return {
            "DATABASE_URL": f"sqlite:///{DATABASE_PATH}",
            "SQLITE_PATH": DATABASE_PATH,
            "DATABASE_PATH": DATABASE_PATH,
        }

    def app_mounts(self, instance: Instance) -> dict[str, dict[str, Any]]:
        return {_instance(instance).volume.name: {"bind": DATA_DIR, "mode": "rw"}}

    def host_dsn(self, instance: Instance) -> str:
        return f"{DOCKER_SCHEME}{_instance(instance).reader.name}{DATABASE_PATH}"

    def connection_hint(self) -> str:
        return "open the file at SQLITE_PATH (also in DATABASE_PATH and DATABASE_URL), not a path in the app's own code"

    def observer(self, dsn: str) -> DatastoreObserver:
        return SqliteObserver(dsn)

    def onboarding(self) -> OnboardingSignals:
        return _ONBOARDING

    def location_hints(self, sources: Mapping[str, str]) -> list[LocationHint]:
        """A database file the code names itself: the engine's file is at SQLITE_PATH, which it never reads there."""
        hints: list[LocationHint] = []
        for pattern in _LITERAL_LOCATIONS:
            for path, line, match in literal_hits(sources, pattern):
                location = match.group("path")
                if not location or ":memory:" in location:
                    continue
                hints.append(
                    LocationHint(
                        file=path,
                        line=line,
                        message=(
                            f"opens the database file {location!r} named in the code; read SQLITE_PATH "
                            f"(or DATABASE_URL) instead, which the engine sets to each version's own file "
                            f"({DATABASE_PATH})"
                        ),
                    )
                )
        return sorted(hints, key=lambda hint: (hint.file, hint.line))

    def validate_dsn(self, dsn: str) -> None:
        """Attach mode reads a file on this host: sqlite:////absolute/path/app.db."""
        if dsn.startswith(DOCKER_SCHEME):
            raise DatastoreDsnError(
                f"database.type is {self.name!r}: a sqlite+docker dsn is for the engine's own orchestrated runs; "
                "to attach, give the database file on this host as sqlite:////absolute/path/app.db"
            )
        try:
            parse_dsn(dsn)
        except SqliteObserverError as exc:
            raise DatastoreDsnError(f"database.type is {self.name!r}: {exc}") from exc

    def run_notices(self, dsn: str) -> dict[str, list[str]]:
        return SqliteObserver(dsn).unobserved()

    def database_version(self, dsn: str) -> str | None:
        return SqliteObserver(dsn).sqlite_version()


def _instance(instance: Instance) -> SqliteInstance:
    if not isinstance(instance, SqliteInstance):
        raise TypeError(f"expected the instance SqliteAdapter.provision returned, got {type(instance).__name__}")
    return instance
