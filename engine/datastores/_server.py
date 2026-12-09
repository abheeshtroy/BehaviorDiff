"""Shared plumbing for adapters whose database is one server container per version.

Not part of the adapter contract: an adapter that runs its database some other
way (an embedded file, say) has no use for it.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable

import structlog
from docker.errors import APIError, DockerException, ImageNotFound
from docker.models.containers import Container

from engine.containers import published_port, tail_logs
from engine.datastores.base import Instance, ProvisionContext
from engine.errors import OrchestratorError

log = structlog.get_logger(__name__)

# Published database ports are bound to loopback only: the engine is the only
# thing on the host that needs to reach them, and the seeded credentials are
# fixed and public.
LOOPBACK = "127.0.0.1"


@dataclass
class ServerInstance(Instance):
    """A database server running in its own container on the run's network."""

    container: Container
    # The host port the server's container_port is published on, on loopback.
    host_port: int


def start_server_container(
    ctx: ProvisionContext,
    type_name: str,
    version_label: str,
    environment: dict[str, str],
    container_port: int,
    command: list[str] | None = None,
) -> ServerInstance:
    """Start the database server dedicated to one version, without waiting for it.

    command, when given, replaces the image's default command.
    """
    name = f"behaviordiff-{ctx.run_id}-{type_name}-{version_label}"
    log.info("starting database", type=type_name, label=version_label, name=name)
    try:
        container = ctx.client.containers.run(
            ctx.image,
            name=name,
            detach=True,
            network=ctx.network,
            environment=environment,
            # Loopback only, on an OS-assigned port.
            ports={f"{container_port}/tcp": (LOOPBACK,)},
            labels=ctx.labels,
            **({"command": command} if command is not None else {}),
        )
    except (APIError, ImageNotFound, DockerException) as exc:
        raise OrchestratorError(f"failed to start {version_label} {type_name} container: {exc}") from exc

    # Registered for cleanup before anything else can fail.
    ctx.register_container(container)
    return ServerInstance(label=version_label, container=container, host_port=published_port(container, container_port))


def wait_until_ready(
    instance: ServerInstance,
    type_name: str,
    probe: Callable[[], None],
    retry_on: tuple[type[BaseException], ...],
    timeout_s: float,
    interval_s: float,
) -> None:
    """Call probe until it stops raising one of retry_on, or fail with the container's logs."""
    deadline = time.monotonic() + timeout_s
    last_error: BaseException | None = None
    while time.monotonic() < deadline:
        try:
            probe()
            return
        except retry_on as exc:
            last_error = exc
            time.sleep(interval_s)

    logs = tail_logs(instance.container)
    raise OrchestratorError(
        f"{instance.label} {type_name} did not become ready within {timeout_s}s "
        f"(last error: {last_error}).\ncontainer logs:\n{logs}"
    )
