"""Recent changes to the lines an error was placed on (WP-216 part 2, ADR-0026).

Given the lines around a placed error at the pinned commit, and that file's
revisions newest first (each with its parent's version), find which commit last
changed each line, walking back only as far as the revisions given. A tracked
line inside a changed hunk is that commit's; any other line maps to its number
in the parent, and the walk goes on. Nothing here reads Git: the adapter
supplies the revisions (``adapters/gitsource/history.py``).

Correlation (C3) is also here: cases whose code evidence names the same recent
commit are linked. Linking is information only; each case keeps its own RCA,
gate and routing.
"""

from __future__ import annotations

import difflib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime


class NoHistory(Exception):  # noqa: N818 — a reason, not a failure
    """Why a file's history can't be read; the message says it."""


@dataclass(frozen=True, slots=True)
class Revision:
    """One commit that touched the file, with the file before and after it."""

    sha: str
    ts: int
    subject: str
    #: The parent's version; ``None`` when the commit added the file.
    before: tuple[str, ...] | None
    after: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class LineChange:
    """A commit that last changed some of the tracked lines."""

    sha: str
    ts: int
    subject: str
    #: Line numbers at the pinned commit.
    lines: tuple[int, ...]

    def as_dict(self, opened_ts: int) -> dict[str, object]:
        return {
            "commit": self.sha,
            "ts": self.ts,
            "date": datetime.fromtimestamp(self.ts, UTC).date().isoformat(),
            "subject": self.subject,
            "lines": list(self.lines),
            "after_case": self.ts > opened_ts,
        }


@dataclass(frozen=True, slots=True)
class LineHistory:
    changes: tuple[LineChange, ...] = ()
    #: Why history wasn't followed, or where it stopped.
    note: str = ""


def changes_to(
    lines: Iterable[int],
    current: Mapping[int, str],
    revisions: Iterable[Revision],
    *,
    max_changes: int,
) -> LineHistory:
    """Which recent commits changed ``lines`` (numbers at the pinned commit).

    ``current`` is the text the snapshot shows for those lines. If the newest
    revision's version disagrees, the checkout's working tree differs from its
    commit there, and history isn't followed: its line numbers would be wrong.
    """
    tracked = {n: n for n in sorted(set(lines))}  # line at the pin -> line in this version
    found: dict[str, tuple[Revision, list[int]]] = {}
    first = True
    for rev in revisions:
        if first:
            first = False
            if any(_at(rev.after, n) != current.get(n) for n in tracked):
                return LineHistory(note="the working tree differs from its commit at these lines")
        if rev.before is None:
            hit = sorted(tracked)
            tracked = {}
        else:
            hit, tracked = _step(tracked, rev.before, rev.after)
        if hit:
            found.setdefault(rev.sha, (rev, []))[1].extend(hit)
        if not tracked or len(found) >= max_changes:
            break
    if first:
        return LineHistory(note="no commit in the window touched this file")
    changes = tuple(
        LineChange(rev.sha, rev.ts, rev.subject, tuple(sorted(hit)))
        for rev, hit in sorted(found.values(), key=lambda f: -f[0].ts)
    )
    return LineHistory(changes, "" if changes else "these lines didn't change in the window")


def _at(text: Sequence[str], n: int) -> str | None:
    return text[n - 1] if 0 < n <= len(text) else None


def _step(
    tracked: Mapping[int, int], before: Sequence[str], after: Sequence[str]
) -> tuple[list[int], dict[int, int]]:
    """Lines this revision changed, and where the rest were in its parent."""
    ops = difflib.SequenceMatcher(a=before, b=after, autojunk=False).get_opcodes()
    hit: list[int] = []
    older: dict[int, int] = {}
    for pinned, here in tracked.items():
        i = here - 1
        for tag, a0, _a1, b0, b1 in ops:
            if b0 <= i < b1:
                if tag == "equal":
                    older[pinned] = a0 + (i - b0) + 1
                else:
                    hit.append(pinned)
                break
        else:
            hit.append(pinned)  # past the end of the file: treat as changed here
    return hit, older


def shared_changes(
    mine: Mapping[str, object], others: Iterable[tuple[str, Mapping[str, object]]]
) -> list[dict[str, object]]:
    """C3: other cases whose code evidence names a recent commit this case's does.

    ``mine`` and each of ``others`` are RCA artifacts as stored (``as_dict``).
    Changes after a case opened don't count: they can't be what the cases share.
    """
    wanted = _commits(mine)
    links: list[dict[str, object]] = []
    for case_id, artifact in others:
        common = sorted(wanted & _commits(artifact))
        if common:
            links.append({"case": case_id, "commits": common})
    return links


def _commits(artifact: Mapping[str, object]) -> set[str]:
    code = artifact.get("code")
    evidence = code.get("evidence") if isinstance(code, dict) else None
    found: set[str] = set()
    for item in evidence if isinstance(evidence, list) else []:
        changes = item.get("changes") if isinstance(item, dict) else None
        for change in changes if isinstance(changes, list) else []:
            if isinstance(change, dict) and not change.get("after_case"):
                sha = change.get("commit")
                if isinstance(sha, str) and sha:
                    found.add(sha)
    return found


__all__ = [
    "LineChange",
    "LineHistory",
    "NoHistory",
    "Revision",
    "changes_to",
    "shared_changes",
]
