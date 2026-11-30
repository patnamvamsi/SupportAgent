"""A file's recent revisions from a local checkout's Git objects (ADR-0026).

dulwich reads the object store directly: no git binary, no checkout, no fetch,
and nothing from the repository's configuration runs (hooks, filters,
``core.fsmonitor``). Only commits that touch the file, newer than ``since``
and at most ``limit`` of them, are read, from the pinned commit back.

``checkouts`` maps each checkout's key in the snapshot (``<repo>`` or
``<repo>/<dir>``, as in ``commits.json``) to its directory on disk. A file
under no local checkout (a GitHub source) has no history here.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from pathlib import Path

from dulwich.diff_tree import TreeChange
from dulwich.errors import NotGitRepository
from dulwich.object_store import DiskObjectStore
from dulwich.objects import Blob, ObjectID
from dulwich.walk import Walker

from supportagent.domain.code_history import NoHistory, Revision

#: What a broken, shallow or unusual repository raises while being read.
_READ_ERRORS = (OSError, KeyError, ValueError, NotGitRepository)


class GitHistory:
    def __init__(self, checkouts: Callable[[], Mapping[str, str]]) -> None:
        self._checkouts = checkouts

    def revisions(self, file: str, commit: str, *, since: int, limit: int) -> Iterator[Revision]:
        """``file`` (``<repo>/<path>``)'s revisions newest first, from ``commit``.

        Raises :class:`NoHistory` before yielding anything when there is no
        local checkout; a read that fails part way just ends the iteration.
        """
        root, rel = self._checkout_of(file)
        store = _object_store(root)
        path = rel.encode()
        walker = Walker(
            store, include=[ObjectID(commit.encode())], paths=[path], since=since,
            max_entries=limit, follow=True,
        )  # fmt: skip
        try:
            for entry in walker:
                change = _change_to(entry.changes(), path)
                if change is None:
                    continue
                old_sha, old_path, new_sha = change
                after = _lines(store, new_sha)
                before = _lines(store, old_sha) if old_sha is not None else None
                message = entry.commit.message.decode("utf-8", errors="replace")
                yield Revision(
                    entry.commit.id.decode(),
                    int(entry.commit.commit_time),
                    message.strip().splitlines()[0][:200] if message.strip() else "",
                    before,
                    after,
                )
                if old_path is not None:
                    path = old_path  # followed across a rename
        except _READ_ERRORS:
            return

    def _checkout_of(self, file: str) -> tuple[Path, str]:
        best = ""
        checkouts = self._checkouts()
        for key in checkouts:
            if file.startswith(key + "/") and len(key) > len(best):
                best = key
        if not best:
            raise NoHistory("history needs a local checkout")  # noqa: TRY003
        return Path(checkouts[best]), file[len(best) + 1 :]


def _object_store(root: Path) -> DiskObjectStore:
    git = root / ".git"
    try:
        if git.is_file():
            pointer = git.read_text(encoding="utf-8").strip()
            if not pointer.startswith("gitdir:"):
                raise NoHistory("the checkout's .git file doesn't name a directory")  # noqa: TRY003
            git = (root / pointer.removeprefix("gitdir:").strip()).resolve()
        commondir = git / "commondir"
        if commondir.is_file():
            git = (git / commondir.read_text(encoding="utf-8").strip()).resolve()
        objects = git / "objects"
        if not objects.is_dir():
            raise NoHistory("the checkout has no Git objects")  # noqa: TRY003
        return DiskObjectStore(str(objects))
    except OSError as exc:
        raise NoHistory(f"the checkout's Git objects can't be read ({exc.strerror})") from exc  # noqa: TRY003


def _change_to(
    changes: list[TreeChange] | list[list[TreeChange | None]], path: bytes
) -> tuple[ObjectID | None, bytes | None, ObjectID] | None:
    """(old blob, old path, new blob) for the change that produced ``path``; first parent wins."""
    for item in changes:
        for change in item if isinstance(item, list) else [item]:
            if not isinstance(change, TreeChange) or change.new is None:
                continue
            if change.new.path == path and change.new.sha is not None:
                if change.old is None or change.old.sha is None:
                    return None, None, change.new.sha
                return change.old.sha, change.old.path, change.new.sha
    return None


def _lines(store: DiskObjectStore, sha: ObjectID) -> tuple[str, ...]:
    blob = store[sha]
    if not isinstance(blob, Blob):
        raise KeyError(sha)
    return tuple(blob.as_raw_string().decode("utf-8", errors="replace").splitlines())


__all__ = ["GitHistory", "NoHistory"]
