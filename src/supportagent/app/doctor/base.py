"""The doctor's contract (02 §4.1, 10-wp WP-015).

A ``Check`` is one row of the 02 §4.1 table: ``run(ctx) -> CheckResult``
with status ``pass`` / ``warn`` / ``fail`` and a one-line detail. The
``Doctor`` runs a registry of checks in order. A check that raises becomes a
``fail`` with the error's message, so one broken dependency never hides the
others. Exit codes (02 §4): 0 all pass, 1 any fail, 3 warnings only.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol

from supportagent.config.schema import AppConfig
from supportagent.domain.connector import Capability, ConnectorManifest
from supportagent.domain.knowledge import KnowledgeIndex
from supportagent.domain.model.calibration import CalibrationTable
from supportagent.domain.model.catalog import Catalog
from supportagent.domain.model.taxonomy import ClassificationTaxonomy, HypothesisTaxonomy
from supportagent.domain.packs import PackSet
from supportagent.ports.clock import Clock
from supportagent.ports.diagnostics import (
    AutomationActorStore,
    DiscoveryProbe,
    ModelProbe,
    RecordProbe,
    SchemaProbe,
)
from supportagent.ports.pii import PiiAnalyzer

CheckStatus = Literal["pass", "warn", "fail"]

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_WARN = 3


@dataclass(frozen=True, slots=True)
class CheckResult:
    name: str
    status: CheckStatus
    detail: str
    data: Mapping[str, object] = field(default_factory=dict)

    def as_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
            **({"data": dict(self.data)} if self.data else {}),
        }


@dataclass(frozen=True, slots=True)
class Bundle:
    """The config's companion files (02 §1 ``paths``)."""

    catalog: Catalog
    taxonomy: ClassificationTaxonomy
    hypotheses: HypothesisTaxonomy


@dataclass(frozen=True, slots=True)
class OnboardingFacts:
    """What the onboarding check reads (ADR-0017, WP-A6); computed by the wiring."""

    plugins: Sequence[tuple[str, str]]
    disabled: Sequence[str]
    #: ``(catalogue, plugins it offers or None, the error)``.
    catalogs: Sequence[tuple[str, int | None, str]]
    #: ``(capability, plugin)``: declared, used by a pack, served by no MCP binding.
    unserved: Sequence[tuple[str, str]]
    #: The readiness report: whether there is one, when it was made (reports from
    #: before WP-A6 don't say), and whether the plugins changed since.
    readiness_present: bool
    readiness_at: str | None
    plugins_changed: bool | None
    routing: str
    #: Which calibration triage scores with, and why.
    calibration: tuple[str, str]


@dataclass(frozen=True, slots=True)
class DoctorContext:
    """Everything a check may read. Loaders raise ``ConfigError``; probes raise typed errors."""

    config: AppConfig
    load_bundle: Callable[[], Bundle]
    load_calibration: Callable[[], CalibrationTable]
    schema: SchemaProbe
    #: WP-M07: the connector's read-only probe, and what the connector can do.
    records: RecordProbe
    llm: ModelProbe
    identity: DiscoveryProbe
    automation: AutomationActorStore
    clock: Clock
    discover_automation: bool = False
    #: ADR-0011: the skill packs, and the tool capabilities the build knows.
    load_packs: Callable[[], PackSet] | None = None
    known_tools: frozenset[str] = frozenset()
    #: WP-M06: per registered MCP server, a probe returning its registration problems
    #: (raises ``ExternalServiceError`` when the server can't be reached).
    mcp_servers: Mapping[str, Callable[[], Sequence[str]]] = field(default_factory=dict)
    #: ADR-0032: the ticket connector's reachability problems (``None``: not wired).
    ticket_ping: Callable[[], Sequence[str]] | None = None
    #: ADR-0029 (WP-302): per bound capability, what its binding still waits for
    #: (``None``: enabled). ``None`` here: not wired.
    tool_waiting: Callable[[], Mapping[str, str | None]] | None = None
    #: ADR-0017 (WP-A6): what the onboarding check reads (``None``: not wired).
    load_onboarding: Callable[[], OnboardingFacts] | None = None
    #: WP-M08: the knowledge index (``None``: no sources configured).
    load_knowledge: Callable[[], KnowledgeIndex | None] | None = None
    connector: ConnectorManifest = field(
        default_factory=lambda: ConnectorManifest("servicenow", frozenset(Capability))
    )
    #: ADR-0021 §4a: the PII analyser (``None``: ``pii.engine`` is off).
    pii: PiiAnalyzer | None = None


class Check(Protocol):
    name: str

    def run(self, ctx: DoctorContext) -> CheckResult: ...


@dataclass(frozen=True, slots=True)
class ConnectorDoctor:
    """WP-M07: one connector's doctor checks and its automation-actor discovery.

    ``discover_automation`` returns ``(actor, kind)`` candidates: the
    non-interactive identities that set a record's assignee (ARCH §8.2).
    """

    name: str
    checks: Sequence[Check]
    discover_automation: Callable[[DoctorContext], list[tuple[str, str]]]


@dataclass(frozen=True, slots=True)
class DoctorReport:
    results: list[CheckResult]

    @property
    def exit_code(self) -> int:
        statuses = {r.status for r in self.results}
        if "fail" in statuses:
            return EXIT_FAIL
        if "warn" in statuses:
            return EXIT_WARN
        return EXIT_OK

    def as_dict(self) -> dict[str, object]:
        return {
            "exit_code": self.exit_code,
            "checks": [r.as_dict() for r in self.results],
        }


class Doctor:
    """Runs the registry in order; never stops at the first failure."""

    def __init__(self, checks: Sequence[Check]) -> None:
        self._checks = list(checks)

    def run(self, ctx: DoctorContext) -> DoctorReport:
        return DoctorReport(results=[self._run(check, ctx) for check in self._checks])

    @staticmethod
    def _run(check: Check, ctx: DoctorContext) -> CheckResult:
        try:
            return check.run(ctx)
        except Exception as exc:  # noqa: BLE001 — a broken dependency is that check's fail
            return CheckResult(check.name, "fail", f"{type(exc).__name__}: {exc}")


__all__ = [
    "EXIT_FAIL",
    "EXIT_OK",
    "EXIT_WARN",
    "Bundle",
    "Check",
    "CheckResult",
    "CheckStatus",
    "ConnectorDoctor",
    "Doctor",
    "DoctorContext",
    "DoctorReport",
    "OnboardingFacts",
]
