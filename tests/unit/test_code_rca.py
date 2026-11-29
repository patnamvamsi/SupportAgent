"""WP-216 (ADR-0022 §5): code-aware RCA, the errors a component logged, found in its code.

Canonical test IDs from 12-wp §WP-216 that live here:
``test_code_frame_located_at_pinned_commit``, ``test_component_repo_mapping_discovered``,
``test_code_claim_without_excerpt_dropped``, ``test_deep_budget_enforced``.
"""

from __future__ import annotations

import base64
import shutil
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from supportagent.adapters.fakes.clock import FrozenClock
from supportagent.adapters.fakes.events import RecordingEventSink
from supportagent.adapters.fakes.ids import SequentialIdGenerator
from supportagent.adapters.files.code_snapshot import CODE_MAP, WorkspaceCode
from supportagent.adapters.files.graph_extract import code_map
from supportagent.adapters.files.workspace import Workspace
from supportagent.adapters.gitsource.reader import GitHubReader, head_commit, read_local
from supportagent.app.code_rca import CodePolicy, CodeTrail, DeepBudget
from supportagent.app.rca import Budget, Knowledge, RcaCase, RcaService
from supportagent.bootstrap import build_code_map, load_plugins
from supportagent.domain.code_trail import CodeRoot, errors_in, locate
from supportagent.domain.model.catalog import ServiceEntry
from supportagent.domain.onboarding import IngestedFiles
from supportagent.domain.slots import SlotName
from supportagent.domain.trace import TraceContext
from supportagent.ports.tools import ToolResult
from tests.unit.test_rca import ScriptedLLM

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
SHA = "0123456789abcdef0123456789abcdef01234567"
SERVICE = ServiceEntry(name="feed")
OPENED = 1_790_000_000
TRACE = TraceContext("acme", "tr_code", "rca_case_1")

FEED = """import logging

log = logging.getLogger(__name__)


class FeedError(Exception):
    pass


def fetch(client):
    reply = client.get("/ticks")
    if reply.status != 200:
        raise FeedError(f"upstream refused: {reply.status}")
    return reply.json()["data"]


def run(client, url, attempt):
    try:
        return fetch(client)
    except ValueError as exc:
        log.error(f"Could not decode {url} on attempt {attempt}: {exc}")
"""
MAIN = """from app import feed


def tick(client):
    rows = feed.fetch(client)
    return len(rows)
"""
TRACEBACK = [
    "Traceback (most recent call last):",
    '  File "/usr/local/lib/python3.12/site-packages/apscheduler/executors/base.py", line 125,'
    " in run_job",
    '  File "/svc/app/main.py", line 5, in tick',
    "    rows = feed.fetch(client)",
    '  File "/svc/app/feed.py", line 14, in fetch',
    '    return reply.json()["data"]',
    "KeyError: 'data'",
]


def _checkout(root: Path) -> Path:
    """A repository checkout with a ``.git`` whose HEAD names a branch (no git binary)."""
    repo = root / "feed-repo"
    (repo / "app").mkdir(parents=True)
    (repo / "app" / "feed.py").write_text(FEED)
    (repo / "app" / "main.py").write_text(MAIN)
    (repo / "Dockerfile").write_text("FROM python:3.12-slim\nWORKDIR /svc\nCOPY . .\n")
    git = repo / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    (git / "refs" / "heads" / "main").write_text(SHA + "\n")
    return repo


def _workspace(tmp_path: Path, *, container: str | None = "/svc") -> Path:
    """An onboarding workspace whose snapshot and code map hold the checkout."""
    found = IngestedFiles()
    read_local(
        str(_checkout(tmp_path / "system")),
        ["**/*"],
        max_files=50,
        max_file_bytes=100_000,
        into=found,
    )
    ws = Workspace(tmp_path / "ws")
    ws.prepare("system: {}\n")
    ws.replace_repos(found.repos, found.files, found.commits)
    ws.write_artifact(
        CODE_MAP,
        {
            "v": 1,
            "components": {"service:feed": [{"directory": "feed-repo", "container": container}]},
        },
    )
    return ws.root


