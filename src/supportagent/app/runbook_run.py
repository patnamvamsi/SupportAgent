"""Recovery runbooks, one verified step at a time (ADR-0027 §3, WP-217).

When RCA supports a cause an SOP covers, :meth:`RunbookSteps.start` proposes the
SOP's **first** recovery step only, with its dry run (the container's state now
and the exact operation). Nothing runs until a person approves it.

The ``runbook.advance`` job (:meth:`RunbookSteps.advance`) follows each proposed
step:

- its proposal rejected, expired or superseded: the runbook **stops** there;
- its outbox row failed (a precondition no longer held, the proxy refused): the
  step **failed**;
- it ran: the step is **verified** once its effect is visible (the container
  restarted, stopped or started) and its extra check holds (the case's alert
  resolved, or the named pack check no longer holds). Then the next step is
  proposed, with a fresh dry run. A step not verified within
  :data:`~supportagent.domain.runbook_run.VERIFY_WITHIN_S` **failed**, and the
  case goes to a person (``human_owned``): the agent never carries on past a
  step it can't show worked.

A runbook whose SOP changed since its first step stops: a person approved that
text, not the new one.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from types import TracebackType
from typing import Protocol, Self

import sqlalchemy as sa

from supportagent.app.propose import recovery_step_spec
from supportagent.domain.errors import DomainValidationError, ExternalServiceError
from supportagent.domain.events import EventKind
from supportagent.domain.ids import IdPrefix
from supportagent.domain.kinds import TWO_PERSON_KINDS, ActionKind
from supportagent.domain.knowledge import DocMeta
from supportagent.domain.lifecycle import CaseEvent, CaseStatus, next_status
from supportagent.domain.model.action import ActionSpec
from supportagent.domain.model.catalog import CatalogView
from supportagent.domain.model.event import Event
from supportagent.domain.model.proposal import Proposal, Skipped
from supportagent.domain.runbook_run import VERIFY_WITHIN_S, ContainerState, done
from supportagent.domain.sop import VERIFY_ALERT_RESOLVED, VERIFY_CHECK_PREFIX, Sop, SopMatch
from supportagent.domain.trace import TraceContext
from supportagent.ports.clock import Clock
from supportagent.ports.control import ContainerControl
from supportagent.ports.events import EventSink
from supportagent.ports.idgen import IdGenerator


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


class _Gate(Protocol):
    def submit(self, case_id: str, spec: ActionSpec, trace: TraceContext) -> Proposal | Skipped: ...


#: ``(case_id, hypothesis) -> holds``: the pack probe run now (``None``: couldn't tell).
ProbeCheck = Callable[[str, str], bool | None]
#: The SOP docs as they are now: ``(meta, sop, stale)``.
SopDocs = Callable[[], Sequence[tuple[DocMeta, Sop, bool]]]

_OPEN = (
    "SELECT rs.id, rs.case_id, rs.sop_doc, rs.sop_hash, rs.step_id, rs.created_ts, "
    "rs.executed_ts, p.status AS proposal_status, p.action_kind, p.payload_json, "
    "c.trace_id, c.status AS case_status, o.status AS outbox_status, o.done_at_ts, "
    "o.last_error FROM runbook_steps rs "
    "JOIN proposals p ON p.id = rs.proposal_id "
    "JOIN cases c ON c.id = rs.case_id "
    "LEFT JOIN approvals a ON a.proposal_id = p.id AND a.status = 'approved' "
    "LEFT JOIN outbox o ON o.approval_id = a.id "
    "WHERE rs.tenant_id = :t AND rs.status = 'proposed' ORDER BY rs.created_ts, rs.id"
)
_ENDED = ("rejected", "expired", "superseded")


class RunbookSteps:
    def __init__(  # noqa: PLR0913 — the gate, the credential, the knowledge and the ports
        self,
        *,
        uow: _UoW,
        gate: _Gate | None,
        control: ContainerControl | None,
        catalog: CatalogView,
        sops: SopDocs,
        clock: Clock,
        ids: IdGenerator,
        events: EventSink,
        tenant_id: str,
        probe: ProbeCheck | None = None,
        verify_within_s: int = VERIFY_WITHIN_S,
    ) -> None:
        self._uow = uow
        self._gate = gate
        self._control = control
        self._catalog = catalog
        self._sops = sops
        self._clock = clock
        self._ids = ids
        self._events = events
        self._tenant = tenant_id
        self._probe = probe
        self._within = verify_within_s

    # --- starting ---------------------------------------------------------------

    def start(
        self, case_id: str, trace_id: str, matches: Sequence[SopMatch], artifact_id: str
    ) -> int:
        """Propose the first recovery step of each SOP in ``matches``; returns how many."""
        firsts: dict[str, SopMatch] = {}
        for match in matches:
            if match.step.recovery and match.doc_id not in firsts:
                firsts[match.doc_id] = match
        proposed = 0
        with self._uow:
            for match in firsts.values():
                proposed += self._propose(case_id, trace_id, match, artifact_id)
            self._uow.commit()
        return proposed

    def _propose(self, case_id: str, trace_id: str, match: SopMatch, artifact_id: str) -> int:
        trace = TraceContext(self._tenant, trace_id, f"runbook_{match.doc_id}_{match.step.id}")
        why = self._blocked(match)
        state: ContainerState | None = None
        container = ""
        if why is None:
            entry = self._catalog.service(match.step.target or "")
            container = entry.container if entry is not None and entry.container else ""
            try:
                state = self._control.state(container) if self._control is not None else None
            except ExternalServiceError as exc:
                why = f"couldn't read {container}: {str(exc)[:160]}"
        if why is not None or state is None or self._gate is None:
            self._note(trace, case_id, match, "runbook_blocked", why or "no gate")
            return 0
        spec = recovery_step_spec(match, container=container, state=state)
        spec = spec.model_copy(update={"payload": {**spec.payload, "rca_artifact": artifact_id}})
        try:
            proposal = self._gate.submit(case_id, spec, trace)
        except DomainValidationError as exc:
            self._note(trace, case_id, match, "runbook_blocked", str(exc)[:200])
            return 0
        if not isinstance(proposal, Proposal):
            self._note(trace, case_id, match, "runbook_blocked", "a person owns the case")
            return 0
        self._uow.connection.execute(
            sa.text(
                "INSERT INTO runbook_steps (id, tenant_id, case_id, proposal_id, sop_doc, "
                "sop_hash, step_id, status, created_ts) VALUES (:id, :t, :c, :p, :d, :h, :s, "
                "'proposed', :ts)"
            ),
            {
                "id": self._ids.new(IdPrefix.RUNBOOK_STEP),
                "t": self._tenant,
                "c": case_id,
                "p": proposal.id,
                "d": match.doc_id,
                "h": match.content_hash,
                "s": match.step.id,
                "ts": int(self._clock.now().timestamp()),
            },
        )
        return 1

    def _blocked(self, match: SopMatch) -> str | None:
        """Why this step can't be proposed here, if it can't."""
        if match.step.kind in TWO_PERSON_KINDS:
            return "it needs two approvers, and the two-person rule isn't enforced yet (WP-218)"
        if self._control is None:
            return "no container control credential is bound (ADR-0027 §4)"
        entry = self._catalog.service(match.step.target or "")
        if entry is None:
            return f"{match.step.target!r} isn't a catalog service"
        if not entry.container:
            return f"the catalog names no container for {entry.name!r}"
        return None

    # --- following ----------------------------------------------------------------

    def advance(self) -> int:
        """Follow every proposed step once; returns how many changed state."""
        changed = 0
        with self._uow:
            rows = list(
                self._uow.connection.execute(sa.text(_OPEN), {"t": self._tenant}).mappings()
            )
            for row in rows:
                changed += self._follow(row)
            self._uow.commit()
        return changed

    def _follow(self, row: sa.RowMapping) -> int:
        now = self._clock.now()
        if row["proposal_status"] in _ENDED:
            return self._end(row, "stopped", f"its proposal was {row['proposal_status']}")
        if row["outbox_status"] == "failed":
            return self._end(row, "failed", str(row["last_error"] or "the step failed")[:300])
        if row["outbox_status"] != "done" or row["done_at_ts"] is None:
            return 0
        executed = int(row["done_at_ts"])
        if row["executed_ts"] is None:
            self._uow.connection.execute(
                sa.text("UPDATE runbook_steps SET executed_ts = :e WHERE id = :id"),
                {"e": executed, "id": row["id"]},
            )
        payload = json.loads(row["payload_json"])
        held, why = self._verified(row, payload, executed)
        if held:
            self._end(row, "verified", why)
            self._next(row, payload)
            return 1
        if int(now.timestamp()) - executed > self._within:
            self._end(row, "failed", f"not verified within {self._within} s: {why}")
            self._hand_over(row, now)
            return 1
        return 0

    def _verified(  # noqa: PLR0911 — each way a step's effect isn't shown yet
        self, row: sa.RowMapping, payload: Mapping[str, object], executed: int
    ) -> tuple[bool, str]:
        dry = payload.get("dry_run")
        if self._control is None or not isinstance(dry, Mapping):
            return False, "no container control to read the state with"
        kind = ActionKind(str(row["action_kind"]))
        container = str(dry.get("container"))
        try:
            state = self._control.state(container)
        except ExternalServiceError as exc:
            return False, f"couldn't read {container}: {str(exc)[:120]}"
        if not done(kind, dry, state):
            return False, f"{container} isn't {_EFFECT[kind]} yet"
        verify = payload.get("verify")
        if verify == VERIFY_ALERT_RESOLVED:
            if not self._alert_resolved(str(row["trace_id"]), executed):
                return False, "the case's alert hasn't resolved"
            return True, f"{container} {_EFFECT[kind]}; the alert resolved"
        if isinstance(verify, str) and verify.startswith(VERIFY_CHECK_PREFIX):
            hypothesis = verify.removeprefix(VERIFY_CHECK_PREFIX)
            holds = self._probe(str(row["case_id"]), hypothesis) if self._probe else None
            if holds is None:
                return False, f"couldn't run the {hypothesis} check"
            if holds:
                return False, f"the {hypothesis} check still holds"
            return True, f"{container} {_EFFECT[kind]}; {hypothesis} no longer holds"
        return True, f"{container} {_EFFECT[kind]}"

    def _alert_resolved(self, trace_id: str, since_ts: int) -> bool:
        found = self._uow.connection.execute(
            sa.text(
                "SELECT 1 FROM events WHERE tenant_id = :t AND trace_id = :tr "
                "AND span_id LIKE 'alert_resolved_%' AND ts_ms >= :since LIMIT 1"
            ),
            {"t": self._tenant, "tr": trace_id, "since": since_ts * 1000},
        ).first()
        return found is not None

    def _next(self, row: sa.RowMapping, payload: Mapping[str, object]) -> None:
        """Propose the step after this one, from the SOP as approved (same hash)."""
        doc, step_id = str(row["sop_doc"]), str(row["step_id"])
        trace = TraceContext(self._tenant, str(row["trace_id"]), f"runbook_{doc}_{step_id}")
        found = next(
            (
                (meta, sop)
                for meta, sop, stale in self._sops()
                if meta.doc_id == doc and sop.digest == row["sop_hash"] and not stale
            ),
            None,
        )
        if found is None:
            self._event(
                trace, str(row["case_id"]), "runbook_stopped", "the SOP changed or went stale"
            )
            return
        meta, sop = found
        ids = [s.id for s in sop.steps]
        later = (
            [s for s in sop.steps[ids.index(step_id) + 1 :] if s.recovery] if step_id in ids else []
        )
        if not later:
            self._event(trace, str(row["case_id"]), "runbook_done", f"{doc}: every step verified")
            return
        match = SopMatch(
            meta.doc_id, meta.title, meta.version, meta.url, sop.digest,
            str(payload.get("hypothesis") or ""), later[0],
        )  # fmt: skip
        self._propose(str(row["case_id"]), str(row["trace_id"]), match,
                      str(payload.get("rca_artifact") or ""))  # fmt: skip

    def _end(self, row: sa.RowMapping, status: str, reason: str) -> int:
        self._uow.connection.execute(
            sa.text(
                "UPDATE runbook_steps SET status = :s, reason = :r, decided_ts = :ts "
                "WHERE id = :id AND status = 'proposed'"
            ),
            {"s": status, "r": reason, "ts": int(self._clock.now().timestamp()), "id": row["id"]},
        )
        trace = TraceContext(
            self._tenant, str(row["trace_id"]), f"runbook_{row['sop_doc']}_{row['step_id']}"
        )
        self._event(trace, str(row["case_id"]), f"runbook_step_{status}", reason)
        return 1

    def _hand_over(self, row: sa.RowMapping, now: datetime) -> None:
        """A step that didn't verify: a person owns the case from here (ARCH §6.2)."""
        try:
            after = next_status(CaseStatus(str(row["case_status"])), CaseEvent.HUMAN_TAKEOVER)
        except (DomainValidationError, ValueError):
            return
        self._uow.connection.execute(
            sa.text("UPDATE cases SET status = :s WHERE id = :id AND status = :cur"),
            {"s": after.value, "id": row["case_id"], "cur": row["case_status"]},
        )

    def _note(
        self, trace: TraceContext, case_id: str, match: SopMatch, transition: str, why: str
    ) -> None:
        self._event(trace, case_id, transition, f"{match.doc_id}/{match.step.id}: {why}")

    def _event(self, trace: TraceContext, case_id: str, transition: str, why: str) -> None:
        self._events.append(
            Event(
                id=self._ids.new(IdPrefix.EVENT),
                tenant_id=self._tenant,
                trace_id=trace.trace_id,
                span_id=trace.span_id,
                parent_span_id=None,
                kind=EventKind.GATE,
                actor="agent",
                payload={"v": 1, "case_id": case_id, "transition": transition, "why": why},
                ts=self._clock.now(),
            )
        )


_EFFECT: Mapping[ActionKind, str] = {
    ActionKind.SERVICE_RESTART: "restarted",
    ActionKind.SERVICE_STOP: "stopped",
    ActionKind.SERVICE_START: "running",
}


__all__ = ["ProbeCheck", "RunbookSteps", "SopDocs"]
