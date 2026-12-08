"""Small Docker container helpers shared by the orchestrator and datastore adapters."""

from __future__ import annotations

from docker.errors import APIError, DockerException
from docker.models.containers import Container

from engine.errors import OrchestratorError


def published_port(container: Container, container_port: int) -> int:
    """The host port Docker published for one of a container's TCP ports."""
    container.reload()
    bindings = container.ports.get(f"{container_port}/tcp")
    if not bindings:
        raise OrchestratorError(
            f"container {container.name!r} has no published host port for {container_port}/tcp"
        )
    return int(bindings[0]["HostPort"])


def tail_logs(container: Container | None, tail: int = 50) -> str:
    """The last lines a container logged, for an error message; never raises."""
    if container is None:
        return ""
    try:
        return container.logs(tail=tail).decode("utf-8", errors="replace")
    except (APIError, DockerException) as exc:
        return f"<failed to fetch logs: {exc}>"
