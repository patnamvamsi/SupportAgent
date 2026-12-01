"""SOP-driven requests (ADR-0014 part 1): a reviewed procedure proposes, the gate decides.

An SOP is a knowledge doc whose front matter carries a ``sop:`` block. It
names the hypotheses it applies to (``when``) and its steps, each an
**existing internal action kind** with a short note. Nothing in the SOP is
executed, and its body text never becomes a payload:

- A step is proposed only when RCA's outcome is SUPPORTED for a hypothesis
  in ``when``. That support comes from tool checks; a doc never supplies it.
- The SOP must be fresh (a stale SOP proposes nothing) and in the case's
  scope (its space, its services, internal audience).
- Each proposal has the literal scope ``sop:<doc>@<hash>:<step>:<kind>``,
  where ``hash`` covers the SOP block itself, so no service-wide setup grant
  covers it and an edited SOP is a new scope. A step waits for a human
  approval unless an auto-mode grant on exactly this scope covers it, and
  only when that grant's conditions hold (ADR-0014 part 2, ``domain.auto``).
- Provenance (doc, version, content hash, step) is recorded on the proposal
  and in the RCA artifact.

ADR-0027 adds **recovery steps**: ``service_restart``, ``service_stop`` and
``service_start`` on a named catalog service (``target``), and ``record_update``
of one reviewed column of one row (``record``). They run one at a
time: the next is proposed only after the one before ran and was verified
(``domain.runbook_run``). A step may name an extra ``verify``: the case's alert
resolving, or a pack check (``check:<hypothesis>``) no longer holding.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass

from supportagent.domain.kinds import ActionKind
from supportagent.domain.record_update import RecordChange

#: Kinds an SOP step may propose: internal notes with a fixed payload
#: contract, each with a revert declared in ``domain.auto.REVERTS``. Field
#: updates, reruns and customer-facing kinds would need a revert of their own.
SOP_KINDS: frozenset[ActionKind] = frozenset({ActionKind.WORK_NOTE, ActionKind.ENRICH_PAGE})
#: ADR-0027: recovery kinds a runbook step may propose, each on a catalog service.
RECOVERY_SOP_KINDS: frozenset[ActionKind] = frozenset(
    {
        ActionKind.SERVICE_RESTART,
        ActionKind.SERVICE_STOP,
        ActionKind.SERVICE_START,
        ActionKind.RECORD_UPDATE,
    }
)
#: A recovery step's extra verification, after the kind's own state check.
VERIFY_ALERT_RESOLVED = "alert_resolved"
VERIFY_CHECK_PREFIX = "check:"
MAX_SOP_STEPS = 5
MAX_NOTE_CHARS = 240


@dataclass(frozen=True, slots=True)
class SopStep:
    id: str
    kind: ActionKind
    #: Reviewed, redacted at ingest; at most ``MAX_NOTE_CHARS``.
    note: str
    #: ADR-0027: the catalog service a recovery step acts on (``None`` for a note).
    target: str | None = None
    #: ADR-0027: ``alert_resolved`` or ``check:<hypothesis>`` (``None``: the state check only).
    verify: str | None = None
    #: ADR-0027: a ``record_update`` step's reviewed change.
    record: RecordChange | None = None

    @property
    def recovery(self) -> bool:
        return self.kind in RECOVERY_SOP_KINDS

    def body(self) -> list[str]:
        """What the digest covers: a note step's three fields, a recovery step's five."""
        base = [self.id, self.kind.value, self.note]
        if not self.recovery:
            return base
        full = [*base, self.target or "", self.verify or ""]
        return full if self.record is None else [*full, json.dumps(self.record.as_dict())]


@dataclass(frozen=True, slots=True)
class Sop:
    #: Taxonomy hypothesis ids whose SUPPORTED outcome makes the steps apply.
    when: tuple[str, ...]
    steps: tuple[SopStep, ...]

    @property
    def digest(self) -> str:
        """sha256 of the block (``when`` and every step), the first 12 hex digits."""
        body = {
            "when": list(self.when),
            "steps": [s.body() for s in self.steps],
        }
        raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:12]


@dataclass(frozen=True, slots=True)
class SopMatch:
    """One SOP step that applies to a case: what the proposal and the artifact record."""

    doc_id: str
    title: str
    version: str | None
    url: str | None
    #: ``Sop.digest``: what the scope pins.
    content_hash: str
    hypothesis: str
    step: SopStep

    @property
    def key(self) -> str:
        """``<doc>/<step>``: what a lab truth names."""
        return f"{self.doc_id}/{self.step.id}"

    def ref(self) -> dict[str, object]:
        return {
            "doc": self.doc_id,
            "title": self.title,
            "version": self.version,
            "url": self.url,
            "hash": self.content_hash,
            "hypothesis": self.hypothesis,
            "step": self.step.id,
            "kind": self.step.kind.value,
            "note": self.step.note,
            **(
                {"target": self.step.target, "verify": self.step.verify}
                | ({"record": self.step.record.as_dict()} if self.step.record else {})
                if self.step.recovery
                else {}
            ),
        }


def sop_scope(match: SopMatch) -> str:
    """``sop:<doc>@<hash>:<step>:<kind>``: literal, and new whenever the SOP block changes."""
    return step_scope(match.doc_id, match.content_hash, match.step)


def step_scope(doc_id: str, digest: str, step: SopStep) -> str:
    """The literal scope of one step of the SOP block with ``digest``."""
    return f"sop:{doc_id}@{digest}:{step.id}:{step.kind.value}"


def unique_steps(matches: Iterable[SopMatch]) -> list[SopMatch]:
    """``matches`` without repeats of one doc's step, in order."""
    seen: set[str] = set()
    out: list[SopMatch] = []
    for match in matches:
        if match.key not in seen:
            seen.add(match.key)
            out.append(match)
    return out


__all__ = [
    "MAX_NOTE_CHARS",
    "MAX_SOP_STEPS",
    "RECOVERY_SOP_KINDS",
    "SOP_KINDS",
    "VERIFY_ALERT_RESOLVED",
    "VERIFY_CHECK_PREFIX",
    "Sop",
    "SopMatch",
    "SopStep",
    "sop_scope",
    "step_scope",
    "unique_steps",
]
