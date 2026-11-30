"""Code-aware RCA (ADR-0022 §5, WP-216): the errors a component logged, found in its code.

After the runbook, RCA reads what the case's component logged just before the
case opened (``logs.search``, as of that time, through the tool registry), and
places each recent error in the component's code: the innermost frame of a
stack trace in the system's own code, or the line whose string literal
produced a logged message (:mod:`supportagent.domain.code_trail`).

The code comes from onboarding's snapshot of each repository, read-only, at
the commit it was read at (``commits.json``). Which code is the component's
comes from the Compose build context and the Dockerfile's ``COPY``
(``code_map.json``).

Each placed error is an exhibit (``code-1``…) with its log line and the
excerpt around its line, and one claim cites it. That claim goes through
``entail`` like any other, against the log line and the excerpt. An error that
can't be placed on one line is still listed, with why, but makes no claim:
there is no code claim without an excerpt.

Part 2 (ADR-0026): for each placed error, the commits that recently changed the
lines around it, read from the checkout's Git history at the pinned commit
(:mod:`supportagent.domain.code_history`). The newest change before the case
opened is a second claim, `entail`-checked like the first. A change after the
case opened is shown and marked; it can't be the cause.

None of this changes RCA's outcome: it says where in the code, not what caused
the case. It has its own budget (:class:`DeepBudget`).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Protocol

from supportagent.domain.code_history import (
    LineChange,
    LineHistory,
    NoHistory,
    Revision,
    changes_to,
)
from supportagent.domain.code_trail import CodeRoot, LoggedError, Placement, errors_in, locate
from supportagent.domain.errors import DomainValidationError, ToolError
from supportagent.domain.model.catalog import ServiceEntry
from supportagent.domain.rca_reduce import Claim
from supportagent.domain.trace import TraceContext
from supportagent.ports.tools import ToolResult

LOG_TOOL = "logs.search"
#: Lines that start or belong to an error: levels, exceptions, stack frames.
ERROR_FILTER = r" |~ `(?i)(traceback|error|exception|fatal|critical|panic|^\s+file \"|^\s+at )`"
#: Errors logged up to this long after the case opened still count (clocks, batching).
_SLACK_S = 120


@dataclass(frozen=True, slots=True)
class CodePolicy:
    """``rca.code`` in the config: where to read the logs, and how far to follow."""

    #: The component's logs, as a LogQL stream selector (``{{service}}`` is filled in).
    log_query: str = '{service="{{service}}"}'
    window_min: int = 60
    max_lines: int = 100
    max_errors: int = 3
    max_frames: int = 3
    #: ADR-0026: how far back to look for changes to the lines, and how much to read.
    history_days: int = 30
    history_max_commits: int = 50
    max_changes: int = 3


@dataclass(slots=True)
class DeepBudget:
    """What following errors into code may spend, apart from the runbook's budget."""

    max_tool_calls: int = 1
    max_errors: int = 3
    max_tokens: int = 1200
    tool_calls: int = 0
    tokens: int = 0

    def can_call(self) -> bool:
        return self.tool_calls < self.max_tool_calls

    def can_spend(self, tokens: int) -> bool:
        return self.tokens + tokens <= self.max_tokens

    def spent(self) -> dict[str, int]:
        return {"tool_calls": self.tool_calls, "tokens": self.tokens}


class CodeSource(Protocol):
    """Onboarding's snapshot of the system's code (the workspace)."""

    def roots(self, component: str) -> list[CodeRoot]: ...

    def files(self) -> Mapping[str, str]: ...

    def commits(self) -> Mapping[str, str]: ...


class LineSource(Protocol):
    """A file's revisions newest first from a commit (ADR-0026); raises NoHistory."""

    def revisions(
        self, file: str, commit: str, *, since: int, limit: int
    ) -> Iterable[Revision]: ...


class _LogTools(Protocol):
    @property
    def names(self) -> frozenset[str]: ...

    def replayable(self, name: str) -> bool: ...

    def call_as_of(
        self,
        name: str,
        template: Mapping[str, object],
        service: ServiceEntry,
        trace: TraceContext,
        *,
        at: datetime,
    ) -> ToolResult: ...


