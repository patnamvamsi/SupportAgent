"""The reranker's order and a suggested fix, kept honest (WP-216 part 3, ARCH §5.2, §5.6).

A model ranks the code exhibits and may suggest a fix; neither answer is
trusted as given:

- :func:`reorder` applies a ranking as a permutation of the candidates. An id
  the model invented or repeated is ignored, and a candidate it left out keeps
  its place after the ranked ones, so a reranker orders and never creates.
- :func:`fix_diff` turns a suggested replacement into a unified diff against the
  snapshot, only when it replaces lines inside the excerpt the model was shown,
  changes few enough of them, and changes something. Anything else is dropped,
  with why.
"""

from __future__ import annotations

import difflib
from collections.abc import Sequence
from dataclasses import dataclass


def reorder(ids: Sequence[str], order: Sequence[str]) -> list[str]:
    """``ids`` in the ranking's order: a permutation of ``ids``, nothing added."""
    known = set(ids)
    ranked: list[str] = []
    for item in order:
        if item in known and item not in ranked:
            ranked.append(item)
    return ranked + [i for i in ids if i not in ranked]


@dataclass(frozen=True, slots=True)
class SuggestedFix:
    """A fix the model suggested, as a diff; never applied, never an action."""

    diff: str
    why: str

    def as_dict(self) -> dict[str, object]:
        return {"diff": self.diff, "why": self.why}


@dataclass(frozen=True, slots=True)
class Refused:
    why: str


def fix_diff(  # noqa: PLR0913 — the file, the window the model saw, and its answer
    file: str,
    text: Sequence[str],
    *,
    shown: range,
    start: int,
    end: int,
    lines: Sequence[str],
    max_lines: int,
    why: str,
) -> SuggestedFix | Refused:
    """The replacement of lines ``start``..``end`` (1-based, inclusive) as a diff."""
    if start not in shown or end not in shown or end < start:
        return Refused("the fix reaches outside the lines it was shown")
    if max(end - start + 1, len(lines)) > max_lines:
        return Refused(f"the fix changes more than {max_lines} lines")
    if any("\n" in line for line in lines):
        return Refused("a replacement line holds a line break")
    after = [*text[: start - 1], *lines, *text[end:]]
    if after == list(text):
        return Refused("the fix changes nothing")
    diff = "\n".join(
        difflib.unified_diff(
            list(text), after, fromfile=f"a/{file}", tofile=f"b/{file}", lineterm="", n=2
        )
    )
    return SuggestedFix(diff, why.strip()[:300])


__all__ = ["Refused", "SuggestedFix", "fix_diff", "reorder"]
