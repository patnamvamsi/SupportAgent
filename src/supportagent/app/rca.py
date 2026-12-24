"""RCA-lite (ARCH §5, §5.4, §5.5; 11-wp WP-110): a budgeted hypothesis-evidence loop.

``RcaService.run(case, budget)`` follows the ARCH §5 pseudo-code:

1. **Plan.** A matching runbook *is* the plan, in step order. Otherwise the
   ``propose_hypotheses`` slot may name taxonomy ids only. They're ordered by
   the prior (``order_by_prior``; a freeze zeroes ``recent_change_push`` and
   writes a ``prior_zeroed`` event), capped at ``budget.max_hypotheses``, and
   kept only when a **registered probe** exists. No plan → INCONCLUSIVE.
2. **Steps.** Each step calls its tool through the registry (arguments bound
   from the catalog service) and evaluates its compiled CEL check over the
   typed result. A step whose tool isn't registered, whose arguments can't be
   bound, or whose call fails *did not run*: it can never support anything
   (§5.5). ``stop_if`` ends the plan on a satisfied check. Budget exhaustion
   stops it, and is logged.
3. **Reduce, conclude, entail.** ``domain.rca_reduce`` gives the categorical
   outcome. Each claim then goes through the ``entail`` slot; anything but
   ``supports`` (including a failure or the claim/time budget) tags it
   ``speculation``, and ``contradicts`` also tags it ``contradicted``. The
   outcome never changes after ``reduce``.

**Docs (WP-M08, ADR-0011 §4)** are guidance, never evidence. Before planning,
``knowledge.search`` reads the case's scoped docs (the trace records each chunk
id and hash). A fresh hit may *suggest* hypotheses: their registered probes
join the plan after the runbook's or the planner's steps (at most
``DocPolicy.max_suggested``), and the tools decide. The hits' text is planner
context inside the untrusted block. A suggestion no check confirmed becomes
a ``documented_guidance`` claim: never SUPPORTED, never sendable.

**Code (WP-216, ADR-0022 §5)**, when configured: after the plan, the errors the
case's component logged just before it opened are placed in its code
(``app.code_rca``). Each placed error is an exhibit with its excerpt and one
claim, checked by ``entail`` within its own budget. It never changes the outcome.

``RcaJob`` is the ``rca.run`` worker job: open cases routed to an
``rca: lite`` route, one RCA per storm group (the lead only), one artifact
per case.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC
from types import TracebackType
from typing import Literal, Protocol, Self

import sqlalchemy as sa
from pydantic import Field

from supportagent.app.code_rca import CodeFindings, CodeTrail, DeepBudget
from supportagent.app.propose import TICKET_SYSTEM, rca_page_spec, sop_step_spec
from supportagent.domain.auto import AutoEvidence
from supportagent.domain.errors import CheckUnevaluated, DomainValidationError, ToolError
from supportagent.domain.events import EventKind
from supportagent.domain.ids import IdPrefix
from supportagent.domain.knowledge import (
    DocHit,
    DocMeta,
    DocScope,
    guidance_text,
    suggested_hypotheses,
)
from supportagent.domain.model.action import ActionSpec, TicketSystem
from supportagent.domain.model.base import DomainModel
from supportagent.domain.model.catalog import CatalogView, ServiceEntry
from supportagent.domain.model.event import Event
from supportagent.domain.model.proposal import Proposal, Skipped
from supportagent.domain.model.runbook import Probe, RcaBudget, Runbook
from supportagent.domain.packs import PackSet
from supportagent.domain.proposal_state import ProposalStatus
from supportagent.domain.rca_reduce import (
    CHANGE_HYPOTHESIS,
    Claim,
    Outcome,
    StepResult,
    apply_verdict,
    conclude,
    order_by_prior,
    reduce,
)
from supportagent.domain.readiness import NOT_READY_TAG, ReadinessPolicy
from supportagent.domain.slots import SlotName
from supportagent.domain.sop import MAX_SOP_STEPS, Sop, SopMatch, unique_steps
from supportagent.domain.trace import TraceContext
from supportagent.ports.checks import CompiledCheck
from supportagent.ports.clock import Clock
from supportagent.ports.events import EventSink
from supportagent.ports.idgen import IdGenerator
from supportagent.ports.knowledge import KnowledgeSearch
from supportagent.ports.llm import StructuredLLM
from supportagent.ports.tools import ToolResult

#: A rough token charge per LLM call, against ``budget.max_tokens`` (prov.).
PROPOSE_TOKENS = 400
ENTAIL_BASE_TOKENS = 200
_EVIDENCE_CHARS = 4000


class HypothesisSet(DomainModel):
    hypotheses: list[str] = Field(default_factory=list, max_length=10)


class Entailment(DomainModel):
    verdict: Literal["supports", "contradicts", "unknown"]


@dataclass(frozen=True, slots=True)
class RcaCase:
    id: str
    tenant_id: str
    trace_id: str
    service: ServiceEntry | None
    classification: str | None
    severity: str | None
    origin: str
    opened_ts: int
    #: WP-M05: the case's redacted incident text (case memory), for planning only.
    summary: str = ""
    #: ADR-0014: the source record, for the SOP proposals' target.
    external_id: str | None = None
    #: Triage held it for a person (an unproven label): RCA runs, and only recovery
    #: runbook steps are proposed from it, each approved by that person (ADR-0027).
    held: bool = False

    def as_cel(self) -> dict[str, object]:
        return {
            "id": self.id,
            "service": self.service.name if self.service else None,
            "severity": self.severity,
            "classification": self.classification,
            "origin": self.origin,
            "opened_ts": self.opened_ts,
        }


@dataclass(slots=True)
class Budget:
    max_tool_calls: int = 5
    max_tokens: int = 3000
    max_hypotheses: int = 3
    tool_calls: int = 0
    tokens: int = 0

    @classmethod
    def of(cls, spec: RcaBudget) -> Budget:
        return cls(spec.max_tool_calls, spec.max_tokens, spec.max_hypotheses)

    def exhausted(self) -> bool:
        return self.tool_calls >= self.max_tool_calls or self.tokens > self.max_tokens

    def can_spend(self, tokens: int) -> bool:
        return self.tokens + tokens <= self.max_tokens


@dataclass(frozen=True, slots=True)
class PlanStep:
    step_id: str
    hypothesis: str
    tool: str
    args: Mapping[str, str | int]
    check: CompiledCheck
    stop_if: bool = False


@dataclass(frozen=True, slots=True)
class Evidence:
    step: StepResult
    tool: str
    result: Mapping[str, object] | None


@dataclass(slots=True)
class RcaArtifact:
    outcome: Outcome
    reason: str
    plan: str  # "runbook:<id>" | "proposed" | "none"
    hypotheses: list[str] = field(default_factory=list)
    evidence: list[Evidence] = field(default_factory=list)
    claims: list[Claim] = field(default_factory=list)
    supported_by: str | None = None
    comms_template: str | None = None  # internal only (ARCH §5)
    budget: dict[str, int] = field(default_factory=dict)
    #: WP-M08: the docs read (refs, never text) and what each suggested.
    guidance: list[dict[str, object]] = field(default_factory=list)
    #: ADR-0014: SOP steps that apply to the SUPPORTED cause (proposed by the job).
    sop_steps: list[SopMatch] = field(default_factory=list)
    #: ADR-0034: the supported cause is proven by readiness, so an SOP auto grant may
    #: cover its steps; otherwise each waits for a person.
    sop_proven: bool = False
    #: WP-216: the errors the component logged, placed in its code.
    code: CodeFindings | None = None

    @property
    def score(self) -> float | None:
        """Derived and labeled for reporting; never the decision variable (§5)."""
        ran = [e for e in self.evidence if e.step.ran]
        return round(sum(e.step.ok for e in ran) / len(ran), 3) if ran else None

    def as_dict(self) -> dict[str, object]:
        return {
            "v": 1,
            "outcome": self.outcome,
            "reason": self.reason,
            "plan": self.plan,
            "hypotheses": self.hypotheses,
            "supported_by": self.supported_by,
            "evidence": [
                {
                    "step": e.step.step_id,
                    "hypothesis": e.step.hypothesis,
                    "tool": e.tool,
                    "ran": e.step.ran,
                    "ok": e.step.ok,
                    "why": e.step.why,
                }
                for e in self.evidence
            ],
            "claims": [
                {"text": c.text, "cites": c.cites, "tags": sorted(c.tags), "sendable": c.sendable}
                for c in self.claims
            ],
            "score": {"label": "share of run checks that held", "value": self.score},
            "comms_if_supported": (
                {"audience": ["internal"], "template": self.comms_template}
                if self.comms_template
                else None
            ),
            "budget": self.budget,
            "guidance": self.guidance,
            "sop_steps": [m.ref() for m in self.sop_steps],
            "sop_proven": self.sop_proven,
            "code": self.code.as_dict() if self.code is not None else None,
        }


@dataclass(frozen=True, slots=True)
class DocPolicy:
    """How much of the docs RCA reads and lets into a plan (``knowledge`` config)."""

    top_k: int = 3
    max_chars: int = 1500
    max_suggested: int = 2


class _Spend(Protocol):
    tokens: int

    def can_spend(self, tokens: int) -> bool: ...


class _Tools(Protocol):
    @property
    def names(self) -> frozenset[str]: ...

    def call(
        self,
        name: str,
        template: Mapping[str, object],
        service: ServiceEntry,
        trace: TraceContext,
    ) -> ToolResult: ...


@dataclass(frozen=True, slots=True)
class Knowledge:
    """The loaded runbooks, probes and hypothesis conflict set."""

    runbooks: Sequence[tuple[Runbook, Mapping[str, CompiledCheck]]]
    probes: Mapping[str, tuple[Probe, CompiledCheck]]
    excludes: Mapping[str, Sequence[str]]
    #: ADR-0011: when set, each case sees only its service's active packs.
    packs: PackSet | None = None
    #: WP-M08: the knowledge spaces the case's active packs may read.
    doc_spaces: frozenset[str] = frozenset()
    #: Runbook ids of the case's stack packs (set by ``for_case``).
    specific: frozenset[str] = frozenset()

    @property
    def hypothesis_ids(self) -> list[str]:
        return list(self.excludes)

    def for_case(self, case: RcaCase) -> Knowledge:
        """The runbooks, probes and hypotheses of the case's active packs (ADR-0011)."""
        if self.packs is None:
            return self
        active = self.packs.active(case.service.stack if case.service is not None else ())
        hypotheses = self.packs.hypothesis_ids(active)
        runbook_ids = self.packs.runbook_ids(active)
        # The most specific runbook wins: a stack pack's before common's (ADR-0011),
        # stack packs in plan order (WP-O6a; ``match`` merges theirs).
        specific = self.packs.runbook_ids([p for p in active if not p.always])
        order = {r: p.plan_order for p in active for r in p.runbook_ids}
        scoped = [(r, c) for r, c in self.runbooks if r.id in runbook_ids]
        scoped.sort(key=lambda rc: (rc[0].id not in specific, order.get(rc[0].id, 50)))
        return Knowledge(
            runbooks=scoped,
            specific=specific,
            probes={h: p for h, p in self.probes.items() if h in hypotheses},
            excludes={
                h: [x for x in excl if x in hypotheses]
                for h, excl in self.excludes.items()
                if h in hypotheses
            },
            doc_spaces=frozenset(s for p in active for s in p.doc_spaces),
        )

    def match(self, case: RcaCase) -> tuple[Runbook, Mapping[str, CompiledCheck]] | None:
        """The case's runbook. Several stack packs' matches merge, in plan order (WP-O6a)."""
        label = case.classification
        if label is None:
            return None
        found = [
            (runbook, checks)
            for runbook, checks in self.runbooks
            if (
                label == runbook.applies_when.classification
                or label.startswith(runbook.applies_when.classification + "/")
            )
            and case.severity in runbook.applies_when.severities
        ]
        if not found:
            return None
        if found[0][0].id not in self.specific:
            return found[0]
        return _merged([rc for rc in found if rc[0].id in self.specific])


