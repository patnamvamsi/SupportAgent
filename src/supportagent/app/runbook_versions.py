"""Distilled recovery runbooks: drafts, deploy and rollback (ADR-0027 §2, ARCH §10).

:meth:`RunbookVersions.mine` reads the resolved ticketless cases whose outcome a
person recorded with the RCA's cause confirmed and recovery steps (drills and
false alarms excluded, ``domain.runbook_mine``), and writes one **draft**
``versions`` row per distilled runbook: its SOP doc, the training and holdout
cases, the holdout check (ARCH §10.1) and what validating it found.

:meth:`deploy` needs a person, a passed holdout check and a draft that still
validates (the SOP schema, its targets in the catalog with a container, and each
``check:<hypothesis>`` with a probe whose CEL compiles). The deployed version
becomes the artifact's one **active** version: RCA proposes its steps like any
SOP's. :meth:`rollback` makes the version deployed before it active again, or
none. The ``versions`` rows are the audit trail.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from types import TracebackType
from typing import Protocol, Self

import sqlalchemy as sa
from pydantic import ValidationError

from supportagent.domain.errors import ConcurrencyConflict, DomainValidationError, NotFound
from supportagent.domain.ids import IdPrefix
from supportagent.domain.knowledge import DocMeta
from supportagent.domain.model.catalog import CatalogView
from supportagent.domain.model.knowledge import DocFrontMatter
from supportagent.domain.runbook_mine import Recurrence, draft_doc, mine
from supportagent.domain.sop import RECOVERY_SOP_KINDS, VERIFY_CHECK_PREFIX, Sop
from supportagent.ports.clock import Clock
from supportagent.ports.idgen import IdGenerator

#: The knowledge space deployed runbooks live in.
RUNBOOK_SPACE = "runbooks"

_RECURRENCES = (
    "SELECT c.id, c.opened_ts, c.fingerprint, c.service, f.payload, r.outcome, "
    "r.artifact_json FROM cases c "
    "JOIN feedback f ON f.tenant_id = c.tenant_id AND f.case_id = c.id AND f.kind = 'outcome' "
    "JOIN rca_artifacts r ON r.tenant_id = c.tenant_id AND r.case_id = c.id "
    "WHERE c.tenant_id = :t AND c.status = 'resolved' AND c.ticket_number IS NULL "
    "ORDER BY c.opened_ts, c.id, f.ts"
)


class _UoW(Protocol):
    @property
    def connection(self) -> sa.Connection: ...

    def commit(self) -> None: ...

    def reading(self) -> AbstractContextManager[sa.Connection]: ...

    def __enter__(self) -> Self: ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None: ...


#: ``hypothesis -> why its probe's check doesn't compile`` (``None``: it does).
CheckCompile = Callable[[str], str | None]


@dataclass(frozen=True, slots=True)
class VersionView:
    id: str
    artifact: str
    sha: str
    content: str
    report: dict[str, object]
    disjoint: bool
    approved_by: str | None
    active: bool
    ts: int
    deployed_ts: int | None

    @property
    def problems(self) -> list[str]:
        found = self.report.get("why_not")
        extra = self.report.get("validation")
        return [*(found if isinstance(found, list) else []),
                *(extra if isinstance(extra, list) else [])]  # fmt: skip


def parse_doc(content: str) -> DocFrontMatter:
    """The draft's front matter (JSON, which is YAML) as a knowledge doc's."""
    parts = content.split("---\n", 2)
    if len(parts) < 3 or parts[0]:  # noqa: PLR2004
        raise DomainValidationError("a runbook doc starts with a front matter block")  # noqa: TRY003
    try:
        return DocFrontMatter.model_validate_json(parts[1])
    except (ValueError, ValidationError) as exc:
        raise DomainValidationError(f"its front matter is invalid: {str(exc)[:200]}") from None  # noqa: TRY003


class RunbookVersions:
    def __init__(  # noqa: PLR0913 — the store, the catalog, the CEL check, the ports
        self,
        *,
        uow: _UoW,
        catalog: CatalogView,
        compile_check: CheckCompile,
        clock: Clock,
        ids: IdGenerator,
        tenant_id: str,
    ) -> None:
        self._uow = uow
        self._catalog = catalog
        self._compile = compile_check
        self._clock = clock
        self._ids = ids
        self._tenant = tenant_id

    # --- mining ---------------------------------------------------------------

    def recurrences(self) -> list[Recurrence]:
        """Each resolved case a person confirmed, with its recovery (the last outcome wins)."""
        found: dict[str, Recurrence] = {}
        with self._uow:
            rows = self._uow.connection.execute(sa.text(_RECURRENCES), {"t": self._tenant})
            for row in rows.mappings():
                found.pop(str(row["id"]), None)
                r = _recurrence(row)
                if r is not None:
                    found[r.case_id] = r
        return list(found.values())

    def mine(self) -> list[str]:
        """Write a draft for each newly distilled runbook; returns their version ids."""
        made: list[str] = []
        today = self._clock.now().date()
        drafts = mine(self.recurrences())
        with self._uow:
            for draft in drafts:
                content = draft_doc(draft, today=today)
                sha = _sha(content, draft.artifact)
                if self._exists(draft.artifact, sha):
                    continue
                version_id = self._ids.new(IdPrefix.VERSION)
                report = draft.report() | {"validation": self.validate(content)}
                self._uow.connection.execute(
                    sa.text(
                        "INSERT INTO versions (id, tenant_id, artifact, sha, content, eval_report, "
                        "holdout_disjoint_check, active, ts) VALUES (:id, :t, :a, :s, :c, :r, :h, "
                        "0, :ts)"
                    ),
                    {
                        "id": version_id,
                        "t": self._tenant,
                        "a": draft.artifact,
                        "s": sha,
                        "c": content,
                        "r": json.dumps(report, sort_keys=True),
                        "h": int(draft.disjoint),
                        "ts": int(self._clock.now().timestamp()),
                    },
                )
                made.append(version_id)
            self._uow.commit()
        return made

    def validate(self, content: str) -> list[str]:
        """Why the doc can't go live: its schema, its targets, its checks' CEL."""
        try:
            matter = parse_doc(content)
        except DomainValidationError as exc:
            return [str(exc.errors()[0]["msg"]).removeprefix("Value error, ")]
        if matter.sop is None:
            return ["it has no sop block"]
        problems: list[str] = []
        for step in matter.sop.steps:
            if step.kind not in RECOVERY_SOP_KINDS:
                problems.append(f"step {step.id}: {step.kind.value} isn't a recovery kind")
                continue
            entry = self._catalog.service(step.target or "")
            if entry is None:
                problems.append(f"step {step.id}: {step.target!r} isn't a catalog service")
            elif not entry.container:
                problems.append(f"step {step.id}: the catalog names no container for {entry.name}")
            if step.verify and step.verify.startswith(VERIFY_CHECK_PREFIX):
                why = self._compile(step.verify.removeprefix(VERIFY_CHECK_PREFIX))
                if why is not None:
                    problems.append(f"step {step.id}: {why}")
        return problems

    # --- deploying --------------------------------------------------------------

    def deploy(self, version_id: str, actor_id: str) -> VersionView:
        """A person makes a draft its artifact's active version (ARCH §10.1 gates first)."""
        with self._uow:
            view = self._get(version_id)
            if view.active:
                raise ConcurrencyConflict(f"version {version_id} is already active")  # noqa: TRY003
            why_not = view.report.get("why_not")
            if not view.disjoint or why_not:
                listed = why_not if isinstance(why_not, list) else []
                why = "; ".join(str(p) for p in listed) or "failed"
                raise DomainValidationError(f"the holdout check didn't pass: {why}")  # noqa: TRY003
            problems = self.validate(view.content)
            if problems:
                raise DomainValidationError(f"it doesn't validate: {'; '.join(problems)}")  # noqa: TRY003
            now = int(self._clock.now().timestamp())
            conn = self._uow.connection
            conn.execute(
                sa.text("UPDATE versions SET active = 0 WHERE tenant_id = :t AND artifact = :a"),
                {"t": self._tenant, "a": view.artifact},
            )
            conn.execute(
                sa.text(
                    "UPDATE versions SET active = 1, approved_by = :u, deployed_ts = :ts "
                    "WHERE id = :id AND tenant_id = :t"
                ),
                {"u": actor_id, "ts": now, "id": version_id, "t": self._tenant},
            )
            self._uow.commit()
            return self._get(version_id)

    def rollback(self, artifact: str) -> VersionView | None:
        """Make the version deployed before the active one active again (or none)."""
        with self._uow:
            conn = self._uow.connection
            current = conn.execute(
                sa.text(
                    "SELECT id, deployed_ts FROM versions WHERE tenant_id = :t AND artifact = :a "
                    "AND active = 1"
                ),
                {"t": self._tenant, "a": artifact},
            ).first()
            if current is None:
                raise NotFound(f"{artifact} has no active version")  # noqa: TRY003
            previous = conn.execute(
                sa.text(
                    "SELECT id FROM versions WHERE tenant_id = :t AND artifact = :a "
                    "AND approved_by IS NOT NULL AND deployed_ts < :ts AND id <> :cur "
                    "ORDER BY deployed_ts DESC, id DESC LIMIT 1"
                ),
                {"t": self._tenant, "a": artifact, "ts": current[1], "cur": current[0]},
            ).first()
            conn.execute(
                sa.text("UPDATE versions SET active = 0 WHERE id = :id AND tenant_id = :t"),
                {"id": current[0], "t": self._tenant},
            )
            restored = None
            if previous is not None:
                conn.execute(
                    sa.text("UPDATE versions SET active = 1 WHERE id = :id AND tenant_id = :t"),
                    {"id": previous[0], "t": self._tenant},
                )
                restored = self._get(str(previous[0]))
            self._uow.commit()
            return restored

    # --- reading ------------------------------------------------------------------

    def versions(self) -> list[VersionView]:
        # A read: RCA and the runbook runner ask while their own unit of work writes.
        with self._uow.reading() as conn:
            rows = conn.execute(
                sa.text(f"{_SELECT} WHERE tenant_id = :t ORDER BY artifact, ts DESC, id DESC"),
                {"t": self._tenant},
            ).mappings()
            return [_view(r) for r in rows]

    def active(self) -> list[tuple[DocMeta, Sop]]:
        """The deployed runbooks as SOP docs, for RCA and the runbook runner."""
        out: list[tuple[DocMeta, Sop]] = []
        for view in self.versions():
            if not view.active:
                continue
            matter = parse_doc(view.content)
            meta = matter.meta(doc_id=view.artifact, space=RUNBOOK_SPACE, redact=str)
            if meta.sop is not None:
                out.append((meta, meta.sop))
        return out

    def _get(self, version_id: str) -> VersionView:
        row = (
            self._uow.connection.execute(
                sa.text(f"{_SELECT} WHERE id = :id AND tenant_id = :t"),
                {"id": version_id, "t": self._tenant},
            )
            .mappings()
            .first()
        )
        if row is None:
            raise NotFound(f"version not found: {version_id!r}")  # noqa: TRY003
        return _view(row)

    def _exists(self, artifact: str, sha: str) -> bool:
        return (
            self._uow.connection.execute(
                sa.text(
                    "SELECT 1 FROM versions WHERE tenant_id = :t AND artifact = :a AND sha = :s"
                ),
                {"t": self._tenant, "a": artifact, "s": sha},
            ).first()
            is not None
        )


