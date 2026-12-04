"""``comms.team_updates`` (ADR-0033, BL-033): the team kept current on a cadence.

For each open case whose route names a team update, one work note per due
slot (one per full cadence since the case opened) is proposed through the
gate, like triage's work notes. The service's ``work_note`` setup grant
covers it; without one, or on an approval-only connector (BL-053), it waits
for a person. The outbox trigger and INV-01 are unchanged: this is the grant
path, never a plan.

It stops by itself: a resolved case, or one a person took over
(``human_owned``), gets no more; a revoked grant leaves each to a person.
The text is a fixed template over case facts (status, labels, the RCA's
outcome and cause id), never model text. Only the latest due slot is
proposed: a worker that was down doesn't send a backlog of updates.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from types import TracebackType
from typing import Any, Protocol, Self

import sqlalchemy as sa

from supportagent.app.propose import TICKET_SYSTEM
from supportagent.domain.comms import TeamUpdateSpec, render, team_update_due
from supportagent.domain.hashing import canonical_json
from supportagent.domain.kinds import ActionKind
from supportagent.domain.model.action import ActionSpec, TargetRef, TicketSystem
from supportagent.domain.model.proposal import Proposal
from supportagent.domain.scopes import service_scope
from supportagent.domain.trace import TraceContext
from supportagent.ports.clock import Clock

_OPEN = (
    "SELECT id, service, classification, severity, status, opened_ts, decision_json, "
    "trace_id, external_id FROM cases WHERE tenant_id = :t "
    "AND status NOT IN ('resolved', 'human_owned') AND external_id IS NOT NULL"
)


class _UoW(Protocol):
    @property
    def connection(self) -> sa.Connection: ...

    def __enter__(self) -> Self: ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None: ...


class _Gate(Protocol):
    def submit(self, case_id: str, spec: ActionSpec, trace: TraceContext) -> object: ...


class TeamUpdateJob:
    def __init__(  # noqa: PLR0913 — the ports, the routes' updates and their templates
        self,
        *,
        uow: _UoW,
        gate: _Gate,
        clock: Clock,
        tenant_id: str,
        routes: Mapping[str, str],
        specs: Mapping[str, TeamUpdateSpec],
        templates: Mapping[str, str],
        ticket_system: TicketSystem = TICKET_SYSTEM,
    ) -> None:
        self._uow = uow
        self._gate = gate
        self._clock = clock
        self._tenant = tenant_id
        #: route id -> the team update it names
        self._routes = dict(routes)
        self._specs = dict(specs)
        self._templates = dict(templates)
        self._system: TicketSystem = ticket_system

    def run_once(self) -> int:
        """Propose each due update; how many proposals the gate accepted."""
        if not self._routes:
            return 0
        now = self._clock.now()
        with self._uow:
            cases = [
                dict(r)
                for r in self._uow.connection.execute(
                    sa.text(_OPEN), {"t": self._tenant}
                ).mappings()
            ]
        made = 0
        for case in cases:
            route = _route_id(case.get("decision_json"))
            name = self._routes.get(route or "")
            spec = self._specs.get(name or "")
            if name is None or spec is None or not case.get("service"):
                continue
            opened = datetime.fromtimestamp(int(case["opened_ts"]), UTC)
            slot = team_update_due(now, opened, spec.cadence_minutes)
            if slot is None or self._proposed(str(case["id"]), f"{name}:{slot}"):
                continue
            text = self._text(case, spec, now, opened, slot)
            action = ActionSpec(
                kind=ActionKind.WORK_NOTE,
                target=TargetRef(
                    service=str(case["service"]), system=self._system, ref=str(case["external_id"])
                ),
                scope=service_scope(str(case["service"]), ActionKind.WORK_NOTE),
                payload={
                    "template_id": spec.template_id,
                    "text": text,
                    "team_update": f"{name}:{slot}",
                },
            )
            trace = TraceContext(self._tenant, str(case["trace_id"]), f"team_update_{slot}")
            if isinstance(self._gate.submit(str(case["id"]), action, trace), Proposal):
                made += 1
        return made

    def _proposed(self, case_id: str, key: str) -> bool:
        """This slot's update was proposed already (whatever became of it)."""
        # The gate stores canonical JSON, so the key appears exactly as this renders it.
        marker = canonical_json({"team_update": key})[1:-1]
        with self._uow:
            found = self._uow.connection.execute(
                sa.text(
                    "SELECT 1 FROM proposals WHERE tenant_id = :t AND case_id = :c "
                    "AND action_kind = 'work_note' AND payload_json LIKE :m"
                ),
                {"t": self._tenant, "c": case_id, "m": f"%{marker}%"},
            ).first()
        return found is not None

    def _text(
        self,
        case: Mapping[str, Any],
        spec: TeamUpdateSpec,
        now: datetime,
        opened: datetime,
        slot: int,
    ) -> str:
        outcome, cause = self._rca(str(case["id"]))
        due = opened + timedelta(minutes=spec.cadence_minutes * (slot + 1))
        fields = {
            "service": str(case["service"]),
            "classification": str(case.get("classification") or "unclassified"),
            "severity": str(case.get("severity") or "no severity"),
            "status": str(case["status"]),
            "rca_outcome": outcome.lower().replace("_", " ") if outcome else "not run",
            "rca_cause": f", cause {cause}" if cause else "",
            "open_minutes": str(int((now - opened).total_seconds() // 60)),
            "next_update_eta": f"{due:%H:%M} UTC",
        }
        return render(self._templates[spec.template_id], fields, spec.allowed)

    def _rca(self, case_id: str) -> tuple[str | None, str | None]:
        """The latest RCA's outcome and the hypothesis its supported step checked."""
        with self._uow:
            row = self._uow.connection.execute(
                sa.text(
                    "SELECT outcome, artifact_json FROM rca_artifacts WHERE tenant_id = :t "
                    "AND case_id = :c ORDER BY created_ts DESC, id DESC LIMIT 1"
                ),
                {"t": self._tenant, "c": case_id},
            ).first()
        if row is None:
            return None, None
        try:
            artifact = json.loads(row[1] or "{}")
        except ValueError:
            return str(row[0]), None
        step = artifact.get("supported_by") if isinstance(artifact, dict) else None
        cause = next(
            (
                str(e.get("hypothesis"))
                for e in artifact.get("evidence", []) or []
                if isinstance(e, dict) and e.get("step") == step
            ),
            None,
        )
        return str(row[0]), cause


def _route_id(decision_json: object) -> str | None:
    try:
        decision = json.loads(str(decision_json)) if decision_json else {}
    except ValueError:
        return None
    route = decision.get("route_id") if isinstance(decision, dict) else None
    return str(route) if route else None


__all__ = ["TeamUpdateJob"]