def _merged(
    found: Sequence[tuple[Runbook, Mapping[str, CompiledCheck]]],
) -> tuple[Runbook, Mapping[str, CompiledCheck]]:
    """One plan from several stack packs' runbooks: their steps in order, the widest budget.

    A step id another runbook already used gets the runbook's position as a suffix.
    """
    if len(found) == 1:
        return found[0]
    steps = []
    checks: dict[str, CompiledCheck] = {}
    for n, (runbook, compiled) in enumerate(found):
        for step in runbook.steps:
            sid = step.id if step.id not in checks else f"{step.id[:29]}-{n}"
            steps.append(step.model_copy(update={"id": sid}))
            checks[sid] = compiled[step.id]
    first = found[0][0]
    budget = first.budget.model_copy(
        update={
            field: max(getattr(r.budget, field) for r, _ in found)
            for field in ("max_tool_calls", "max_tokens", "max_hypotheses")
        }
    )
    comms = next((r.comms_if_supported for r, _ in found if r.comms_if_supported), None)
    merged = first.model_copy(
        update={
            "id": "+".join(r.id for r, _ in found),
            "steps": steps,
            "budget": budget,
            "comms_if_supported": comms,
        }
    )
    return merged, checks


class RcaService:
    def __init__(  # noqa: PLR0913 — the ports plus the §5.5 prior
        self,
        *,
        knowledge: Knowledge,
        tools: _Tools,
        llm: StructuredLLM,
        events: EventSink,
        ids: IdGenerator,
        clock: Clock,
        prior: Mapping[str, float],
        freeze: bool = False,
        max_claims: int = 5,
        entail_budget_s: float = 20.0,
        docs: KnowledgeSearch | None = None,
        doc_policy: DocPolicy | None = None,
        readiness: ReadinessPolicy | None = None,
        code: CodeTrail | None = None,
        deep_budget: DeepBudget | None = None,
        runbooks: Callable[[], Sequence[tuple[DocMeta, Sop]]] | None = None,
    ) -> None:
        self._kb = knowledge
        #: WP-216: follow logged errors into the component's code.
        self._code = code
        self._deep = deep_budget or DeepBudget()
        #: WP-O6b: a claim for a cause whose class isn't ready is never sendable.
        self._readiness = readiness
        self._docs = docs
        #: ADR-0027 §2: the deployed (distilled, approved) recovery runbooks.
        self._runbooks = runbooks
        self._doc_policy = doc_policy or DocPolicy()
        self._tools = tools
        self._llm = llm
        self._events = events
        self._ids = ids
        self._clock = clock
        self._prior = dict(prior)
        self._freeze = freeze
        self._max_claims = max_claims
        self._entail_budget_s = entail_budget_s

    @property
    def tools(self) -> _Tools:
        """The read tools RCA calls (BL-040: the job reads who is on call through them)."""
        return self._tools

    def budget_for(self, case: RcaCase, default: RcaBudget) -> Budget:
        matched = self._kb.for_case(case).match(case)
        return Budget.of(matched[0].budget if matched else default)

    def run(self, case: RcaCase, budget: Budget) -> RcaArtifact:
        trace = TraceContext(case.tenant_id, case.trace_id, f"rca_{case.id}")
        kb = self._kb.for_case(case)
        hits = self._read_docs(case, kb, trace)
        testable = [h for h in kb.hypothesis_ids if h in kb.probes]
        suggested = suggested_hypotheses(hits, testable)[: self._doc_policy.max_suggested]
        matched = kb.match(case)
        if matched is not None:
            runbook, checks = matched
            plan = [
                PlanStep(s.id, s.hypothesis, s.tool, s.args, checks[s.id], s.stop_if)
                for s in runbook.steps
            ]
            source = runbook.id
        else:
            runbook = None
            guidance = guidance_text(hits, max_chars=self._doc_policy.max_chars)
            plan = self._proposed_plan(case, budget, trace, guidance)
            source = "proposed"
        plan.extend(self._doc_steps(kb, plan, suggested))
        if not plan:
            self._decision(trace, case, "INCONCLUSIVE", "no_runbook_no_probes")
            code = self._follow_code(case, trace)
            return RcaArtifact(
                "INCONCLUSIVE",
                "no testable plan",
                "none",
                claims=_doc_claims(hits, set(), None) + (code.claims if code else []),
                budget=_spent(budget),
                guidance=_guidance_refs(hits, suggested),
                code=code,
            )

        evidence: list[Evidence] = []
        for step in plan:
            if budget.exhausted():
                self._decision(trace, case, None, "budget_stop")
                break
            ev = self._run_step(case, step, budget, trace)
            evidence.append(ev)
            if ev.step.ok and step.stop_if:
                break

        results = [e.step for e in evidence]
        reduction = reduce(
            results, plan_length=len(plan), excludes=self._kb.for_case(case).excludes
        )
        claims = conclude(results)
        self._entail(claims, evidence, budget, trace)
        unproven = self._unproven(evidence)
        for claim in claims:
            if any(c in unproven for c in claim.cites):
                claim.tags.add(NOT_READY_TAG)
        ran = {e.step.hypothesis for e in evidence if e.step.ran}
        supported = next(
            (e.step.hypothesis for e in evidence if e.step.step_id == reduction.supported_by),
            None,
        )
        claims.extend(_doc_claims(hits, ran, supported))
        code = self._follow_code(case, trace)
        if code is not None:
            claims.extend(code.claims)
        artifact = RcaArtifact(
            outcome=reduction.outcome,
            reason=reduction.reason,
            plan=source,
            hypotheses=list(dict.fromkeys(p.hypothesis for p in plan)),
            evidence=evidence,
            claims=claims,
            supported_by=reduction.supported_by,
            comms_template=(
                runbook.comms_if_supported.template
                if runbook is not None
                and runbook.comms_if_supported is not None
                and reduction.outcome == "SUPPORTED"
                else None
            ),
            budget=_spent(budget),
            guidance=_guidance_refs(hits, suggested),
            # ADR-0034: a tool-supported cause and a reviewed SOP are enough to propose a
            # step a person approves; acting unattended waits for proof (``_proven``).
            sop_steps=(
                self._sop_steps(case, kb, supported)
                if reduction.outcome == "SUPPORTED" and supported is not None
                else []
            ),
            sop_proven=supported is not None
            and (self._readiness is None or self._readiness.proven(supported)),
            code=code,
        )
        self._decision(trace, case, artifact.outcome, artifact.reason)
        return artifact

    def _follow_code(self, case: RcaCase, trace: TraceContext) -> CodeFindings | None:
        """WP-216: the component's recent errors in its code; their claims entailed."""
        if self._code is None:
            return None
        deep = DeepBudget(self._deep.max_tool_calls, self._deep.max_errors, self._deep.max_tokens)
        about = " ".join(
            part for part in (case.classification, case.severity, case.summary[:600]) if part
        )
        findings = self._code.follow(case.service, case.opened_ts, deep, trace, about=about)
        cited = {e.id: e.cited() for e in findings.evidence}
        self._entail_against(findings.claims, cited, deep, trace)
        # Part 3: a fix is only suggested where the error's placement held under entail.
        held = {
            cite
            for claim in findings.claims
            if claim.sendable and "change" not in claim.tags
            for cite in claim.cites
        }
        self._code.suggest_fix(findings, held, deep, trace)
        findings.budget = deep.spent()
        return findings

    def _unproven(self, evidence: Sequence[Evidence]) -> set[str]:
        """The step ids whose hypothesis belongs to a class that isn't ready."""
        if self._readiness is None:
            return set()
        return {e.step.step_id for e in evidence if not self._readiness.proven(e.step.hypothesis)}

    def _sop_steps(self, case: RcaCase, kb: Knowledge, hypothesis: str) -> list[SopMatch]:
        """ADR-0014: steps of in-scope, fresh SOPs for the cause the tools supported.

        ADR-0027: a deployed runbook applies to its cause whatever the case's doc
        spaces: a person approved it for exactly that.
        """
        found: list[SopMatch] = []
        for meta, sop in self._runbooks() if self._runbooks is not None else ():
            if hypothesis in sop.when:
                found += [
                    SopMatch(meta.doc_id, meta.title, meta.version, meta.url, sop.digest,
                             hypothesis, step)
                    for step in sop.steps
                ]  # fmt: skip
        service = case.service
        spaces = kb.doc_spaces | frozenset(service.docs if service is not None else ())
        if self._docs is not None and spaces:
            scope = DocScope(spaces, service.name if service is not None else None, "internal")
            found += self._docs.sops_for(hypothesis, scope, today=self._clock.now().date())
        return unique_steps(found)[:MAX_SOP_STEPS]

    # -- docs (WP-M08) -------------------------------------------------------

    def _read_docs(self, case: RcaCase, kb: Knowledge, trace: TraceContext) -> list[DocHit]:
        if self._docs is None:
            return []
        service = case.service
        spaces = kb.doc_spaces | frozenset(service.docs if service is not None else ())
        if not spaces:
            return []
        query = " ".join(
            part
            for part in (
                service.name if service is not None else "",
                (case.classification or "").replace("/", " ").replace("_", " "),
                case.summary,
            )
            if part
        )
        scope = DocScope(spaces, service.name if service is not None else None, "internal")
        k = self._doc_policy.top_k
        hits = self._docs.search(query, scope, k=k, today=self._clock.now().date())
        self._emit(
            trace,
            EventKind.TOOL_CALL,
            {
                "v": 1,
                "tool": "knowledge.search",
                "args": {"spaces": ",".join(sorted(spaces)), "k": str(k), "audience": "internal"},
                "truncated": False,
                "chunks": [
                    {
                        "chunk": h.chunk.id,
                        "hash": h.chunk.content_hash,
                        "version": h.chunk.meta.version,
                        "stale": h.stale,
                    }
                    for h in hits
                ],
            },
        )
        return hits

    def _doc_steps(
        self, kb: Knowledge, plan: Sequence[PlanStep], suggested: Sequence[str]
    ) -> list[PlanStep]:
        """Probes for the hypotheses docs suggest that the plan doesn't test yet."""
        planned = {step.hypothesis for step in plan}
        steps: list[PlanStep] = []
        for hypothesis in suggested:
            if hypothesis in planned:
                continue
            spec, check = kb.probes[hypothesis]
            steps.append(PlanStep(f"doc-{hypothesis}", hypothesis, spec.tool, spec.args, check))
        return steps

    # -- planning ------------------------------------------------------------

    def _proposed_plan(
        self, case: RcaCase, budget: Budget, trace: TraceContext, guidance: str = ""
    ) -> list[PlanStep]:
        ids = self._kb.for_case(case).hypothesis_ids
        proposed: list[str] = []
        if budget.can_spend(PROPOSE_TOKENS):
            budget.tokens += PROPOSE_TOKENS
            got = self._llm.structured(
                SlotName.PROPOSE_HYPOTHESES,
                {
                    "hypothesis_ids": ", ".join(ids),
                    "max_hypotheses": str(budget.max_hypotheses),
                    "service": case.service.name if case.service else "unknown",
                    "classification": case.classification or "unknown",
                    "severity": case.severity or "unknown",
                    "incident": case.summary or "(no ticket text)",
                    "guidance": guidance,
                },
                HypothesisSet,
                trace,
            )
            proposed = [h for h in (got.hypotheses if got else []) if h in ids]
        ordered, zeroed = order_by_prior(proposed, self._prior, freeze=self._freeze)
        if zeroed:
            self._emit(
                trace,
                EventKind.PRIOR_ZEROED,
                {"v": 1, "case_id": case.id, "hypothesis": CHANGE_HYPOTHESIS, "why": "freeze"},
            )
        plan: list[PlanStep] = []
        for hypothesis in ordered[: budget.max_hypotheses]:
            probe = self._kb.for_case(case).probes.get(hypothesis)
            if probe is None:
                self._decision(trace, case, None, f"no_probe:{hypothesis}")
                continue
            spec, check = probe
            plan.append(PlanStep(f"probe-{hypothesis}", hypothesis, spec.tool, spec.args, check))
        return plan

    # -- steps ---------------------------------------------------------------

    def check_now(self, case: RcaCase, hypothesis: str) -> bool | None:
        """ADR-0027: run ``hypothesis``'s pack probe now (``None``: it couldn't run).

        A recovery step's verification: the cause's check no longer holding.
        Audited like any RCA step, on the case's trace.
        """
        probe = self._kb.for_case(case).probes.get(hypothesis)
        if probe is None:
            return None
        spec, check = probe
        step = PlanStep(f"verify-{hypothesis}", hypothesis, spec.tool, spec.args, check)
        trace = TraceContext(case.tenant_id, case.trace_id, f"verify_{case.id}")
        found = self._run_step(case, step, Budget(max_tool_calls=1), trace)
        return found.step.ok if found.step.ran else None

    def _run_step(
        self, case: RcaCase, step: PlanStep, budget: Budget, trace: TraceContext
    ) -> Evidence:
        def failed(why: str) -> Evidence:
            result = StepResult(step.step_id, step.hypothesis, ran=False, ok=False, why=why)
            self._step_event(trace, case, step, result)
            return Evidence(result, step.tool, None)

        if step.tool not in self._tools.names:
            return failed(f"tool {step.tool} is not registered (§5.5)")
        if case.service is None:
            return failed("the case has no catalog service to bind arguments from")
        budget.tool_calls += 1
        try:
            out = self._tools.call(step.tool, step.args, case.service, trace)
        except (ToolError, DomainValidationError) as exc:
            return failed(f"tool call failed: {str(exc)[:160]}")
        try:
            ok, why = step.check.is_satisfied_by(
                out.data, case.service.model_dump(mode="json"), case.as_cel()
            )
        except CheckUnevaluated as exc:
            return failed(str(exc)[:200])
        result = StepResult(step.step_id, step.hypothesis, ran=True, ok=ok, why=why)
        self._step_event(trace, case, step, result)
        return Evidence(result, step.tool, dict(out.data))

    # -- entailment (§5.4) ---------------------------------------------------

    def _entail(
        self,
        claims: Sequence[Claim],
        evidence: Sequence[Evidence],
        budget: Budget,
        trace: TraceContext,
    ) -> None:
        by_step = {e.step.step_id: e.result for e in evidence}
        self._entail_against(claims, by_step, budget, trace)

    def _entail_against(
        self,
        claims: Sequence[Claim],
        by_id: Mapping[str, object],
        budget: _Spend,
        trace: TraceContext,
    ) -> None:
        started = self._clock.now()
        for index, claim in enumerate(claims):
            elapsed = (self._clock.now() - started).total_seconds()
            cited = [by_id[s] for s in claim.cites if s in by_id]
            variables = entail_variables(claim.text, cited)
            cost = ENTAIL_BASE_TOKENS + len(variables["evidence"]) // 4
            verdict = None
            if (
                index < self._max_claims
                and elapsed < self._entail_budget_s
                and budget.can_spend(cost)
            ):
                budget.tokens += cost
                got = self._llm.structured(SlotName.ENTAIL, variables, Entailment, trace)
                verdict = got.verdict if got else None
            apply_verdict(claim, verdict)

    # -- events --------------------------------------------------------------

    def _step_event(
        self, trace: TraceContext, case: RcaCase, step: PlanStep, result: StepResult
    ) -> None:
        self._emit(
            trace,
            EventKind.RCA_STEP,
            {
                "v": 1,
                "case_id": case.id,
                "step": step.step_id,
                "hypothesis": step.hypothesis,
                "tool": step.tool,
                "status": "ok" if result.ok else ("not_ok" if result.ran else "not_run"),
                "why": result.why[:300],
            },
        )

    def _decision(
        self, trace: TraceContext, case: RcaCase, outcome: str | None, reason: str
    ) -> None:
        self._emit(
            trace,
            EventKind.DECISION,
            {"v": 1, "stage": "rca", "case_id": case.id, "outcome": outcome, "reason": reason},
        )

    def _emit(self, trace: TraceContext, kind: EventKind, payload: dict[str, object]) -> None:
        event_id = self._ids.new(IdPrefix.EVENT)
        self._events.append(
            Event(
                id=event_id,
                tenant_id=trace.tenant_id,
                trace_id=trace.trace_id,
                span_id=f"rca_{event_id}",
                parent_span_id=None,
                kind=kind,
                actor="agent",
                payload=payload,
                ts=self._clock.now(),
            )
        )


