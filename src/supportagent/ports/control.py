"""Container control (ADR-0027 §4): the write credential's narrow interface.

The adapter talks to a socket proxy that allows only ``restart``, ``stop`` and
``start`` on the containers the operator listed, and reading those containers'
state. Every other Docker call is refused by the proxy, whatever the adapter
asks. Both methods raise ``ExternalServiceError`` when the proxy can't be
reached or refuses.
"""

from __future__ import annotations

from typing import Literal, Protocol

from supportagent.domain.record_update import RecordChange
from supportagent.domain.runbook_run import ContainerState

Operation = Literal["restart", "stop", "start"]


class ContainerControl(Protocol):
    def state(self, container: str) -> ContainerState:
        """The container's state now."""
        ...

    def act(self, container: str, operation: Operation) -> None:
        """Ask for the operation; returns once the proxy accepted it."""
        ...


class RecordControl(Protocol):
    """``record_update`` (ADR-0027 §3) through the credential bound for its one column.

    Both methods raise ``ExternalServiceError`` when the database can't be reached
    or no credential is bound for the change's scope.
    """

    def read(self, change: RecordChange) -> str | None:
        """The column's value now, as text (``None``: no such row)."""
        ...

    def update(self, change: RecordChange, before: str) -> int:
        """Set the value only where it still is ``before``; how many rows changed."""
        ...


__all__ = ["ContainerControl", "Operation", "RecordControl"]