@dataclass(slots=True)
class CodeEvidence:
    """One error the component logged, and where it is in the code (if found)."""

    id: str
    error: LoggedError
    placement: Placement
    #: ``at`` of the newest occurrence, as the log store reported it.
    seen: str = ""
    #: ADR-0026: recent changes to the lines around it (``None``: not looked up).
    history: LineHistory | None = None
    opened_ts: int = 0

    @property
    def located(self) -> bool:
        return bool(self.placement.located)

    def cited(self) -> dict[str, object]:
        """What a claim citing this exhibit is checked against (``entail``)."""
        top = self.placement.located[0] if self.placement.located else None
        return {
            "log": self.error.line or self.error.text,
            "error": self.error.text,
            "file": top.file if top else None,
            "line": top.line if top else None,
            "function": top.function if top else None,
            "code": [f"{n}: {text}" for n, text in top.excerpt] if top else [],
            "changes": [
                {
                    "commit": c.sha[:12],
                    "date": _date(c.ts),
                    "days_before_case": _days_before(c.ts, self.opened_ts),
                    "subject": c.subject,
                    "lines": list(c.lines),
                }
                for c in (self.history.changes if self.history else ())
            ],
        }

    def as_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "kind": self.error.kind,
            "error": self.error.text,
            "logger": self.error.logger,
            "count": self.error.count,
            "seen": self.seen,
            "log": self.error.line,
            "located": [
                {
                    "file": loc.file,
                    "line": loc.line,
                    "function": loc.function,
                    "how": loc.how,
                    "commit": loc.commit,
                    "excerpt": [[n, text] for n, text in loc.excerpt],
                }
                for loc in self.placement.located
            ],
            "why": self.placement.why or None,
            "changes": [c.as_dict(self.opened_ts) for c in self.history.changes]
            if self.history
            else [],
            "history": (self.history.note or None) if self.history else None,
        }


@dataclass(slots=True)
class CodeFindings:
    evidence: list[CodeEvidence] = field(default_factory=list)
    claims: list[Claim] = field(default_factory=list)
    #: Why nothing was read, when nothing was (no log tool, no code, the budget).
    note: str = ""
    budget: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, object]:
        return {
            "evidence": [e.as_dict() for e in self.evidence],
            "note": self.note or None,
            "budget": self.budget,
        }