class FakeLogs:
    """``logs.search`` as the registry serves it: as of a time, lines newest first."""

    def __init__(self, lines: list[str], *, replayable: bool = True) -> None:
        self._lines = lines
        self._replayable = replayable
        self.calls: list[tuple[Mapping[str, object], datetime]] = []

    @property
    def names(self) -> frozenset[str]:
        return frozenset({"logs.search"})

    def replayable(self, name: str) -> bool:
        return self._replayable

    def call_as_of(
        self,
        name: str,
        template: Mapping[str, object],
        service: ServiceEntry,
        trace: TraceContext,
        *,
        at: datetime,
    ) -> ToolResult:
        self.calls.append((template, at))
        matches = [
            {"ts": f"2026-09-21T10:00:{n:02d}Z", "line": line, "labels": {}}
            for n, line in enumerate(self._lines)
        ]
        return ToolResult(
            {"query": "q", "window_min": 60, "count": len(matches), "matches": matches[::-1]}
        )


def _trail(ws: Path, logs: FakeLogs, **policy: int) -> CodeTrail:
    return CodeTrail(
        tools=logs,
        source=WorkspaceCode(ws),
        policy=CodePolicy(**policy),  # type: ignore[arg-type]
        redact=lambda text: text.replace("hunter2", "<SECRET>"),
    )


# --- reading errors from logs -----------------------------------------------------------


def test_errors_are_read_from_traces_and_logged_lines() -> None:
    lines = [
        *TRACEBACK,
        "2026-09-21 10:00:05,001 [ERROR] app.feed: Could not decode http://x/a on attempt 1: bad",
        "2026-09-21 10:05:05,001 [ERROR] app.feed: Could not decode http://x/a on attempt 1: bad",
        "2026-09-21 10:06:00,000 INFO app.feed: polled",
        "java.lang.IllegalStateException: pool closed",
        "\tat com.acme.store.Pool.get(Pool.java:42)",
        "\tat com.acme.api.Handler.run(Handler.java:10)",
        "TypeError: Cannot read properties of undefined (reading 'id')",
        "    at parse (/srv/app/parse.js:12:7)",
        "    at main (/srv/app/index.js:3:1)",
    ]
    python, logged, java, node = errors_in(lines)
    assert python.text == "KeyError: 'data'" and python.frames[-1].path == "/svc/app/feed.py"
    assert logged.kind == "logged" and logged.logger == "app.feed" and logged.count == 2
    assert java.frames[-1].path == "com/acme/store/Pool.java" and java.frames[-1].line == 42
    assert node.frames[-1].path == "/srv/app/parse.js" and node.frames[-1].function == "parse"