class BufferedEvents:
    """Holds RCA events until ``RcaJob.save`` writes them with the artifact.

    RCA calls tools over the network; buffering keeps the database
    transaction short (one write per case, not one held across tool calls).
    """

    def __init__(self) -> None:
        self._held: list[Event] = []

    def append(self, event: Event) -> None:
        self._held.append(event)

    def drain(self) -> list[Event]:
        held, self._held = self._held, []
        return held


def _doc_claims(hits: Sequence[DocHit], ran: Collection[str], supported: str | None) -> list[Claim]:
    """A doc's suggestion no check confirmed: guidance, never a supported claim."""
    claims: list[Claim] = []
    for hit in hits:
        for hypothesis in hit.chunk.meta.hypotheses:
            if hypothesis == supported or hit.stale:
                continue
            tested = "checked, not confirmed" if hypothesis in ran else "not checked"
            claims.append(
                Claim(
                    text=(f"documented guidance ({hit.chunk.meta.title}): {hypothesis} ({tested})"),
                    cites=[hit.chunk.id],
                    tags={"documented_guidance", "speculation"},
                )
            )
    return claims


def _guidance_refs(hits: Sequence[DocHit], suggested: Sequence[str]) -> list[dict[str, object]]:
    return [
        {
            **hit.ref(),
            "suggests": [h for h in hit.chunk.meta.hypotheses if h in suggested and not hit.stale],
        }
        for hit in hits
    ]