class CodeTrail:
    def __init__(
        self,
        *,
        tools: _LogTools,
        source: CodeSource,
        policy: CodePolicy,
        redact: Callable[[str], str],
        history: LineSource | None = None,
    ) -> None:
        self._tools = tools
        self._source = source
        self._policy = policy
        self._redact = redact
        self._history = history

    def follow(
        self, service: ServiceEntry | None, opened_ts: int, budget: DeepBudget, trace: TraceContext
    ) -> CodeFindings:
        if service is None:
            return CodeFindings(note="the case has no catalog service")
        if LOG_TOOL not in self._tools.names or not self._tools.replayable(LOG_TOOL):
            return CodeFindings(note="no log store is configured")
        roots = self._source.roots(service.name)
        if not roots:
            return CodeFindings(note="onboarding found no code for this component")
        if not budget.can_call():
            return CodeFindings(note="the code budget allows no log read", budget=budget.spent())
        budget.tool_calls += 1
        at = datetime.fromtimestamp(opened_ts, UTC) + timedelta(seconds=_SLACK_S)
        try:
            result = self._tools.call_as_of(
                LOG_TOOL,
                {
                    "query": self._policy.log_query + ERROR_FILTER,
                    "service": "$service.name",
                    "window_min": self._policy.window_min,
                    "limit": self._policy.max_lines,
                },
                service,
                trace,
                at=at,
            )
        except (ToolError, DomainValidationError) as exc:
            return CodeFindings(
                note=f"the logs couldn't be read: {str(exc)[:160]}", budget=budget.spent()
            )
        rows = _oldest_first(result.data.get("matches"))
        lines = [self._redact(line) for line, _ in rows]
        seen = dict(zip(lines, (ts for _, ts in rows), strict=True))
        errors = errors_in(lines)
        recent = list(reversed(errors))[: min(self._policy.max_errors, budget.max_errors)]
        files, commits = self._source.files(), self._source.commits()
        findings = CodeFindings(budget=budget.spent())
        for n, error in enumerate(recent, start=1):
            placement = locate(error, roots, files, commits, max_frames=self._policy.max_frames)
            evidence = CodeEvidence(f"code-{n}", error, placement, seen.get(error.line, ""))
            evidence.opened_ts = opened_ts
            evidence.history = self._line_history(placement, opened_ts)
            findings.evidence.append(evidence)
            for claim in (_claim(service.name, evidence), _change_claim(evidence)):
                if claim is not None:
                    findings.claims.append(claim)
        if not errors:
            findings.note = (
                f"no error logged in the {self._policy.window_min} minutes before the case"
            )
        return findings

    def _line_history(self, placement: Placement, opened_ts: int) -> LineHistory | None:
        """ADR-0026: the commits that recently changed the lines around the error."""
        if self._history is None or not placement.located:
            return None
        top = placement.located[0]
        if not top.excerpt:
            return None
        if top.commit is None:
            return LineHistory(note="the commit the code was read at isn't known")
        policy = self._policy
        try:
            revisions = self._history.revisions(
                top.file,
                top.commit,
                since=opened_ts - policy.history_days * 86_400,
                limit=policy.history_max_commits,
            )
            found = changes_to(
                (n for n, _ in top.excerpt),
                dict(top.excerpt),
                revisions,
                max_changes=policy.max_changes,
            )
        except NoHistory as exc:
            return LineHistory(note=str(exc))
        return LineHistory(
            tuple(LineChange(c.sha, c.ts, self._redact(c.subject), c.lines) for c in found.changes),
            found.note,
        )


def _date(ts: int) -> str:
    return datetime.fromtimestamp(ts, UTC).date().isoformat()


def _days_before(ts: int, opened_ts: int) -> int:
    return (opened_ts - ts) // 86_400


def _oldest_first(matches: object) -> list[tuple[str, str]]:
    rows = [
        (str(m.get("line", "")), str(m.get("ts", "")))
        for m in (matches if isinstance(matches, list) else [])
        if isinstance(m, dict)
    ]
    return sorted(rows, key=lambda r: r[1])


def _claim(service: str, evidence: CodeEvidence) -> Claim | None:
    """One claim per placed error; an error with no excerpt makes none."""
    if not evidence.placement.located:
        return None
    top = evidence.placement.located[0]
    if not top.excerpt:
        return None
    where = f"{top.file}:{top.line}" + (f" in {top.function}" if top.function else "")
    error = evidence.error
    if error.kind == "trace":
        text = f"{service} raised {error.text or 'an error'} at {where}"
    else:
        text = f'{service} logged "{error.text}" from {where}'
    if error.count > 1:
        text += f" ({error.count} times)"
    return Claim(text=text, cites=[evidence.id], tags={"code"})


def _change_claim(evidence: CodeEvidence) -> Claim | None:
    """ADR-0026: the newest change before the case to the lines around a placed error."""
    if evidence.history is None or not evidence.placement.located:
        return None
    before = [c for c in evidence.history.changes if c.ts <= evidence.opened_ts]
    if not before:
        return None
    top, change = evidence.placement.located[0], before[0]
    which = f"line {top.line}" if top.line in change.lines else f"the lines around line {top.line}"
    days = _days_before(change.ts, evidence.opened_ts)
    when = "the day the case opened" if days == 0 else f"{days} day(s) before the case opened"
    text = (
        f"In {top.file}, {which} last changed in commit {change.sha[:12]} "
        f"on {_date(change.ts)}, {when}"
    )
    return Claim(text=text, cites=[evidence.id], tags={"code", "change"})


__all__ = [
    "ERROR_FILTER",
    "LOG_TOOL",
    "CodeEvidence",
    "CodeFindings",
    "CodePolicy",
    "CodeSource",
    "CodeTrail",
    "DeepBudget",
    "LineSource",
]
