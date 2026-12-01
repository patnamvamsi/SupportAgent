"""A knowledge doc's front matter (ADR-0011 §4, WP-M08): provenance and scope.

The markdown source reads it from a ``---`` YAML block; lab scenarios write it
inline. Unknown keys are rejected so a typo can't silently widen visibility.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import date
from typing import Literal

from pydantic import Field, field_validator, model_validator

from supportagent.domain.kinds import ActionKind
from supportagent.domain.knowledge import DocMeta
from supportagent.domain.model.base import DomainModel
from supportagent.domain.record_update import RecordChange
from supportagent.domain.sop import (
    MAX_NOTE_CHARS,
    MAX_SOP_STEPS,
    RECOVERY_SOP_KINDS,
    SOP_KINDS,
    VERIFY_ALERT_RESOLVED,
    VERIFY_CHECK_PREFIX,
    Sop,
    SopStep,
)

_ID = r"^[a-z][a-z0-9_]*$"
_HYPOTHESIS = re.compile(_ID)


class RecordMatter(DomainModel):
    """ADR-0027: one column of one row, keyed by one id; every part reviewed."""

    database: str
    table: str
    key: str
    id: str
    column: str
    value: str

    def change(self) -> RecordChange:
        return RecordChange(self.database, self.table, self.key, self.id, self.column, self.value)


class SopStepMatter(DomainModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,40}$")
    kind: ActionKind
    note: str = Field(min_length=1, max_length=MAX_NOTE_CHARS)
    #: ADR-0027: a recovery step's catalog service, and its extra verification.
    target: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9-]{1,62}$")
    verify: str | None = None
    #: ADR-0027: a ``record_update`` step's change, reviewed with the SOP.
    record: RecordMatter | None = None

    @field_validator("kind", mode="before")
    @classmethod
    def _internal_note_kind(cls, value: object) -> ActionKind:
        try:
            kind = ActionKind(str(value))
        except ValueError:
            raise ValueError(f"unknown action kind {value!r}") from None  # noqa: TRY003
        if kind not in SOP_KINDS | RECOVERY_SOP_KINDS:
            allowed = ", ".join(sorted(k.value for k in SOP_KINDS | RECOVERY_SOP_KINDS))
            raise ValueError(  # noqa: TRY003
                f"an SOP step may propose only {allowed} (ADR-0014, ADR-0027)"
            )
        return kind

    @field_validator("verify")
    @classmethod
    def _verify(cls, value: str | None) -> str | None:
        if value is None or value == VERIFY_ALERT_RESOLVED:
            return value
        hypothesis = value.removeprefix(VERIFY_CHECK_PREFIX)
        if value.startswith(VERIFY_CHECK_PREFIX) and _HYPOTHESIS.match(hypothesis):
            return value
        raise ValueError(  # noqa: TRY003
            f"verify is {VERIFY_ALERT_RESOLVED!r} or 'check:<hypothesis>', not {value!r}"
        )

    @model_validator(mode="after")
    def _target_for_recovery(self) -> SopStepMatter:
        recovery = self.kind in RECOVERY_SOP_KINDS
        if recovery and self.target is None:
            raise ValueError(f"step {self.id}: a recovery step names its target service")  # noqa: TRY003
        if not recovery and (self.target is not None or self.verify is not None):
            raise ValueError(f"step {self.id}: a note step has no target or verify")  # noqa: TRY003
        is_record = self.kind is ActionKind.RECORD_UPDATE
        if is_record != (self.record is not None):
            raise ValueError(  # noqa: TRY003
                f"step {self.id}: a record_update step, and only one, names its record"
            )
        if self.record is not None and (problems := self.record.change().problems()):
            raise ValueError(f"step {self.id}: {problems[0]}")  # noqa: TRY003
        return self


class SopMatter(DomainModel):
    """ADR-0014: a procedure's hypotheses and its steps (existing internal kinds only)."""

    when: list[str] = Field(min_length=1, max_length=5)
    steps: list[SopStepMatter] = Field(min_length=1, max_length=MAX_SOP_STEPS)

    @field_validator("when")
    @classmethod
    def _ids(cls, when: list[str]) -> list[str]:
        bad = [h for h in when if not _HYPOTHESIS.match(h)]
        if bad:
            raise ValueError(f"not hypothesis ids: {bad}")  # noqa: TRY003
        return when

    @field_validator("steps")
    @classmethod
    def _unique(cls, steps: list[SopStepMatter]) -> list[SopStepMatter]:
        ids = [s.id for s in steps]
        if len(ids) != len(set(ids)):
            raise ValueError("SOP step ids must be unique")  # noqa: TRY003
        return steps

    def sop(self, redact: Callable[[str], str]) -> Sop:
        return Sop(
            when=tuple(self.when),
            steps=tuple(
                SopStep(
                    s.id,
                    s.kind,
                    redact(s.note),
                    s.target,
                    s.verify,
                    s.record.change() if s.record is not None else None,
                )
                for s in self.steps
            ),
        )


class DocFrontMatter(DomainModel):
    title: str = Field(min_length=1, max_length=200)
    url: str | None = None
    owner: str | None = None
    version: str | None = None
    last_updated: date | None = None
    visibility: Literal["internal", "customer"] = "internal"
    services: list[str] = Field(default_factory=list)
    labels: list[str] = Field(default_factory=list)
    hypotheses: list[str] = Field(default_factory=list, max_length=5)
    sop: SopMatter | None = None

    def meta(
        self,
        *,
        doc_id: str,
        space: str,
        version: str | None = None,
        redact: Callable[[str], str],
    ) -> DocMeta:
        return DocMeta(
            doc_id=doc_id,
            space=space,
            title=self.title,
            url=self.url,
            owner=self.owner,
            version=self.version or version,
            last_updated=self.last_updated,
            visibility=self.visibility,
            services=tuple(self.services),
            labels=tuple(self.labels),
            hypotheses=tuple(self.hypotheses),
            sop=self.sop.sop(redact) if self.sop is not None else None,
        )


__all__ = ["DocFrontMatter", "RecordMatter", "SopMatter", "SopStepMatter"]