def test_code_frame_located_at_pinned_commit(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    code = WorkspaceCode(ws)
    assert code.commits() == {"feed-repo": SHA}, "the commit the checkout's HEAD names"
    (error,) = errors_in(TRACEBACK)
    placed = locate(error, code.roots("feed"), code.files(), code.commits())
    raised, caller = placed.located
    assert (raised.file, raised.line, raised.function) == ("feed-repo/app/feed.py", 14, "fetch")
    assert raised.commit == SHA and raised.ref() == f"feed-repo/app/feed.py:14@{SHA[:12]}"
    assert (14, '    return reply.json()["data"]') in raised.excerpt
    assert (caller.file, caller.line) == ("feed-repo/app/main.py", 5), "then its caller"
    # Without the image path, the longest unique suffix still finds it.
    by_suffix = locate(error, [CodeRoot("feed-repo")], code.files(), code.commits())
    assert by_suffix.located[0].file == "feed-repo/app/feed.py"


def test_a_logged_message_is_found_by_its_string_and_logger() -> None:
    files = {"r/app/feed.py": FEED, "r/app/other.py": 'log.error("Could not decode the {x}")\n'}
    (error,) = errors_in(
        ["2026-09-21 10:00:05 [ERROR] app.feed: Could not decode http://x/a.zip on attempt 2: bad"]
    )
    (found,) = locate(error, [CodeRoot("r")], files).located
    assert (found.file, found.line, found.how, found.function) == (
        "r/app/feed.py",
        21,
        "message",
        "run",
    )


def test_library_frames_and_ambiguous_paths_are_never_guessed() -> None:
    files = {"r/a/util.py": "x = 1\n" * 10, "r/b/util.py": "x = 1\n" * 10}
    (error,) = errors_in(
        [
            "Traceback (most recent call last):",
            '  File "/usr/lib/python3/dist-packages/requests/api.py", line 5, in get',
            '  File "/srv/util.py", line 3, in helper',
            "RuntimeError: boom",
        ]
    )
    placed = locate(error, [CodeRoot("r")], files)
    assert not placed.located and placed.why == "no frame is in this component's code"


def test_installed_library_frames_never_count_as_code(tmp_path: Path) -> None:
    files = {"r/site-packages/lib.py": "def f():\n    raise X\n"}
    (error,) = errors_in(
        [
            "Traceback (most recent call last):",
            '  File "/venv/lib/python3.12/site-packages/lib.py", line 2, in f',
            "RuntimeError: boom!",
        ]
    )
    assert not locate(error, [CodeRoot("r")], files).located


# --- onboarding ---------------------------------------------------------------------------


def test_component_repo_mapping_discovered(tmp_path: Path) -> None:
    files = {
        p.relative_to(ROOT / "evals/live/system-d/sources").as_posix(): p.read_text()
        for p in sorted((ROOT / "evals/live/system-d/sources/git").rglob("*"))
        if p.is_file()
    }
    plugins = load_plugins()
    declared = [(p.manifest.id, e) for p in plugins for e in p.manifest.provides.extractors]
    found = code_map(files, declared)
    assert found["service:writer"] == [("git/writer", "/app")], "Compose build + Dockerfile COPY"
    assert set(found) >= {"service:feed", "service:api", "service:writer"}
    # The graph step writes it to the workspace, for RCA.
    ws = tmp_path / "ws"
    shutil.copytree(ROOT / "evals/live/system-d/sources/git", ws / "sources" / "git" / "git")
    (ws / "sources" / "servicenow").mkdir()
    for name in ("incidents", "problems", "changes"):
        (ws / "sources" / "servicenow" / f"{name}.yaml").write_text("[]\n")
    (ws / "sources" / "servicenow" / "cmdb.yaml").write_text("{cis: [], relationships: []}\n")
    (ws / "system.yaml").write_text("system: {id: d, name: D}\n")
    document = build_code_map(ws)
    assert document["components"]["service:writer"] == [  # type: ignore[index]
        {"directory": "git/writer", "container": "/app"}
    ]


def test_head_commit_reads_packed_refs_detached_heads_and_worktree_files(tmp_path: Path) -> None:
    packed = tmp_path / "packed" / ".git"
    packed.mkdir(parents=True)
    (packed / "HEAD").write_text("ref: refs/heads/main\n")
    (packed / "packed-refs").write_text(f"# pack-refs with: peeled\n{SHA} refs/heads/main\n")
    assert head_commit(packed) == SHA
    detached = tmp_path / "detached" / ".git"
    detached.mkdir(parents=True)
    (detached / "HEAD").write_text(SHA + "\n")
    assert head_commit(detached) == SHA
    pointer = tmp_path / "wt" / ".git"
    pointer.parent.mkdir()
    pointer.write_text(f"gitdir: {detached}\n")
    assert head_commit(pointer) == SHA
    assert head_commit(tmp_path / "none" / ".git") is None


def test_github_files_are_read_at_the_branchs_commit() -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        asked.append(f"{path}?{request.url.query.decode()}")
        if path == "/orgs/ada/repos":
            return httpx.Response(200, json=[{"name": "feed", "default_branch": "main"}])
        if path == "/repos/ada/feed/commits/main":
            return httpx.Response(200, json={"sha": SHA})
        if path == f"/repos/ada/feed/git/trees/{SHA}":
            return httpx.Response(200, json={"tree": [{"path": "a.py", "type": "blob", "size": 3}]})
        if path == "/repos/ada/feed/contents/a.py":
            return httpx.Response(200, json={"content": base64.b64encode(b"x=1").decode()})
        return httpx.Response(404)

    found = IngestedFiles()
    GitHubReader(token=None, transport=httpx.MockTransport(handler)).read(
        "ada/feed", ["**/*.py"], max_files=5, max_file_bytes=100, into=found
    )
    assert found.commits == {"feed": SHA} and found.files == {"feed/a.py": "x=1"}
    assert f"/repos/ada/feed/contents/a.py?ref={SHA}" in asked, "every file at the same commit"


# --- RCA ------------------------------------------------------------------------------------


def test_code_claim_without_excerpt_dropped(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    logs = FakeLogs(
        [
            *TRACEBACK,
            "2026-09-21 10:00:09 [ERROR] app.feed: something nobody wrote in this code base",
        ]
    )
    found = _trail(ws, logs).follow(SERVICE, OPENED, DeepBudget(), TRACE)
    newest, oldest = found.evidence
    assert not newest.located and newest.placement.why, "listed, with why"
    assert oldest.located
    (claim,) = found.claims
    assert claim.cites == [oldest.id] and "code" in claim.tags
    assert claim.text == "feed raised KeyError: 'data' at feed-repo/app/feed.py:14 in fetch"
    template, at = logs.calls[0]
    assert str(template["query"]).startswith('{service="{{service}}"} |~ `(?i)(traceback')
    assert at == datetime.fromtimestamp(OPENED + 120, UTC), "as of the case's opening"


def test_deep_budget_enforced(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    lines = [
        *TRACEBACK,
        "2026-09-21 10:00:08 [ERROR] app.feed: Could not decode http://x/a on attempt 3: bad",
    ]
    none_left = _trail(ws, FakeLogs(lines)).follow(
        SERVICE, OPENED, DeepBudget(max_tool_calls=0), TRACE
    )
    assert none_left.note == "the code budget allows no log read" and not none_left.evidence
    one = _trail(ws, FakeLogs(lines)).follow(SERVICE, OPENED, DeepBudget(max_errors=1), TRACE)
    assert [e.error.kind for e in one.evidence] == ["logged"], "the most recent error only"
    # Entailing the code claims spends the deep budget, never the runbook's.
    llm = ScriptedLLM({SlotName.ENTAIL: lambda _: {"verdict": "supports"}})
    rca = _rca(ws, FakeLogs(lines), llm, DeepBudget(max_tokens=0))
    artifact = rca.run(_case(), _budget())
    assert SlotName.ENTAIL not in llm.calls
    assert all("speculation" in c.tags for c in artifact.claims if "code" in c.tags)


def test_rca_places_the_error_and_entails_its_claim_without_changing_the_outcome(
    tmp_path: Path,
) -> None:
    ws = _workspace(tmp_path)
    lines = [*TRACEBACK[:-1], "KeyError: 'data' token=hunter2"]
    seen: list[Mapping[str, str]] = []

    def entail(variables: Mapping[str, str]) -> object:
        seen.append(variables)
        return {"verdict": "supports"}

    artifact = _rca(ws, FakeLogs(lines), ScriptedLLM({SlotName.ENTAIL: entail})).run(
        _case(), _budget()
    )
    assert artifact.outcome == "INCONCLUSIVE" and artifact.plan == "none", "outcome unchanged"
    (claim,) = artifact.claims
    assert claim.sendable and claim.cites == ["code-1"]
    assert '14:     return reply.json()[\\"data\\"]' in seen[0]["evidence"], "checked against code"
    body = artifact.as_dict()["code"]
    (exhibit,) = body["evidence"]  # type: ignore[index]
    assert exhibit["located"][0]["commit"] == SHA
    assert "hunter2" not in str(body) and "<SECRET>" in exhibit["log"], "redacted"


def test_no_log_store_or_no_code_reads_nothing(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    assert (
        _trail(ws, FakeLogs([], replayable=False)).follow(SERVICE, OPENED, DeepBudget(), TRACE).note
        == "no log store is configured"
    )
    other = ServiceEntry(name="billing")
    assert (
        _trail(ws, FakeLogs(TRACEBACK)).follow(other, OPENED, DeepBudget(), TRACE).note
        == "onboarding found no code for this component"
    )


def _case() -> RcaCase:
    return RcaCase(
        id="case_1",
        tenant_id="acme",
        trace_id="tr_code",
        service=SERVICE,
        classification="runtime/down",
        severity="P2",
        origin="alert",
        opened_ts=OPENED,
    )


def _budget() -> Budget:
    return Budget()


def _rca(ws: Path, logs: FakeLogs, llm: ScriptedLLM, deep: DeepBudget | None = None) -> RcaService:
    return RcaService(
        knowledge=Knowledge(runbooks=[], probes={}, excludes={}),
        tools=logs,  # type: ignore[arg-type]
        llm=llm,
        events=RecordingEventSink(),
        ids=SequentialIdGenerator(),
        clock=FrozenClock(start=datetime(2026, 9, 21, 10, 5, tzinfo=UTC)),
        prior={},
        code=_trail(ws, logs),
        deep_budget=deep,
    )