def _spent(budget: Budget) -> dict[str, int]:
    return {"tool_calls": budget.tool_calls, "tokens": budget.tokens}


class _UoW(Protocol):
    @property
    def connection(self) -> sa.Connection: ...

    def commit(self) -> None: ...

    def __enter__(self) -> Self: ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None: ...


#: WP-O6c: the safe defaults shadow still runs RCA on: the case has a label and a
#: service, and is held back only until readiness and calibration catch up.
PROVE_LIVE_REASONS = frozenset(
    {"class-not-ready", "low-calibrated-score", "unconfirmed-high-severity"}
)

#: WP-M05: how much redacted incident text the planner sees.
_SUMMARY_CHARS = 1500
_CANDIDATES = (
    "SELECT c.id, c.trace_id, c.service, c.classification, c.severity, c.origin, "
    "c.opened_ts, c.decision_json, c.external_id, d.text AS summary FROM cases c "
    "LEFT JOIN kb_docs d ON d.tenant_id = c.tenant_id AND d.ref = c.id "
    "WHERE c.tenant_id = :t AND c.status <> 'resolved' "
    "AND NOT EXISTS (SELECT 1 FROM rca_artifacts r WHERE r.case_id = c.id) "
    "AND NOT EXISTS (SELECT 1 FROM cases o WHERE o.group_id = c.group_id "
    "AND (o.opened_ts < c.opened_ts OR (o.opened_ts = c.opened_ts AND o.id < c.id))) "
    "ORDER BY c.opened_ts, c.id"
)
_ONE_CASE = (
    "SELECT c.id, c.trace_id, c.service, c.classification, c.severity, c.origin, "
    "c.opened_ts, c.decision_json, c.external_id, d.text AS summary FROM cases c "
    "LEFT JOIN kb_docs d ON d.tenant_id = c.tenant_id AND d.ref = c.id "
    "WHERE c.tenant_id = :t AND c.id = :c"
)
_INSERT = (
    "INSERT INTO rca_artifacts (id, tenant_id, case_id, outcome, artifact_json, created_ts) "
    "VALUES (:id, :t, :c, :o, :a, :ts)"
)


