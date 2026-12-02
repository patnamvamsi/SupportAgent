"""The classifier: ARCH §4 branch order, one safe default per reason.

``Classifier.decide`` applies the decision branches in exactly the ARCH §4
pseudo-code order, each safe default named after its ARCH reason code:

1. ``unresolved-service``  — the catalog couldn't resolve the case's service.
   (``no-paging-integration`` — the service has no paging integration — is
   decided by ``TriageService`` just after, before the classifier runs:
   ARCH §14, ADR-0006.)
2. ``llm-failure``         — the structured LLM returned no usable answer.
3. ``classifier-conflict`` — pre-classifier and LLM disagree on the domain.
4. ``low-calibrated-score``— the calibrated score is below the configured floor.
5. ``unconfirmed-high-severity`` — no pre-classifier label and the case is P1/P2.

Severity comes from the injected ``SeverityStrategy`` (ADR-0009): the source
record's priority, with the LLM's severity as the fallback.
6. ``routed``              — the routing table's first match (or the default).

It is pure application code: no adapters, no I/O. The LLM is the injected
``StructuredLLM`` port and the tables (rules, calibration, routing) are domain
values; bootstrap wires the loaders (WP-011).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal

from supportagent.domain.classification import calibrated_score, prefix_match
from supportagent.domain.model.alert import AlertEvent
from supportagent.domain.model.calibration import CalibrationTable
from supportagent.domain.model.case import Case
from supportagent.domain.model.triage import TriageDecision, TriageResult
from supportagent.domain.packs import PackScope
from supportagent.domain.preclass import RuleSet
from supportagent.domain.readiness import ReadinessPolicy
from supportagent.domain.routing import RoutingTable
from supportagent.domain.severity import (
    Severity,
    SeverityOrigin,
    SeverityStrategy,
    SourcePrioritySeverity,
)
from supportagent.domain.slots import SlotName
from supportagent.domain.trace import TraceContext
from supportagent.ports.llm import StructuredLLM

_DecideReason = Literal[
    "llm-failure",
    "classifier-conflict",
    "low-calibrated-score",
    "unconfirmed-high-severity",
    "unresolved-service",
    "no-paging-integration",
    "storm-member",
    "spend-breaker",
    "class-not-ready",
    "routed",
]


class Classifier:
    """Decides how a case is triaged (ARCH §4). Stateless; all inputs injected."""

    def __init__(  # noqa: PLR0913 — the ARCH §4 tables plus the prompt's label list
        self,
        *,
        rule_set: RuleSet,
        llm: StructuredLLM,
        calibration: CalibrationTable,
        min_score: float,
        routing: RoutingTable,
        taxonomy_labels: str = "",
        severity: SeverityStrategy | None = None,
        packs: PackScope | None = None,
        readiness: ReadinessPolicy | None = None,
        versions: Mapping[str, str] | None = None,
    ) -> None:
        self.rule_set = rule_set
        self.llm = llm
        self.calibration = calibration
        self.min_score = min_score
        self.routing = routing
        #: BL-043: the label list the classify prompt offers (``id: description`` lines).
        self.taxonomy_labels = taxonomy_labels
        #: ADR-0009: the severity a decision routes on (default: source priority).
        self.severity = severity if severity is not None else SourcePrioritySeverity()
        #: ADR-0011: per case, only the service's active packs' rules and labels.
        self.packs = packs
        #: WP-O6b: once the system has a readiness report, only ready classes' labels route.
        self.readiness = readiness
        #: WP-304: stamped on every decision, so an audit report can say what decided it.
        self.versions = dict(versions or {})

    def decide(self, evt: AlertEvent, case: Case, trace: TraceContext) -> TriageDecision:
        decision = self._decide(evt, case, trace)
        if not self.versions:
            return decision
        return decision.model_copy(update={"versions": dict(self.versions)})

    def _decide(self, evt: AlertEvent, case: Case, trace: TraceContext) -> TriageDecision:  # noqa: PLR0911 — one return per ARCH §4 branch
        # 1. unresolved-service: checked first, before the LLM is consulted.
        if case.service is None:
            return safe_default("unresolved-service")

        rules = self.rule_set if self.packs is None else self.packs.rule_set(case.service)
        label = rules.classify(evt)
        labels = (
            self.taxonomy_labels if self.packs is None else self.packs.labels_text(case.service)
        )
        guidance = (
            "" if self.packs is None else self.packs.guidance(case.service, SlotName.CLASSIFY)
        )

        # 2. llm-failure: the structured LLM returned no usable answer.
        llmres = self.llm.structured(
            SlotName.CLASSIFY,
            {
                "taxonomy_labels": labels,
                "pack_guidance": guidance,
                "ticket_subject": evt.subject,
                "ticket_body": evt.body,
            },
            TriageResult,
            trace,
        )
        if llmres is None:
            # The pre-classifier ran: keep its label so abstain/conflict rates
            # (ARCH §4.2) are not skewed by LLM failures.
            return safe_default("llm-failure", preclass_label=label)

        # ADR-0009: the source's priority decides severity; the LLM's is the fallback.
        severity, origin = self.severity.resolve(evt, llmres.severity)

        # 3. classifier-conflict: the pre-classifier and the LLM disagree on domain.
        if label is not None and not prefix_match(label, llmres.classification):
            return safe_default(
                "classifier-conflict",
                classification=llmres.classification,
                severity=severity,
                severity_origin=origin,
                preclass_label=label,
            )

        # 4. low-calibrated-score: below the configured calibration floor.
        agrees = label is not None and prefix_match(label, llmres.classification)
        score = calibrated_score(self.calibration, llmres.classification, agrees)
        if score < self.min_score:
            return safe_default(
                "low-calibrated-score",
                classification=llmres.classification,
                severity=severity,
                severity_origin=origin,
                preclass_label=label,
                calibrated_score=score,
            )

        # 5. unconfirmed-high-severity: a P1/P2 case without a pre-classifier
        #    label — cap it to a safe default carrying the LLM result as a suggestion.
        #    ADR-0009 keeps the cap whatever the severity's origin: it guards an
        #    uncross-checked label on the costliest cases.
        if label is None and severity in (Severity.P1, Severity.P2):
            return safe_default(
                "unconfirmed-high-severity",
                classification=llmres.classification,
                severity=severity,
                severity_origin=origin,
                calibrated_score=score,
                llm_suggestion=llmres,
            )

        # 6. class-not-ready (ADR-0015 §5): the system's history proved no class
        #    with this label, so a person takes it, with the LLM result as a suggestion.
        if self.readiness is not None and not self.readiness.routes(llmres.classification):
            return safe_default(
                "class-not-ready",
                classification=llmres.classification,
                severity=severity,
                severity_origin=origin,
                preclass_label=label,
                calibrated_score=score,
                llm_suggestion=llmres,
            )

        # 7. routed: first matching routing rule, else the default (generic).
        route = self.routing.lookup(llmres.classification, severity)
        return TriageDecision(
            outcome="routed",
            reason="routed",
            classification=llmres.classification,
            severity=severity,
            preclass_label=label,
            calibrated_score=score,
            route_id=route.id,
            llm_suggestion=None,
            severity_origin=origin,
        )


def safe_default(  # noqa: PLR0913 — one optional field per ARCH §4 branch
    reason: _DecideReason,
    *,
    classification: str | None = None,
    severity: Severity | None = None,
    preclass_label: str | None = None,
    calibrated_score: float | None = None,
    llm_suggestion: TriageResult | None = None,
    severity_origin: SeverityOrigin | None = None,
) -> TriageDecision:
    return TriageDecision(
        outcome="safe_default",
        reason=reason,
        classification=classification,
        severity=severity,
        preclass_label=preclass_label,
        calibrated_score=calibrated_score,
        route_id=None,
        llm_suggestion=llm_suggestion,
        severity_origin=severity_origin,
    )
