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

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, ClassVar

if TYPE_CHECKING:
    from docker import DockerClient
    from docker.models.containers import Container
    from docker.models.volumes import Volume

    from engine.observers.datastore import DatastoreObserver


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