def entail_variables(claim: str, cited: Sequence[object]) -> dict[str, str]:
    """The ``entail`` slot's variables for one claim, as RCA sends them (BL-039 reuses it)."""
    return {
        "claim": claim,
        "evidence": json.dumps(list(cited), sort_keys=True, default=str)[:_EVIDENCE_CHARS],
    }


class _Gate(Protocol):
    def submit(
        self,
        case_id: str,
        spec: ActionSpec,
        trace: TraceContext,
        *,
        evidence: AutoEvidence | None = None,
    ) -> Proposal | Skipped: ...


class _Runbooks(Protocol):
    """``RunbookSteps.start`` (ADR-0027): joins the artifact's unit of work."""

    def start(
        self, case_id: str, trace_id: str, matches: Sequence[SopMatch], artifact_id: str
    ) -> int: ...


class RcaJob:
    """``rca.run``: RCA-lite for open, ``rca: lite``-routed cases; group leads only.

    ``prove_live`` (WP-O6c): also a case safe-defaulted with a label it couldn't
    route on yet (:data:`PROVE_LIVE_REASONS`). Its artifact is how a class whose
    evidence can't be replayed gets proven: readiness reads it once the case
    resolves (``app.live_proof``). In assisted mode (ADR-0027, the maintainer's
    decision of 2026-12-01) such a *held* case proposes only its recovery
    runbook's steps, each one approved by a person after its dry run: no note
    step, no page note, and no auto grant applies to it.
    """

    def __init__(  # noqa: PLR0913 — the ports plus the routing view
        self,
        *,
        uow: _UoW,
        service: RcaService,
        catalog: CatalogView,
        buffer: BufferedEvents,
        events: EventSink,
        lite_routes: Collection[str],
        default_budget: RcaBudget,
        ids: IdGenerator,
        clock: Clock,
        tenant_id: str,
        max_per_run: int = 10,
        gate: _Gate | None = None,
        prove_live: bool = False,
        runbooks: _Runbooks | None = None,
        ticket_system: TicketSystem = TICKET_SYSTEM,
    ) -> None:
        self._uow = uow
        self._gate = gate
        self._prove = prove_live
        #: ADR-0027: the recovery steps of the SOPs that apply, one at a time.
        self._runbooks = runbooks
        self._service = service
        self._services = {s.name: s for s in catalog.services}
        self._buffer = buffer
        self._events = events
        self._lite = frozenset(lite_routes)
        self._default = default_budget
        self._ids = ids
        self._clock = clock
        #: ADR-0032: the connector the SOP steps' targets name.
        self._ticket_system = ticket_system
        self._tenant = tenant_id
        self._max = max_per_run

    def due(self) -> list[RcaCase]:
        if not self._lite and not self._prove:
            return []
        with self._uow:
            conn = self._uow.connection
            rows = conn.execute(sa.text(_CANDIDATES), {"t": self._tenant}).mappings().all()
            out: list[RcaCase] = []
            for row in rows:
                decision = json.loads(row["decision_json"] or "{}")
                lite = (
                    decision.get("outcome") == "routed" and decision.get("route_id") in self._lite
                )
                unready = self._prove and decision.get("reason") in PROVE_LIVE_REASONS
                if not (lite or unready):
                    continue
                out.append(self._case(row, held=not lite))
                if len(out) >= self._max:
                    break
        return out

    def _case(self, row: sa.RowMapping, *, held: bool = False) -> RcaCase:
        return RcaCase(
            id=str(row["id"]),
            tenant_id=self._tenant,
            trace_id=str(row["trace_id"]),
            service=self._services.get(row["service"] or ""),
            classification=row["classification"],
            severity=row["severity"],
            origin=str(row["origin"]),
            opened_ts=int(row["opened_ts"]),
            summary=str(row["summary"] or "")[:_SUMMARY_CHARS],
            external_id=row["external_id"],
            held=held,
        )

    def check_now(self, case_id: str, hypothesis: str) -> bool | None:
        """ADR-0027: ``hypothesis``'s probe on an open case, now (its events recorded)."""
        with self._uow:
            row = (
                self._uow.connection.execute(sa.text(_ONE_CASE), {"t": self._tenant, "c": case_id})
                .mappings()
                .first()
            )
            if row is None:
                return None
            self._buffer.drain()
            holds = self._service.check_now(self._case(row), hypothesis)
            for event in self._buffer.drain():
                self._events.append(event)
            self._uow.commit()
        return holds

    def run_once(self) -> int:
        done = 0
        for case in self.due():
            self._buffer.drain()
            artifact = self._service.run(case, self._service.budget_for(case, self._default))
            self.save(case, artifact)
            done += 1
        return done

    def save(self, case: RcaCase, artifact: RcaArtifact) -> str:
        artifact_id = self._ids.new(IdPrefix.RCA)
        with self._uow:
            for event in self._buffer.drain():
                self._events.append(event)
            self._uow.connection.execute(
                sa.text(_INSERT),
                {
                    "id": artifact_id,
                    "t": self._tenant,
                    "c": case.id,
                    "o": artifact.outcome,
                    "a": json.dumps(artifact.as_dict(), sort_keys=True),
                    "ts": int(self._clock.now().astimezone(UTC).timestamp()),
                },
            )
            # A held case: a person owns it, so only recovery steps they approve.
            pending, auto = (
                (0, 0) if case.held else self._propose_sop_steps(case, artifact, artifact_id)
            )
            if self._gate is not None and self._runbooks is not None and artifact.sop_steps:
                pending += self._runbooks.start(
                    case.id, case.trace_id, artifact.sop_steps, artifact_id
                )
            if not case.held:
                self._enrich_page(case, artifact, pending, auto)
            self._uow.commit()
        return artifact_id

    def _propose_sop_steps(
        self, case: RcaCase, artifact: RcaArtifact, artifact_id: str
    ) -> tuple[int, int]:
        """ADR-0014: each applicable SOP step through the gate, in the artifact's UoW.

        Without a gate (shadow mode), the steps stay in the artifact only.
        The gate gets the RCA's tool results as evidence, which an SOP auto
        grant's conditions read (part 2). Returns how many steps wait for a
        human, and how many an auto grant covered.
        """
        if self._gate is None or case.service is None or not case.external_id:
            return 0, 0
        pending = auto = 0
        trace = TraceContext(case.tenant_id, case.trace_id, f"rca_{case.id}")
        _, confirmed = _confirmed_by(artifact)
        evidence = AutoEvidence(
            service=case.service.name,
            positive=frozenset(e.step.hypothesis for e in artifact.evidence if e.step.ok),
            confirmed=bool(confirmed),
            rca_artifact=artifact_id,
        )
        for match in artifact.sop_steps:
            spec = sop_step_spec(
                match,
                service=case.service.name,
                external_id=case.external_id,
                integration=case.service.paging_integration,
                system=self._ticket_system,
            )
            if spec is None:
                continue
            payload = {**spec.payload, "rca_artifact": artifact_id}
            proposal = self._gate.submit(
                case.id,
                spec.model_copy(update={"payload": payload}),
                trace,
                # ADR-0034: an SOP auto grant covers a step only for a proven cause; until
                # then the gate gets no evidence, so the step waits for a person.
                evidence=evidence if artifact.sop_proven else None,
            )
            if not isinstance(proposal, Proposal):
                continue
            if proposal.status is ProposalStatus.PENDING_APPROVAL:
                pending += 1
            else:
                auto += 1
        return pending, auto

    def _enrich_page(
        self, case: RcaCase, artifact: RcaArtifact, sop_pending: int, sop_auto: int
    ) -> None:
        """BL-040: the RCA result on the case's open page, when a check ran (assisted mode)."""
        service = case.service
        if self._gate is None or service is None or not case.external_id:
            return
        if not service.paging_integration or not any(e.step.ran for e in artifact.evidence):
            return
        lead, confirmed = _confirmed_by(artifact)
        spec = rca_page_spec(
            case_id=case.id,
            service=service.name,
            external_id=case.external_id,
            integration=service.paging_integration,
            outcome=artifact.outcome,
            supported=lead.step.hypothesis if lead is not None else None,
            confirmed_by=confirmed,
            tested=[e.step.hypothesis for e in artifact.evidence if e.step.ran],
            sop_pending=sop_pending,
            sop_auto=sop_auto,
            oncall=self._oncall(case, service),
        )
        trace = TraceContext(case.tenant_id, case.trace_id, f"rca_{case.id}")
        self._gate.submit(case.id, spec, trace)

    def _oncall(self, case: RcaCase, service: ServiceEntry) -> list[str]:
        """BL-040: who is on call for the service, as ``oncall.who`` reads it; none on failure.

        The lookup is an audited tool call on the case's trace. Names are data
        from the paging provider, cut to a length and to the first escalation
        levels, never model text.
        """
        tools = self._service.tools
        if not service.oncall_schedule or "oncall.who" not in tools.names:
            return []
        trace = TraceContext(case.tenant_id, case.trace_id, f"oncall_{case.id}")
        try:
            result = tools.call(
                "oncall.who", {"schedule": "$service.oncall_schedule"}, service, trace
            )
        except (ToolError, DomainValidationError):
            return []
        people = result.data.get("oncall")
        rows = [p for p in people if isinstance(p, Mapping)] if isinstance(people, list) else []
        rows.sort(key=_level)
        names = []
        for row in rows:
            name = " ".join(str(row.get("name") or "").split())[:_ONCALL_NAME]
            if name and name not in names:
                names.append(name)
        return names[:_ONCALL_SHOWN]


