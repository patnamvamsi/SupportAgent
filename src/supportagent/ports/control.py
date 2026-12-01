"""Container control (ADR-0027 §4): the write credential's narrow interface.

The adapter talks to a socket proxy that allows only ``restart``, ``stop`` and
``start`` on the containers the operator listed, and reading those containers'
state. Every other Docker call is refused by the proxy, whatever the adapter
asks. Both methods raise ``ExternalServiceError`` when the proxy can't be
reached or refuses.
"""

from __future__ import annotations

from typing import Literal, Protocol

from supportagent.domain.runbook_run import ContainerState

Operation = Literal["restart", "stop", "start"]


class ContainerControl(Protocol):
    def state(self, container: str) -> ContainerState:
        """The container's state now."""
        ...

    def act(self, container: str, operation: Operation) -> None:
        """Ask for the operation; returns once the proxy accepted it."""
        ...


__all__ = ["ContainerControl", "Operation"]
