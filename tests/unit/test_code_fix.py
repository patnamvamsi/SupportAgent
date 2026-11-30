"""WP-216 part 3 (ARCH §5.2, §5.6): the reranker orders code exhibits, and a suggested fix.

Canonical test IDs from 12-wp §WP-216 that live here: ``test_reranker_orders_not_creates``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

import pytest

from supportagent.adapters.fakes.clock import FrozenClock
from supportagent.adapters.fakes.events import RecordingEventSink
from supportagent.adapters.fakes.ids import SequentialIdGenerator
from supportagent.adapters.files.code_snapshot import WorkspaceCode
from supportagent.app.code_rca import CodePolicy, CodeTrail, DeepBudget
from supportagent.app.rca import Knowledge, RcaService
from supportagent.domain.code_fix import Refused, SuggestedFix, fix_diff, reorder
from supportagent.domain.slots import SlotName
from tests.unit.test_code_rca import (
    FEED,
    OPENED,
    SERVICE,
    TRACE,
    TRACEBACK,
    FakeLogs,
    _budget,
    _case,
    _workspace,
)
from tests.unit.test_rca import ScriptedLLM

pytestmark = pytest.mark.unit

#: Two logged errors before the traceback, newest last (the log store's order is oldest first).
LOGGED = [
    "2026-09-21 09:59:01 [ERROR] app.feed: Could not decode http://x/a on attempt 1: bad",
    "2026-09-21 09:59:02 [ERROR] app.feed: Could not decode http://x/b on attempt 2: bad",
]


def _trail(ws: Path, logs: FakeLogs, llm: ScriptedLLM | None, **policy: int) -> CodeTrail:
    return CodeTrail(
        tools=logs,
        source=WorkspaceCode(ws),
        policy=CodePolicy(**policy),  # type: ignore[arg-type]
        redact=lambda text: text.replace("hunter2", "<SECRET>"),
        llm=llm,
    )


# --- the reranker -----------------------------------------------------------------------


def test_reranker_orders_not_creates(tmp_path: Path) -> None:
    assert reorder(["a", "b", "c"], ["c", "zz", "c", "a"]) == ["c", "a", "b"], (
        "invented and repeated ids are ignored; one left out keeps its place after"
    )
    ws = _workspace(tmp_path)
    asked: list[Mapping[str, str]] = []

    def rank(variables: Mapping[str, str]) -> object:
        asked.append(variables)
        ids = [c["id"] for c in json.loads(variables["candidates"])]
        return {"order": ["e99", ids[-1], ids[-1], "bogus"]}  # the oldest, plus inventions

    llm = ScriptedLLM({SlotName.RERANK: rank})
    logs = FakeLogs([*TRACEBACK, *LOGGED])
    found = _trail(ws, logs, llm, max_errors=1).follow(
        SERVICE, OPENED, DeepBudget(max_errors=1), TRACE, about="runtime/down P2 feed stalled"
    )
    assert found.ranked_by == "rerank" and found.considered == 3
    (kept,) = found.evidence
    assert kept.id == "code-1" and kept.error.kind == "trace", "the ranked-first, renumbered"
    (variables,) = asked
    assert variables["case"] == "runtime/down P2 feed stalled" and variables["keep"] == "1"
    texts = {c["error"] for c in json.loads(variables["candidates"])}
    assert len(texts) == 3, "only the errors read are offered"
    # No slot (or a failed call): the most recent are kept, nothing reordered.
    recency = _trail(ws, logs, ScriptedLLM({}), max_errors=1).follow(
        SERVICE, OPENED, DeepBudget(max_errors=1), TRACE
    )
    assert recency.ranked_by == "recency" and recency.evidence[0].error.kind == "logged"


def test_reranker_spends_the_deep_budget(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    llm = ScriptedLLM({SlotName.RERANK: lambda _: {"order": []}})
    found = _trail(ws, FakeLogs([*TRACEBACK, *LOGGED]), llm, max_errors=1).follow(
        SERVICE, OPENED, DeepBudget(max_errors=1, max_tokens=10), TRACE
    )
    assert SlotName.RERANK not in llm.calls and found.ranked_by == "recency"


# --- the suggested fix ------------------------------------------------------------------


def test_fix_diff_stays_inside_the_lines_it_was_shown() -> None:
    text = FEED.splitlines()
    shown = range(11, 18)
    ok = fix_diff(
        "r/app/feed.py", text, shown=shown, start=14, end=14,
        lines=['    return reply.json().get("data", [])'], max_lines=6, why="guard",
    )  # fmt: skip
    assert isinstance(ok, SuggestedFix)
    assert '-    return reply.json()["data"]' in ok.diff
    assert '+    return reply.json().get("data", [])' in ok.diff
    assert ok.diff.startswith("--- a/r/app/feed.py\n+++ b/r/app/feed.py")

    def refused(**answer: object) -> str:
        got = fix_diff("f", text, shown=shown, max_lines=2, why="", **answer)  # type: ignore[arg-type]
        assert isinstance(got, Refused)
        return got.why

    assert refused(start=3, end=3, lines=["x"]) == "the fix reaches outside the lines it was shown"
    assert refused(start=11, end=14, lines=["x"]) == "the fix changes more than 2 lines"
    assert refused(start=14, end=14, lines=[text[13]]) == "the fix changes nothing"
    assert refused(start=14, end=14, lines=["a\nb"]) == "a replacement line holds a line break"


def _service(ws: Path, llm: ScriptedLLM) -> RcaService:
    logs = FakeLogs(TRACEBACK)
    return RcaService(
        knowledge=Knowledge(runbooks=[], probes={}, excludes={}),
        tools=logs,  # type: ignore[arg-type]
        llm=llm,
        events=RecordingEventSink(),
        ids=SequentialIdGenerator(),
        clock=FrozenClock(start=datetime(2026, 9, 21, 10, 5, tzinfo=UTC)),
        prior={},
        code=_trail(ws, logs, llm),
    )


def test_a_fix_is_suggested_only_where_the_placement_held(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    seen: list[Mapping[str, str]] = []

    def fix(variables: Mapping[str, str]) -> object:
        seen.append(variables)
        return {
            "start": 14,
            "end": 14,
            "lines": ['    return reply.json().get("data", [])  # token=hunter2'],
            "why": "The reply had no data field.",
        }

    held = ScriptedLLM(
        {SlotName.ENTAIL: lambda _: {"verdict": "supports"}, SlotName.SUGGEST_FIX: fix}
    )
    artifact = _service(ws, held).run(_case(), _budget())
    assert artifact.outcome == "INCONCLUSIVE", "outcome unchanged"
    exhibit = artifact.as_dict()["code"]["evidence"][0]  # type: ignore[index]
    assert exhibit["fix"]["why"] == "The reply had no data field."
    assert '+    return reply.json().get("data", [])' in exhibit["fix"]["diff"]
    assert "hunter2" not in exhibit["fix"]["diff"], "the answer is redacted too"
    (variables,) = seen
    assert "14:     return reply.json()" in variables["excerpt"] and variables["max_lines"] == "6"

    contradicted = ScriptedLLM(
        {SlotName.ENTAIL: lambda _: {"verdict": "contradicts"}, SlotName.SUGGEST_FIX: fix}
    )
    artifact = _service(ws, contradicted).run(_case(), _budget())
    assert SlotName.SUGGEST_FIX not in contradicted.calls, "no fix for a placement that didn't hold"
    assert artifact.as_dict()["code"]["evidence"][0]["fix"] is None  # type: ignore[index]


def test_a_fix_outside_the_excerpt_is_dropped_with_why(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    llm = ScriptedLLM(
        {
            SlotName.ENTAIL: lambda _: {"verdict": "supports"},
            SlotName.SUGGEST_FIX: lambda _: {"start": 1, "end": 1, "lines": ["import os"]},
        }
    )
    exhibit = _service(ws, llm).run(_case(), _budget()).as_dict()["code"]["evidence"][0]  # type: ignore[index]
    assert exhibit["fix"] is None
    assert exhibit["fix_note"] == (
        "the suggested fix was dropped: the fix reaches outside the lines it was shown"
    )
