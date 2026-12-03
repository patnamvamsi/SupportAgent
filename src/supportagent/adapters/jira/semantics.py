"""Jira Service Management's manifest and ticket semantics (ADR-0032)."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field

from supportagent.domain.connector import Capability, ConnectorManifest
from supportagent.domain.severity import Severity

JIRA_MANIFEST = ConnectorManifest(name="jira", capabilities=frozenset(Capability))

DEFAULT_RESOLVED_STATES = frozenset({"Resolved", "Closed", "Done", "Canceled"})
DEFAULT_SEVERITY: Mapping[str, Severity] = {
    "highest": Severity.P1,
    "high": Severity.P2,
    "medium": Severity.P3,
    "low": Severity.P4,
    "lowest": Severity.P4,
}
_RANK = {"highest": 1, "high": 2, "medium": 3, "low": 4, "lowest": 5}


@dataclass(frozen=True, slots=True)
class JiraSemantics:
    """``TicketSemantics`` for JSM: the changelog's field names and priority names."""

    resolved: frozenset[str] = DEFAULT_RESOLVED_STATES
    severities: Mapping[str, Severity] = field(default_factory=lambda: dict(DEFAULT_SEVERITY))

    @classmethod
    def configured(
        cls, resolved: Collection[str] | None, severities: Mapping[str, str] | None
    ) -> JiraSemantics:
        return cls(
            frozenset(resolved) if resolved else DEFAULT_RESOLVED_STATES,
            {k.lower(): Severity(v) for k, v in severities.items()}
            if severities
            else dict(DEFAULT_SEVERITY),
        )

    @property
    def state_field(self) -> str:
        return "status"

    @property
    def assignee_field(self) -> str:
        return "assignee"

    @property
    def priority_field(self) -> str:
        return "priority"

    @property
    def resolved_states(self) -> frozenset[str]:
        return self.resolved

    def severity_for(self, priority: str | None) -> Severity | None:
        return self.severities.get(priority.lower()) if priority else None

    def priority_raised(self, old: str | None, new: str | None) -> bool:
        before = _RANK.get((old or "").lower())
        after = _RANK.get((new or "").lower())
        return before is not None and after is not None and after < before

    def display(self, field: str, raw: str) -> str:
        del field
        return raw  # Jira's values are already the names people see


__all__ = ["DEFAULT_RESOLVED_STATES", "JIRA_MANIFEST", "JiraSemantics"]
