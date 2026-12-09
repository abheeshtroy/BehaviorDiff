"""The datastore adapter contract.

Everything that runs a database for a comparison — which image, how to tell
it is ready, how to seed and reset it, what the app is told to connect to,
and which observer reads it — belongs to one adapter per database type. The
orchestrator, the pipeline, the manifest and the report only ever talk to an
adapter through this contract, looked up by name in engine.datastores.registry.

An adapter is stateless: one instance serves every run. What one version's
database needs to be found again (its container, its published port) lives in
the Instance that provision() returns, which the orchestrator hands back to
every later call.

New members may be added to the contract only as optional hooks with a
default, so an existing adapter never breaks.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, ClassVar

if TYPE_CHECKING:
    from docker import DockerClient
    from docker.models.containers import Container
    from docker.models.volumes import Volume

    from engine.observers.datastore import DatastoreObserver


# The database the app and the engine use inside each version's server, when
# the manifest's database.name doesn't name another.
DEFAULT_DATABASE_NAME = "behaviordiff"


class DatastoreDsnError(ValueError):
    """A connection string that cannot be the manifest's database.type."""


@dataclass(frozen=True)
class ProvisionContext:
    """What the orchestrator gives an adapter to start one version's database.

    Everything an adapter creates must be handed to register_container or
    register_volume as soon as it exists: the orchestrator owns cleanup of
    every registered resource, including when provisioning fails halfway.
    """

    client: DockerClient
    network: str
    run_id: str
    labels: dict[str, str]
    # The image to run: the manifest's database.image, or the adapter's default.
    image: str
    register_container: Callable[[Container], None]
    register_volume: Callable[[Volume], None]
    # The manifest's database.name; only an adapter whose validate_database_name
    # accepts another name ever sees one.
    database_name: str = DEFAULT_DATABASE_NAME


@dataclass
class Instance:
    """One version's database, as provision() left it. Adapters subclass this."""

    # The version this database belongs to: "base" or "target".
    label: str


class DatastoreAdapter(ABC):
    """Runs and observes one type of database for a comparison run."""

    # The manifest's database.type, e.g. "postgres".
    name: ClassVar[str]
    # How reports and messages name the database, e.g. "Postgres".
    label: ClassVar[str]
    default_image: ClassVar[str]

    @abstractmethod
    def provision(self, ctx: ProvisionContext, version_label: str) -> Instance:
        """Start whatever this database needs for one version, without waiting for it."""

    @abstractmethod
    def wait_ready(self, instance: Instance) -> None:
        """Block until the database accepts connections; raise OrchestratorError, with its logs, if it never does."""

    @abstractmethod
    def seed(self, instance: Instance, seed_path: Path) -> None:
        """Load the manifest's seed file, in whatever format this database takes."""

    @abstractmethod
    def reset(self, instance: Instance) -> None:
        """Drop the database and recreate it empty, ready to be seeded again."""

    @abstractmethod
    def app_environment(self, instance: Instance) -> dict[str, str]:
        """The env vars the version's app reads to reach this database."""

    def app_mounts(self, instance: Instance) -> dict[str, dict[str, Any]]:
        """Docker volume mounts for the version's app container, in the Docker SDK's ``volumes`` form."""
        return {}

    @abstractmethod
    def host_dsn(self, instance: Instance) -> str:
        """The connection string the engine, on the host, uses to observe this database."""

    @abstractmethod
    def observer(self, dsn: str) -> DatastoreObserver:
        """The observer that snapshots this type of database at dsn, orchestrated or attached."""

    @abstractmethod
    def validate_dsn(self, dsn: str) -> None:
        """Raise DatastoreDsnError if dsn cannot be a connection string for this database."""

    # -- optional hooks: each has a default, so an adapter that has no use for
    # one leaves it alone.

    def validate_database_name(self, name: str) -> None:
        """Raise ValueError if this adapter can't run a database called name (the manifest's database.name).

        Default: only DEFAULT_DATABASE_NAME, the name the adapter's credentials
        and connection strings are built around.
        """
        if name != DEFAULT_DATABASE_NAME:
            raise ValueError(
                f"database.type {self.name!r} does not support database.name: its database is always "
                f"named {DEFAULT_DATABASE_NAME!r}; remove database.name (got {name!r})"
            )

    def identifier_pattern(self) -> re.Pattern[str] | None:
        """Plain strings of this shape are identifiers in a run on this database. Default: none.

        Only for a database whose generated ids have a shape of their own that
        reaches responses and outbound bodies as plain text. Every value that
        matches is treated as an identifier, which with calibration_runs of 1
        can bind away a real change in a value that merely has the shape, so
        an adapter adds one only for its own ids.
        """
        return None

    def run_notices(self, dsn: str) -> dict[str, list[str]]:
        """What this database holds that the run did not observe: notice code -> the names involved.

        Called on each version's database after the comparison run's
        workflows, orchestrated or attached. Default: nothing.
        """
        return {}

    def database_version(self, dsn: str) -> str | None:
        """The version of the database software that reads dsn, for the run's metadata. Default: not recorded.

        For a database whose version the image name doesn't settle: SQLite
        is a library, so the version is the reader's, not the app image's.
        """
        return None
