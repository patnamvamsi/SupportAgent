"""The system's code as onboarding read it (WP-216): the workspace snapshot, for RCA.

``sources/git/<repo>/<path>`` holds each repository's files, redacted at
ingest; ``code_map.json`` says which directories are each component's code;
``commits.json`` the commit each was read at. The snapshot is re-read when
onboarding writes a new code map, so RCA follows the code onboarding last saw.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

from supportagent.adapters.files.workspace import read_commits
from supportagent.domain.code_trail import CodeRoot, code_roots

CODE_MAP = "code_map.json"
#: Only source files are searched; configuration and docs are not where errors are raised.
_CODE_SUFFIXES = (
    ".py", ".java", ".kt", ".scala", ".js", ".mjs", ".cjs",
    ".ts", ".tsx", ".go", ".rb", ".rs", ".cs",
)  # fmt: skip


class WorkspaceCode:
    def __init__(self, root: Path) -> None:
        self._root = root
        self._stamp: float | None = None
        self._map: Mapping[str, object] = {}
        self._files: dict[str, str] = {}
        self._commits: dict[str, str] = {}

    def roots(self, component: str) -> list[CodeRoot]:
        self._refresh()
        return code_roots(self._map, component)

    def files(self) -> Mapping[str, str]:
        self._refresh()
        return self._files

    def commits(self) -> Mapping[str, str]:
        self._refresh()
        return self._commits

    def _refresh(self) -> None:
        path = self._root / CODE_MAP
        try:
            stamp = path.stat().st_mtime
        except OSError:
            self._stamp, self._map, self._files, self._commits = None, {}, {}, {}
            return
        if stamp == self._stamp:
            return
        data = json.loads(path.read_text(encoding="utf-8"))
        self._map = data if isinstance(data, dict) else {}
        git = self._root / "sources" / "git"
        self._files = {
            p.relative_to(git).as_posix(): p.read_text(encoding="utf-8", errors="replace")
            for p in sorted(git.rglob("*"))
            if p.is_file() and p.suffix in _CODE_SUFFIXES
        }
        self._commits = read_commits(self._root)
        self._stamp = stamp


__all__ = ["CODE_MAP", "WorkspaceCode"]
