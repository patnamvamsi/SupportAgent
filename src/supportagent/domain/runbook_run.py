"""A recovery step's dry run, preconditions and verification (ADR-0027 §3, WP-217). Pure.

Each container step is decided against the container's state, read through the
write credential's proxy (``ports.control``):

- **Dry run**, shown before approval: the container's state now and the exact
  operation. It is part of the hashed payload, so the bytes approved are the
  bytes executed.
- **Preconditions**, checked when it runs: the state still matches the dry run
  (a restart or stop needs it running and not restarted since; a start needs it
  stopped). Anything else fails the step: a person looks again.
- **Done**: the step's effect is visible (a restart started the container after
  the dry run; a stop left it stopped; a start left it running). The executor
  uses it to reconcile a step that may already have run (INV-04), and the
  runbook uses it as the step's own verification.
- **Revert**: start and stop undo each other; a restart has none.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from supportagent.domain.kinds import ActionKind

#: The operation the proxy is asked for, per kind.
OPERATIONS: Mapping[ActionKind, str] = {
    ActionKind.SERVICE_RESTART: "restart",
    ActionKind.SERVICE_STOP: "stop",
    ActionKind.SERVICE_START: "start",
}
#: ADR-0027 §3: how each container step is undone (``None``: it can't be).
REVERT_OF: Mapping[ActionKind, ActionKind | None] = {
    ActionKind.SERVICE_RESTART: None,
    ActionKind.SERVICE_STOP: ActionKind.SERVICE_START,
    ActionKind.SERVICE_START: ActionKind.SERVICE_STOP,
}
#: How long a step's verification may take before the runbook stops.
VERIFY_WITHIN_S = 300


@dataclass(frozen=True, slots=True)
class ContainerState:
    running: bool
    #: When the container last started (epoch seconds); ``None`` if it never ran.
    started_at: int | None

    def as_dict(self) -> dict[str, object]:
        return {"running": self.running, "started_at": self.started_at}

    @classmethod
    def from_dict(cls, raw: object) -> ContainerState | None:
        if not isinstance(raw, Mapping) or not isinstance(raw.get("running"), bool):
            return None
        started = raw.get("started_at")
        return cls(bool(raw["running"]), started if isinstance(started, int) else None)


def dry_run(kind: ActionKind, container: str, state: ContainerState) -> dict[str, object]:
    """What the approver sees: the operation, on which container, from which state."""
    return {"operation": OPERATIONS[kind], "container": container, "before": state.as_dict()}


def precondition(kind: ActionKind, dry: Mapping[str, object], now: ContainerState) -> str | None:
    """Why the step can't run now (``None``: it can). The state must match the dry run."""
    before = ContainerState.from_dict(dry.get("before"))
    if before is None:
        return "the dry run has no recorded state"
    if kind is ActionKind.SERVICE_START:
        if now.running:
            return "the container is already running"
        return None
    if not now.running:
        return "the container isn't running"
    if now.started_at != before.started_at:
        return "the container restarted since the dry run"
    return None


def done(kind: ActionKind, dry: Mapping[str, object], now: ContainerState) -> bool:
    """The step's effect is visible in ``now``."""
    if kind is ActionKind.SERVICE_STOP:
        return not now.running
    if kind is ActionKind.SERVICE_START:
        return now.running
    before = ContainerState.from_dict(dry.get("before"))
    started = before.started_at if before is not None else None
    return (
        now.running and now.started_at is not None and (started is None or now.started_at > started)
    )


__all__ = [
    "OPERATIONS",
    "REVERT_OF",
    "VERIFY_WITHIN_S",
    "ContainerState",
    "done",
    "dry_run",
    "precondition",
]
