"""WP-216 part 2 (ADR-0026): recent changes to the lines an error was placed on, and C3.

Canonical test IDs from 12-wp §WP-216 that live here:
``test_correlation_links_cases_sharing_change``, ``test_linked_cases_each_gated``.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from dulwich.index import commit_tree
from dulwich.objects import Blob, Commit, ObjectID
from dulwich.refs import Ref
from dulwich.repo import Repo
from fastapi.testclient import TestClient
from sqlalchemy import text

from supportagent.adapters.fakes.oidc import FakeOIDC
from supportagent.adapters.files.code_snapshot import CODE_MAP, WorkspaceCode
from supportagent.adapters.files.workspace import Workspace, read_checkouts
from supportagent.adapters.gitsource.history import GitHistory
from supportagent.adapters.gitsource.reader import read_local
from supportagent.app.code_rca import CodePolicy, CodeTrail, DeepBudget
from supportagent.domain.code_history import NoHistory, Revision, changes_to, shared_changes
from supportagent.domain.onboarding import IngestedFiles
from supportagent.domain.slots import SlotName
from tests.unit.api_support import ADA, TENANT, login, make_client
from tests.unit.test_code_rca import (
    FEED,
    MAIN,
    OPENED,
    SERVICE,
    TRACE,
    TRACEBACK,
    FakeLogs,
    _budget,
    _case,
    _rca,
    _workspace,
)
from tests.unit.test_rca import ScriptedLLM

pytestmark = pytest.mark.unit

DAY = 86_400


def _rev(sha: str, ts: int, before: str | None, after: str) -> Revision:
    return Revision(
        sha, ts, f"commit {sha}", tuple(before.splitlines()) if before is not None else None,
        tuple(after.splitlines()),
    )  # fmt: skip


def _current(text_: str, lines: Iterable[int]) -> dict[int, str]:
    rows = text_.splitlines()
    return {n: rows[n - 1] for n in lines}


# --- following lines back through revisions (domain) -------------------------------------


def test_line_history_attributes_changed_lines() -> None:
    v1 = "a\nb\nc\nd\n"
    v2 = "a\nB\nc\nd\n"  # changes line 2
    v3 = "a\nB\nc\nD\n"  # changes line 4
    revisions = [_rev("c3", 300, v2, v3), _rev("c2", 200, v1, v2), _rev("c1", 100, None, v1)]
    found = changes_to([2, 3, 4], _current(v3, [2, 3, 4]), revisions, max_changes=5)
    assert [(c.sha, c.lines) for c in found.changes] == [
        ("c3", (4,)),
        ("c2", (2,)),
        ("c1", (3,)),
    ], "each line goes to the commit that last changed it"
    capped = changes_to([2, 3, 4], _current(v3, [2, 3, 4]), revisions, max_changes=1)
    assert [c.sha for c in capped.changes] == ["c3"]


def test_line_history_follows_moved_lines() -> None:
    v1 = "x = 1\ndef f():\n    return x\n"
    v2 = "x = 1\ndef f():\n    return x + 1\n"  # line 3 changed
    v3 = "import os\n\nx = 1\ndef f():\n    return x + 1\n"  # two lines inserted above
    revisions = [_rev("c3", 300, v2, v3), _rev("c2", 200, v1, v2)]
    found = changes_to([5], _current(v3, [5]), revisions, max_changes=5)
    assert [(c.sha, c.lines) for c in found.changes] == [("c2", (5,))], (
        "the insertion above moved line 5 to line 3; the change to it was c2's"
    )
    untouched = changes_to([4], _current(v3, [4]), revisions, max_changes=5)
    assert not untouched.changes and untouched.note == "these lines didn't change in the window"


def test_line_history_skips_dirty_worktree() -> None:
    v1 = "a\nb\n"
    found = changes_to([2], {2: "b, edited locally"}, [_rev("c1", 100, None, v1)], max_changes=3)
    assert not found.changes
    assert found.note == "the working tree differs from its commit at these lines"
    empty = changes_to([2], {2: "b"}, [], max_changes=3)
    assert empty.note == "no commit in the window touched this file"


# --- a real repository, read with dulwich (adapter) ---------------------------------------


def _commit(
    repo: Repo, files: dict[str, str], ts: int, message: str, parent: bytes | None
) -> bytes:
    entries = []
    for path, body in files.items():
        blob = Blob.from_string(body.encode())
        repo.object_store.add_object(blob)
        entries.append((path.encode(), blob.id, 0o100644))
    commit = Commit()
    commit.tree = commit_tree(repo.object_store, entries)
    commit.parents = [ObjectID(parent)] if parent else []
    commit.author = commit.committer = b"Dev <dev@example.invalid>"
    commit.author_time = commit.commit_time = ts
    commit.author_timezone = commit.commit_timezone = 0
    commit.message = message.encode()
    repo.object_store.add_object(commit)
    return bytes(commit.id)


def _git_checkout(root: Path) -> tuple[Path, list[bytes]]:
    """``feed-repo`` as a real Git repository: three commits to app/feed.py."""
    repo_dir = root / "feed-repo"
    (repo_dir / "app").mkdir(parents=True)
    docker = "FROM python:3.12-slim\nWORKDIR /svc\nCOPY . .\n"
    headless = FEED.split("\n", 2)[2]  # without "import logging" and its blank line
    old = headless.replace('return reply.json()["data"]', "return reply.json()")
    repo = Repo.init(str(repo_dir))
    shas: list[bytes] = []
    for files, ts, message in (
        ({"app/feed.py": old}, OPENED - 40 * DAY, "First feed"),
        ({"app/feed.py": headless}, OPENED - 2 * DAY, "Read the data field"),
        ({"app/feed.py": FEED}, OPENED - 1 * DAY, "Log with the module logger"),
    ):
        everything = {"app/main.py": MAIN, "Dockerfile": docker, **files}
        shas.append(_commit(repo, everything, ts, message, shas[-1] if shas else None))
    repo.refs[Ref(b"refs/heads/main")] = ObjectID(shas[-1])
    repo.refs.set_symbolic_ref(Ref(b"HEAD"), Ref(b"refs/heads/main"))
    (repo_dir / "app" / "feed.py").write_text(FEED)
    (repo_dir / "app" / "main.py").write_text(MAIN)
    (repo_dir / "Dockerfile").write_text(docker)
    return repo_dir, shas


def _git_workspace(tmp_path: Path) -> tuple[Path, list[bytes]]:
    repo_dir, shas = _git_checkout(tmp_path / "system")
    found = IngestedFiles()
    read_local(str(repo_dir), ["**/*"], max_files=50, max_file_bytes=100_000, into=found)
    ws = Workspace(tmp_path / "ws")
    ws.prepare("system: {}\n")
    ws.replace_repos(found.repos, found.files, found.commits, found.checkouts)
    ws.write_artifact(
        CODE_MAP,
        {"v": 1, "components": {"service:feed": [{"directory": "feed-repo", "container": "/svc"}]}},
    )
    return ws.root, shas


def test_git_history_reads_real_repository(tmp_path: Path) -> None:
    ws, shas = _git_workspace(tmp_path)
    assert read_checkouts(ws) == {"feed-repo": str((tmp_path / "system" / "feed-repo").resolve())}
    history = GitHistory(lambda: read_checkouts(ws))
    head = shas[-1].decode()
    revisions = list(history.revisions("feed-repo/app/feed.py", head, since=0, limit=10))
    assert [r.subject for r in revisions] == [
        "Log with the module logger",
        "Read the data field",
        "First feed",
    ]
    assert revisions[-1].before is None, "the first commit added the file"
    recent = list(
        history.revisions("feed-repo/app/feed.py", head, since=OPENED - 30 * DAY, limit=10)
    )
    assert len(recent) == 2, "the window ends the walk"
    with pytest.raises(NoHistory, match="local checkout"):
        list(history.revisions("elsewhere/app.py", head, since=0, limit=10))

    trail = CodeTrail(
        tools=FakeLogs(TRACEBACK),
        source=WorkspaceCode(ws),
        policy=CodePolicy(),
        redact=lambda s: s,
        history=history,
    )
    found = trail.follow(SERVICE, OPENED, DeepBudget(), TRACE)
    (evidence,) = found.evidence
    (change,) = evidence.history.changes  # type: ignore[union-attr]
    assert change.sha == shas[1].decode() and change.lines == (14,), (
        "line 14 was line 12 before the logger import; 'Read the data field' changed it"
    )
    claims = {c.text for c in found.claims}
    assert (
        f"In feed-repo/app/feed.py, line 14 last changed in commit {shas[1].decode()[:12]} "
        "on 2026-09-19, 2 day(s) before the case opened"
    ) in claims


# --- RCA ------------------------------------------------------------------------------------


class FakeHistory:
    def __init__(self, revisions: list[Revision]) -> None:
        self._revisions = revisions
        self.asked: list[tuple[str, str, int, int]] = []

    def revisions(self, file: str, commit: str, *, since: int, limit: int) -> list[Revision]:
        self.asked.append((file, commit, since, limit))
        return self._revisions


def test_change_claims_are_entailed_and_later_changes_marked(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    before_fix = FEED.replace('client.get("/ticks")', 'client.get("/tick")')
    older = before_fix.replace('return reply.json()["data"]', "return reply.json()")
    history = FakeHistory(
        [
            _rev("f" * 40, OPENED + DAY, before_fix, FEED),  # line 11, after the case
            _rev("e" * 40, OPENED - 3 * DAY, older, before_fix),  # line 14
        ]
    )
    seen: list[str] = []

    def entail(variables: Any) -> object:
        seen.append(variables["claim"])
        return {"verdict": "supports"}

    rca = _rca(ws, FakeLogs(TRACEBACK), ScriptedLLM({SlotName.ENTAIL: entail}))
    rca._code._history = history  # type: ignore[union-attr]
    artifact = rca.run(_case(), _budget())
    assert artifact.outcome == "INCONCLUSIVE", "outcome unchanged"
    exhibit = artifact.as_dict()["code"]["evidence"][0]  # type: ignore[index]
    assert [(c["commit"][0], c["lines"], c["after_case"]) for c in exhibit["changes"]] == [
        ("f", [11], True),
        ("e", [14], False),
    ]
    (change,) = [c for c in artifact.claims if "change" in c.tags]
    assert change.text == (
        f"In feed-repo/app/feed.py, line 14 last changed in commit {'e' * 12} "
        "on 2026-09-18, 3 day(s) before the case opened"
    ), "the change after the case is shown, never claimed"
    assert change.text in seen and change.sendable, "entailed like any other claim"
    (asked,) = history.asked
    assert asked[0] == "feed-repo/app/feed.py" and asked[2] == OPENED - 30 * DAY


def test_github_source_has_no_local_history(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)  # read_local of a checkout with a hand-made .git, no objects
    trail = CodeTrail(
        tools=FakeLogs(TRACEBACK),
        source=WorkspaceCode(ws),
        policy=CodePolicy(),
        redact=lambda s: s,
        history=GitHistory(lambda: {}),
    )
    (evidence,) = trail.follow(SERVICE, OPENED, DeepBudget(), TRACE).evidence
    assert evidence.as_dict()["history"] == "history needs a local checkout"


# --- correlation (C3) ----------------------------------------------------------------------


def _artifact(outcome: str, changes: list[dict[str, object]]) -> dict[str, object]:
    return {
        "outcome": outcome,
        "reason": "r",
        "plan": "none",
        "evidence": [],
        "claims": [],
        "code": {
            "evidence": [
                {
                    "id": "code-1",
                    "kind": "trace",
                    "error": "KeyError: 'data'",
                    "count": 1,
                    "logger": None,
                    "seen": "",
                    "log": "",
                    "located": [],
                    "why": "not found",
                    "changes": changes,
                    "history": None,
                }
            ],
            "note": None,
            "budget": {},
        },
    }


def test_shared_changes_ignore_changes_after_the_case() -> None:
    mine = _artifact("SUPPORTED", [{"commit": "abc", "after_case": False}])
    others = [
        ("case_b", _artifact("INCONCLUSIVE", [{"commit": "abc", "after_case": False}])),
        ("case_c", _artifact("INCONCLUSIVE", [{"commit": "abc", "after_case": True}])),
        ("case_d", _artifact("INCONCLUSIVE", [{"commit": "def", "after_case": False}])),
    ]
    assert shared_changes(mine, others) == [{"case": "case_b", "commits": ["abc"]}]


@pytest.fixture
def client(db: Any, clock: Any, ids: Any, master_key: bytes) -> tuple[TestClient, FakeOIDC]:
    oidc = FakeOIDC()
    return make_client(db, clock, ids, master_key, oidc), oidc


def _seed_linked(db: Any) -> None:
    sha = "a" * 40
    rows = (
        ("case_a", "feed", _artifact("SUPPORTED", [{"commit": sha, "after_case": False}])),
        ("case_b", "ticks", _artifact("INCONCLUSIVE", [{"commit": sha, "after_case": False}])),
        ("case_c", "feed", _artifact("INCONCLUSIVE", [{"commit": sha, "after_case": True}])),
    )
    with db.begin() as conn:
        for case_id, service, artifact in rows:
            conn.execute(
                text(
                    "INSERT INTO cases (id, tenant_id, fingerprint, origin, service, status,"
                    " opened_ts, last_alert_ts, trace_id) VALUES (:id, :t, :fp, 'alert', :svc,"
                    " 'triaged', 100, 200, :tr)"
                ),
                {"id": case_id, "t": TENANT, "fp": f"fp_{case_id}", "svc": service,
                 "tr": f"tr_{case_id}"},
            )  # fmt: skip
            conn.execute(
                text(
                    "INSERT INTO rca_artifacts (id, tenant_id, case_id, outcome, artifact_json,"
                    " created_ts) VALUES (:id, :t, :c, :o, :aj, 0)"
                ),
                {"id": f"rca_{case_id}", "t": TENANT, "c": case_id,
                 "o": artifact["outcome"], "aj": json.dumps(artifact)},
            )  # fmt: skip


def test_correlation_links_cases_sharing_change(
    db: Any, client: tuple[TestClient, FakeOIDC]
) -> None:
    _seed_linked(db)
    http, oidc = client
    login(http, oidc, ADA)
    page = http.get("/ui/cases/case_a").text
    assert "Shares a recent change with" in page and 'href="/ui/cases/case_b"' in page
    assert 'href="/ui/cases/case_c"' not in page, "a change after the case opened isn't shared"
    assert 'href="/ui/cases/case_a"' in http.get("/ui/cases/case_b").text, "both ways"


def test_linked_cases_each_gated(db: Any, client: tuple[TestClient, FakeOIDC]) -> None:
    _seed_linked(db)
    http, oidc = client
    login(http, oidc, ADA)

    def state() -> tuple[object, ...]:
        with db.connect() as conn:
            return (
                conn.execute(text("SELECT COUNT(*) FROM proposals")).scalar(),
                conn.execute(text("SELECT COUNT(*) FROM outbox")).scalar(),
                tuple(
                    conn.execute(
                        text("SELECT case_id, outcome FROM rca_artifacts ORDER BY case_id")
                    ).all()
                ),
            )

    before = state()
    http.get("/ui/cases/case_a")
    http.get("/ui/cases/case_b")
    assert state() == before, "a link proposes nothing and moves no outcome between cases"
    assert before[2] == (
        ("case_a", "SUPPORTED"),
        ("case_b", "INCONCLUSIVE"),
        ("case_c", "INCONCLUSIVE"),
    ), "case_b keeps its own RCA: A's supported cause isn't copied to it"


def test_change_dates_are_utc() -> None:
    change = changes_to(
        [1], {1: "a"}, [_rev("c1", OPENED - DAY, None, "a\n")], max_changes=1
    ).changes[0]
    assert (
        change.as_dict(OPENED)["date"]
        == datetime.fromtimestamp(OPENED - DAY, UTC).date().isoformat()
    )