#: BL-040: at most this many on-call names, each cut to this length.
_ONCALL_SHOWN = 2
_ONCALL_NAME = 80


def _level(row: Mapping[str, object]) -> int:
    """An on-call row's escalation level; unknown sorts last."""
    level = row.get("level")
    return level if isinstance(level, int) else 99


def _confirmed_by(artifact: RcaArtifact) -> tuple[Evidence | None, list[str]]:
    """The supported step, and the tools its sendable (``entail``-passed) claims cite."""
    by_step = {e.step.step_id: e for e in artifact.evidence}
    lead = by_step.get(artifact.supported_by or "")
    tools = sorted(
        {
            by_step[c].tool
            for claim in artifact.claims
            if claim.sendable and lead is not None and lead.step.step_id in claim.cites
            for c in claim.cites
            if c in by_step
        }
    )
    return lead, tools


def lite_route_ids(routes: Mapping[str, str]) -> frozenset[str]:
    """Route ids whose ``rca`` is ``lite``, from ``{route_id: rca}``."""
    return frozenset(rid for rid, rca in routes.items() if rca == "lite")


__all__ = [
    "PROVE_LIVE_REASONS",
    "Budget",
    "BufferedEvents",
    "DocPolicy",
    "Entailment",
    "Evidence",
    "HypothesisSet",
    "Knowledge",
    "PlanStep",
    "RcaArtifact",
    "RcaCase",
    "RcaJob",
    "RcaService",
    "entail_variables",
    "lite_route_ids",
]
