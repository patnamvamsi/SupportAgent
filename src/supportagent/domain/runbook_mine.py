"""Distilling a recovery runbook from resolved cases (ADR-0027 §2, ARCH §10.1). Pure.

A runbook is earned by real incidents:

- A **recurrence** is a resolved ticketless case whose outcome a person recorded
  with the RCA's cause confirmed (``cause: right``), recovery steps, and how
  they knew it recovered. Drills and false alarms never count.
- Cases with the same confirmed cause (hypothesis) and the same ordered steps
  (kind and service) form one group. A group with at least :data:`MIN_RECURRENCES`
  **training** cases yields a draft SOP; its verification is how the training
  cases most often confirmed recovery.
- **The holdout** (train-on-test guardrail, ARCH §10.1): the group's newest
  cases are held out (one in five, at least one). The training cases are all
  older than every holdout case, and no holdout case may share a fingerprint
  (the same incident's signature) with a training case. A draft with no
  holdout yet, or one that fails the check, can't be deployed.
- **The eval report:** how many holdout cases the draft's steps would have
  matched. Deploying needs them all to match.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date

#: ADR-0027 (maintainer, 2026-12-01): N = 3 real recurrences.
MIN_RECURRENCES = 3
#: One holdout case per this many in a group, and at least one.
HOLDOUT_EVERY = 5


@dataclass(frozen=True, slots=True)
class Recurrence:
    """One resolved case's recorded recovery (ADR-0027 §1)."""

    case_id: str
    opened_ts: int
    fingerprint: str
    service: str
    hypothesis: str
    #: ``(kind, target service)`` in order.
    steps: tuple[tuple[str, str], ...]
    #: ``alert_resolved`` or ``check:<hypothesis>``.
    confirmed_by: str


@dataclass(frozen=True, slots=True)
class Draft:
    """A runbook distilled from one group, with its gates' results."""

    artifact: str
    hypothesis: str
    steps: tuple[tuple[str, str], ...]
    verify: str
    training: tuple[str, ...]
    holdout: tuple[str, ...]
    #: Holdout cases the draft's steps match (they all share the group key, so all).
    matched: int
    disjoint: bool
    why_not: tuple[str, ...] = field(default_factory=tuple)

    @property
    def deployable(self) -> bool:
        return not self.why_not

    def report(self) -> dict[str, object]:
        return {
            "training": list(self.training),
            "holdout": list(self.holdout),
            "matched": self.matched,
            "disjoint": self.disjoint,
            "why_not": list(self.why_not),
        }


def group_key(r: Recurrence) -> tuple[str, tuple[tuple[str, str], ...]]:
    return (r.hypothesis, r.steps)


def artifact_id(hypothesis: str, steps: Sequence[tuple[str, str]]) -> str:
    """``runbook:<hypothesis>-<digest>``: stable for one cause and one ordered recovery."""
    raw = json.dumps([hypothesis, [list(s) for s in steps]], separators=(",", ":"))
    return f"runbook:{hypothesis}-{hashlib.sha256(raw.encode()).hexdigest()[:8]}"


def split(cases: Sequence[Recurrence]) -> tuple[list[Recurrence], list[Recurrence]]:
    """Training (oldest) and holdout (newest): one in :data:`HOLDOUT_EVERY`, at least one."""
    ordered = sorted(cases, key=lambda r: (r.opened_ts, r.case_id))
    held = max(1, len(ordered) // HOLDOUT_EVERY)
    if len(ordered) - held < MIN_RECURRENCES:
        return ordered, []
    return ordered[:-held], ordered[-held:]


def holdout_disjoint(training: Sequence[Recurrence], holdout: Sequence[Recurrence]) -> list[str]:
    """ARCH §10.1: why the holdout isn't disjoint in time and signature (empty: it is)."""
    problems: list[str] = []
    if not holdout:
        return ["no holdout case yet: the next recurrence is the test"]
    newest = max(r.opened_ts for r in training)
    early = [r.case_id for r in holdout if r.opened_ts <= newest]
    if early:
        problems.append(f"holdout cases not after every training case: {', '.join(early)}")
    seen = {r.fingerprint for r in training}
    twins = [r.case_id for r in holdout if r.fingerprint in seen]
    if twins:
        problems.append(f"holdout cases share a training case's signature: {', '.join(twins)}")
    return problems


def mine(recurrences: Iterable[Recurrence]) -> list[Draft]:
    """A draft for each group with enough training cases, deployable or with why not."""
    groups: dict[tuple[str, tuple[tuple[str, str], ...]], list[Recurrence]] = {}
    for r in recurrences:
        groups.setdefault(group_key(r), []).append(r)
    drafts: list[Draft] = []
    for (hypothesis, steps), cases in sorted(groups.items()):
        training, holdout = split(cases)
        if len(training) < MIN_RECURRENCES:
            continue
        problems = holdout_disjoint(training, holdout)
        verify = Counter(r.confirmed_by for r in training).most_common(1)[0][0]
        drafts.append(
            Draft(
                artifact=artifact_id(hypothesis, steps),
                hypothesis=hypothesis,
                steps=steps,
                verify=verify,
                training=tuple(r.case_id for r in training),
                holdout=tuple(r.case_id for r in holdout),
                matched=len(holdout),
                disjoint=not problems,
                why_not=tuple(problems),
            )
        )
    return drafts


_VERBS: Mapping[str, str] = {
    "service_restart": "Restart",
    "service_stop": "Stop",
    "service_start": "Start",
}


def draft_doc(draft: Draft, *, today: date) -> str:
    """The draft as an SOP doc (ADR-0014's format, ADR-0027's recovery steps).

    The last step carries the verification the training cases used; each note
    names how many cases it was distilled from. It is reviewed before it's live.
    """
    steps = []
    for i, (kind, target) in enumerate(draft.steps, start=1):
        step: dict[str, object] = {
            "id": f"step-{i}",
            "kind": kind,
            "target": target,
            "note": (
                f"{_VERBS.get(kind, kind)} {target}, as in {len(draft.training)} resolved cases."
            ),
        }
        if i == len(draft.steps):
            step["verify"] = draft.verify
        steps.append(step)
    front = {
        "title": f"Recovery for {draft.hypothesis}",
        "version": draft.artifact.rsplit("-", 1)[-1],
        "last_updated": today.isoformat(),
        "visibility": "internal",
        "services": sorted({target for _, target in draft.steps}),
        "hypotheses": [draft.hypothesis],
        "sop": {"when": [draft.hypothesis], "steps": steps},
    }
    body = (
        f"Distilled from cases {', '.join(draft.training)} (ADR-0027 §2). "
        "Each step is proposed with its dry run and runs only once a person approves it."
    )
    return f"---\n{json.dumps(front, indent=2)}\n---\n\n# {front['title']}\n\n{body}\n"


__all__ = [
    "HOLDOUT_EVERY",
    "MIN_RECURRENCES",
    "Draft",
    "Recurrence",
    "artifact_id",
    "draft_doc",
    "holdout_disjoint",
    "mine",
    "split",
]
