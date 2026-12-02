"""Tool onboarding (WP-302, ADR-0029): evals, trust review and approval of each bound tool.

``ToolReviews`` keeps one ``tool_reviews`` row per binding hash. It is built
with the bindings the config declares now, each as its identity
(``domain.tool_review.binding_identity``): a row for an older hash of the
same capability doesn't count. Each eval run, review, approval and
revocation is an ``onboarding`` audit event in the same transaction.

``run_evals`` calls each case through a one-tool registry, the same path RCA
reads through (argument binding, schema check, audit event), and judges the
run (``domain.tool_review.judge``).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from types import TracebackType
from typing import Protocol, Self

import sqlalchemy as sa

from supportagent.app.onboarding_audit import Action, OnboardingAudit
from supportagent.domain.errors import DomainValidationError, NotFound, ToolError
from supportagent.domain.hashing import JsonValue
from supportagent.domain.ids import IdPrefix
from supportagent.domain.model.catalog import ServiceEntry
from supportagent.domain.tool_review import (
    CaseResult,
    ReviewState,
    ToolEvalCase,
    binding_hash,
    judge,
)
from supportagent.domain.trace import TraceContext
from supportagent.ports.clock import Clock
from supportagent.ports.idgen import IdGenerator
from supportagent.ports.tools import ToolResult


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


#: ``(capability, args template, service, trace) -> result``: a registry's ``call``.
Call = Callable[[str, Mapping[str, object], ServiceEntry, TraceContext], ToolResult]


@dataclass(frozen=True, slots=True)
class ToolView:
    capability: str
    binding_hash: str
    identity: Mapping[str, JsonValue]
    state: ReviewState
    eval_report: Mapping[str, object] | None
    review_note: str | None
    reviewed_by: str | None
    approved_by: str | None

    @property
    def waiting_for(self) -> str | None:
        return self.state.waiting_for()


def run_evals(
    capability: str, cases: Sequence[ToolEvalCase], call: Call, trace: TraceContext
) -> tuple[bool, str, list[CaseResult]]:
    """Each case through ``call``; whether the run enables the binding, why, and each result."""
    results: list[CaseResult] = []
    for case in cases:
        service = ServiceEntry.model_validate({"name": "eval", **case.service})
        try:
            result = call(capability, case.args, service, trace.child(f"tool_eval_{case.id}"))
        except (ToolError, DomainValidationError) as exc:
            ok = case.kind == "fails"
            results.append(CaseResult(case.id, case.kind, ok, f"failed: {str(exc)[:160]}"))
            continue
        except Exception as exc:  # noqa: BLE001 — a crash is a failed case, never the run's
            results.append(CaseResult(case.id, case.kind, False, f"crashed: {type(exc).__name__}"))
            continue
        if case.kind == "fails":
            results.append(CaseResult(case.id, case.kind, False, "answered; it should have failed"))
            continue
        missing = [k for k in case.has if k not in result.data]
        detail = f"missing {', '.join(missing)}" if missing else "answered on schema"
        results.append(CaseResult(case.id, case.kind, not missing, detail))
    passed, why = judge(cases, results)
    return passed, why, results


class ToolReviews:
    def __init__(  # noqa: PLR0913 — the ports and the bindings the config declares
        self,
        *,
        uow: _UoW,
        clock: Clock,
        ids: IdGenerator,
        tenant_id: str,
        bindings: Mapping[str, Mapping[str, JsonValue]],
        audit: OnboardingAudit,
    ) -> None:
        self._uow = uow
        self._clock = clock
        self._ids = ids
        self._tenant = tenant_id
        self._bindings = dict(bindings)
        self._audit = audit

    # -- reading ----------------------------------------------------------------------------

    def views(self) -> list[ToolView]:
        with self._uow:
            return [self._view(self._uow.connection, c) for c in sorted(self._bindings)]

    def view(self, capability: str) -> ToolView:
        if capability not in self._bindings:
            raise NotFound(f"no binding for {capability!r} in the config")  # noqa: TRY003
        with self._uow:
            return self._view(self._uow.connection, capability)

    def enabled_hashes(self) -> frozenset[str]:
        """The hashes of the bindings that may be registered now."""
        return frozenset(v.binding_hash for v in self.views() if v.state.enabled)

    def _view(self, conn: sa.Connection, capability: str) -> ToolView:
        identity = self._bindings[capability]
        h = binding_hash(identity)
        row = (
            conn.execute(
                sa.text(
                    "SELECT eval_json, eval_passed, review_note, reviewed_by, approved_by, "
                    "revoked_ts FROM tool_reviews WHERE tenant_id = :t AND binding_hash = :h"
                ),
                {"t": self._tenant, "h": h},
            )
            .mappings()
            .first()
        )
        if row is None:
            state = ReviewState(False, False, False, False)
            return ToolView(capability, h, identity, state, None, None, None, None)
        state = ReviewState(
            evals_passed=bool(row["eval_passed"]),
            reviewed=row["reviewed_by"] is not None,
            approved=row["approved_by"] is not None,
            revoked=row["revoked_ts"] is not None,
        )
        report = json.loads(row["eval_json"]) if row["eval_json"] else None
        return ToolView(
            capability, h, identity, state, report,
            row["review_note"], row["reviewed_by"], row["approved_by"],
        )  # fmt: skip

    # -- deciding ---------------------------------------------------------------------------

    def record_eval(
        self, capability: str, *, passed: bool, why: str, results: Sequence[CaseResult], by: str
    ) -> ToolView:
        """A run's report for the binding's current hash. A failing run withdraws an approval."""
        report = {
            "passed": passed,
            "why": why,
            "cases": [
                {"id": r.id, "kind": r.kind, "passed": r.passed, "detail": r.detail}
                for r in results
            ],
        }
        return self._decide(
            capability,
            "tool_evaluated",
            by,
            {"eval_json": json.dumps(report, sort_keys=True), "eval_passed": int(passed)}
            | ({} if passed else {"approved_by": None, "approved_ts": None}),
            stamp="evaluated_ts",
            detail={"passed": passed, "why": why},
        )

    def review(self, capability: str, *, note: str, by: str) -> ToolView:
        """An admin's note on what the tool can reach and why that's acceptable."""
        if len(note.strip()) < 10:  # noqa: PLR2004 — a sentence, not a tick
            raise DomainValidationError("say what the tool can reach and why that's acceptable")  # noqa: TRY003
        return self._decide(
            capability, "tool_reviewed", by,
            {"review_note": note.strip(), "reviewed_by": by},
            stamp="reviewed_ts", detail={"note": note.strip()[:500]},
        )  # fmt: skip

    def approve(self, capability: str, *, by: str) -> ToolView:
        current = self.view(capability)
        waiting = current.state.waiting_for()
        if not current.state.evals_passed or not current.state.reviewed:
            raise DomainValidationError(f"{capability} can't be approved yet: it needs {waiting}")  # noqa: TRY003
        return self._decide(
            capability, "tool_approved", by,
            {"approved_by": by, "revoked_ts": None}, stamp="approved_ts", detail={},
        )  # fmt: skip

    def revoke(self, capability: str, *, by: str) -> ToolView:
        return self._decide(
            capability, "tool_revoked", by,
            {"approved_by": None, "approved_ts": None}, stamp="revoked_ts", detail={},
        )  # fmt: skip

    def _decide(  # noqa: PLR0913 — one decision and what it changes
        self,
        capability: str,
        action: Action,
        by: str,
        values: Mapping[str, object],
        *,
        stamp: str,
        detail: Mapping[str, object],
    ) -> ToolView:
        if capability not in self._bindings:
            raise NotFound(f"no binding for {capability!r} in the config")  # noqa: TRY003
        identity = self._bindings[capability]
        h = binding_hash(identity)
        now = int(self._clock.now().timestamp())
        with self._uow:
            conn = self._uow.connection
            exists = conn.execute(
                sa.text("SELECT 1 FROM tool_reviews WHERE tenant_id = :t AND binding_hash = :h"),
                {"t": self._tenant, "h": h},
            ).first()
            if exists is None:
                conn.execute(
                    sa.text(
                        "INSERT INTO tool_reviews (id, tenant_id, capability, binding_hash, "
                        "binding_json, updated_ts) VALUES (:id, :t, :c, :h, :b, :now)"
                    ),
                    {"id": self._ids.new(IdPrefix.EVENT), "t": self._tenant, "c": capability,
                     "h": h, "b": json.dumps(identity, sort_keys=True), "now": now},
                )  # fmt: skip
            conn.execute(
                sa.update(_ROWS)
                .where(_ROWS.c.tenant_id == self._tenant, _ROWS.c.binding_hash == h)
                .values({**values, stamp: now, "updated_ts": now})
            )
            self._audit.record(
                action,
                actor=by,
                detail={"capability": capability, "binding_hash": h, **detail},
            )
            self._uow.commit()
            return self._view(conn, capability)


#: The row a decision updates: column names fixed here, values always bound.
_ROWS = sa.table(
    "tool_reviews",
    *(
        sa.column(name)
        for name in (
            "tenant_id", "binding_hash", "eval_json", "eval_passed", "evaluated_ts",
            "review_note", "reviewed_by", "reviewed_ts", "approved_by", "approved_ts",
            "revoked_ts", "updated_ts",
        )
    ),
)  # fmt: skip


__all__ = ["Call", "ToolReviews", "ToolView", "run_evals"]
