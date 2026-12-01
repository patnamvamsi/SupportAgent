"""An in-memory container host behind the control port (ADR-0027), for tests and labs."""

from __future__ import annotations

from dataclasses import dataclass, field

from supportagent.domain.errors import ExternalServiceError
from supportagent.domain.runbook_run import ContainerState
from supportagent.ports.control import Operation


@dataclass
class FakeContainerControl:
    """Containers by name; ``listed`` are the ones the proxy allows (all, when ``None``)."""

    containers: dict[str, ContainerState] = field(default_factory=dict)
    listed: frozenset[str] | None = None
    #: Seconds since the epoch at which the next start or restart happens.
    now: int = 1_000
    #: A started container that should crash straight away (its verification fails).
    crashes: set[str] = field(default_factory=set)
    log: list[tuple[str, Operation]] = field(default_factory=list)

    def _allowed(self, container: str) -> ContainerState:
        if self.listed is not None and container not in self.listed:
            raise ExternalServiceError(f"proxy refused {container}: not listed", retryable=False)  # noqa: TRY003
        found = self.containers.get(container)
        if found is None:
            raise ExternalServiceError(f"no such container {container}", retryable=False)  # noqa: TRY003
        return found

    def state(self, container: str) -> ContainerState:
        return self._allowed(container)

    def act(self, container: str, operation: Operation) -> None:
        self._allowed(container)
        self.log.append((container, operation))
        self.now += 5
        if operation == "stop":
            started = self.containers[container].started_at
            self.containers[container] = ContainerState(False, started)
        elif container in self.crashes:
            self.containers[container] = ContainerState(False, self.now)
        else:
            self.containers[container] = ContainerState(True, self.now)


__all__ = ["FakeContainerControl"]