_SELECT = (
    "SELECT id, artifact, sha, content, eval_report, holdout_disjoint_check, approved_by, "
    "active, ts, deployed_ts FROM versions"
)


def _view(row: sa.RowMapping) -> VersionView:
    return VersionView(
        id=str(row["id"]),
        artifact=str(row["artifact"]),
        sha=str(row["sha"]),
        content=str(row["content"]),
        report=json.loads(row["eval_report"]),
        disjoint=bool(row["holdout_disjoint_check"]),
        approved_by=row["approved_by"],
        active=bool(row["active"]),
        ts=int(row["ts"]),
        deployed_ts=row["deployed_ts"],
    )


def _sha(content: str, artifact: str) -> str:
    """What changes when the distilled runbook does: its SOP block and its cases."""
    body = content.split("---\n", 2)[1] if content.count("---\n") >= 2 else content  # noqa: PLR2004
    front = json.loads(body)
    front.pop("last_updated", None)
    raw = json.dumps([artifact, front], sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _recurrence(row: sa.RowMapping) -> Recurrence | None:
    """A confirmed, real, recovered case; anything else isn't a recurrence."""
    outcome = json.loads(row["payload"])
    recovery = outcome.get("recovery") or {}
    if (
        outcome.get("source") != "case"
        or outcome.get("drill")
        or outcome.get("false_alarm")
        or outcome.get("cause") != "right"
        or not recovery.get("steps")
        or recovery.get("confirmed_by") not in ("alert_resolved", "check")
    ):
        return None
    hypothesis = _supported(json.loads(row["artifact_json"] or "{}"), row["outcome"])
    if hypothesis is None:
        return None
    confirmed = str(recovery["confirmed_by"])
    if confirmed == "check":
        confirmed = f"{VERIFY_CHECK_PREFIX}{recovery.get('check')}"
    return Recurrence(
        case_id=str(row["id"]),
        opened_ts=int(row["opened_ts"]),
        fingerprint=str(row["fingerprint"]),
        service=str(row["service"] or ""),
        hypothesis=hypothesis,
        steps=tuple((str(s["kind"]), str(s["target"])) for s in recovery["steps"]),
        confirmed_by=confirmed,
    )


def _supported(artifact: dict[str, object], verdict: object) -> str | None:
    if verdict != "SUPPORTED":
        return None
    evidence = artifact.get("evidence")
    by_step = {
        str(e.get("step")): str(e.get("hypothesis"))
        for e in (evidence if isinstance(evidence, list) else [])
        if isinstance(e, dict)
    }
    return by_step.get(str(artifact.get("supported_by") or ""))


__all__ = ["RUNBOOK_SPACE", "CheckCompile", "RunbookVersions", "VersionView", "parse_doc"]
