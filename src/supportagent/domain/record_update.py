"""``record_update``: one reviewed column of one row, keyed by one id (ADR-0027 §3). Pure.

An SOP step names the change in full, reviewed with the SOP: the database (one
the catalog lists for the step's service), the table, the key column and the
row's id, the column and its new value. Nothing comes from the model.

- **Dry run**, shown before approval: the row's value now and the change.
- **Precondition**, when it runs: the value still is what the approvers saw.
  The update itself is a compare-and-set on that value and must touch exactly
  one row, so a row that changed in between is never overwritten.
- **Done** (reconciliation and verification): the row reads back as the new
  value.
- **Revert**: the previous value, as a new proposal two people approve.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

#: A plain SQL identifier (``schema.table`` allowed for the table): never quoted user text.
_IDENT = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_TABLE = re.compile(r"^([a-z_][a-z0-9_]{0,62}\.)?[a-z_][a-z0-9_]{0,62}$")
MAX_VALUE = 200


@dataclass(frozen=True, slots=True)
class RecordChange:
    database: str
    table: str
    key: str
    row_id: str
    column: str
    value: str

    def problems(self) -> list[str]:
        found: list[str] = []
        if not _IDENT.match(self.database):
            found.append(f"database {self.database!r} isn't a plain name")
        if not _TABLE.match(self.table):
            found.append(f"table {self.table!r} isn't a plain name")
        for what, name in (("key", self.key), ("column", self.column)):
            if not _IDENT.match(name):
                found.append(f"{what} {name!r} isn't a plain name")
        if self.key == self.column:
            found.append("the key column can't be the column changed")
        if not self.row_id or len(self.row_id) > MAX_VALUE:
            found.append("the row id is empty or too long")
        if len(self.value) > MAX_VALUE:
            found.append(f"the value is longer than {MAX_VALUE} characters")
        return found

    @property
    def scope(self) -> str:
        """What the write credential is bound for: one column of one table."""
        return f"{self.database}:{self.table}.{self.column}"

    def as_dict(self) -> dict[str, object]:
        return {
            "database": self.database,
            "table": self.table,
            "key": self.key,
            "id": self.row_id,
            "column": self.column,
            "value": self.value,
        }

    @classmethod
    def from_dict(cls, raw: object) -> RecordChange | None:
        if not isinstance(raw, Mapping):
            return None
        fields = ("database", "table", "key", "id", "column", "value")
        if not all(isinstance(raw.get(f), str) for f in fields):
            return None
        return cls(
            str(raw["database"]), str(raw["table"]), str(raw["key"]), str(raw["id"]),
            str(raw["column"]), str(raw["value"]),
        )  # fmt: skip


def record_dry_run(change: RecordChange, before: str | None) -> dict[str, object]:
    """What the approvers see: the change and the value now (``None``: no such row)."""
    return {"operation": "update", "change": change.as_dict(), "before": before}


def record_precondition(dry: Mapping[str, object], now: str | None) -> str | None:
    if now is None:
        return "the row isn't there"
    if now != dry.get("before"):
        return "the row changed since the dry run"
    return None


def record_done(dry: Mapping[str, object], now: str | None) -> bool:
    change = RecordChange.from_dict(dry.get("change"))
    return change is not None and now == change.value


__all__ = ["RecordChange", "record_done", "record_dry_run", "record_precondition"]
