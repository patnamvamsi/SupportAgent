"""WP-302 (ADR-0029): a bound tool runs only once it is evaluated, reviewed and approved.

Canonical test IDs from 13-wp §WP-302: ``test_tool_enable_requires_eval_cases``,
``test_tool_enable_requires_admin_approval``.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml

from supportagent.adapters.fakes.events import RecordingEventSink
from supportagent.adapters.fakes.ids import SequentialIdGenerator
from supportagent.adapters.fakes.oidc import FakeOIDC
from supportagent.adapters.tools.mcp import McpBoundTool
from supportagent.app.onboarding_audit import OnboardingAudit
from supportagent.app.tool_review import ToolReviews, run_evals
from supportagent.bootstrap import binding_identities, build_tool_registry, load_tool_evals
from supportagent.domain.errors import DomainValidationError
from supportagent.domain.model.tool_eval import ToolEvalCase
from supportagent.domain.tool_review import binding_hash
from supportagent.domain.trace import TraceContext
from tests.unit.api_support import ADA, BOB, TENANT, login, logout, make_client
from tests.unit.test_mcp_binding import (
    _BOUND_CONFIG,
    _VECTOR,
    FakeMcpServer,
    _Clock,
    _config,
    _text,
)

pytestmark = pytest.mark.unit

_TRACE = TraceContext.new(TENANT, "tr_eval", "tool_eval")
_WORKS = {
    "service": {"name": "orders-api"},
    "args": {"query": 'up{service="{{service}}"}', "service": "$service.name"},
}


def _grafana(args: Mapping[str, Any]) -> dict[str, Any]:
    if "nonexistent" in str(args.get("expr", "")) + str(args.get("query", "")):
        return {"isError": True, "content": [{"type": "text", "text": "no such datasource"}]}
    return _text({"data": _VECTOR})


def _cases(*kinds: str) -> list[ToolEvalCase]:
    out = []
    for n, kind in enumerate(kinds):
        if kind == "works":
            out.append(
                ToolEvalCase.model_validate(
                    {"id": f"c{n}", "kind": "works", **_WORKS, "has": ["count"]}
                )
            )
        else:
            out.append(
                ToolEvalCase.model_validate(
                    {
                        "id": f"c{n}",
                        "kind": "fails",
                        "service": {"name": "orders-api"},
                        "args": {"query": "nonexistent_metric", "service": "$service.name"},
                    }
                )
            )
    return out


def _registry(config: Any, server: FakeMcpServer, enabled: Any = None) -> Any:
    return build_tool_registry(
        config,
        events=RecordingEventSink(),
        ids=SequentialIdGenerator(),
        clock=_Clock(),
        transport=server.transport(),
        enabled=enabled,
    )


def _reviews(db: Any, uow: Any, clock: Any, ids: Any, config: Any) -> ToolReviews:
    return ToolReviews(
        uow=uow,
        clock=clock,
        ids=ids,
        tenant_id=TENANT,
        bindings=binding_identities(config),
        audit=OnboardingAudit(events=RecordingEventSink(), ids=ids, clock=clock, tenant_id=TENANT),
    )


def test_tool_enable_requires_eval_cases(
    db: Any, uow: Any, clock: Any, ids: Any, tmp_path: Path
) -> None:
    config = _config(_BOUND_CONFIG)
    call = _registry(config, FakeMcpServer({"query_prometheus": _grafana})).call
    too_few = run_evals("metrics.query", _cases("works", "fails"), call, _TRACE)
    assert too_few[:2] == (False, "2 eval case(s): at least 3 are needed")
    no_failure = run_evals("metrics.query", _cases("works", "works", "works"), call, _TRACE)
    assert no_failure[:2] == (
        False,
        "no failure-mode case: at least one must expect the tool to fail",
    )
    passed, why, results = run_evals(
        "metrics.query", _cases("works", "works", "fails"), call, _TRACE
    )
    assert passed, why
    assert [r.detail for r in results][:2] == ["answered on schema", "answered on schema"]
    wrong = _cases("works", "fails", "fails")
    wrong[2] = ToolEvalCase.model_validate({"id": "c2", "kind": "fails", **_WORKS})
    assert run_evals("metrics.query", wrong, call, _TRACE)[:2] == (False, "failed: c2")

    reviews = _reviews(db, uow, clock, ids, config)
    reviews.review("metrics.query", note="Reads Prometheus through Grafana; no writes.", by="ada")
    with pytest.raises(DomainValidationError, match="passing eval cases"):
        reviews.approve("metrics.query", by="ada")

    evals = tmp_path / "evals"
    evals.mkdir()
    for case in _cases("works", "works"):
        (evals / f"{case.id}.yaml").write_text(yaml.safe_dump(case.model_dump()))
    bound = dict(_BOUND_CONFIG["bindings"]["metrics.query"]) | {"evals": str(evals)}
    with_dir = _config({**_BOUND_CONFIG, "bindings": {"metrics.query": bound}})
    assert [c.id for c in load_tool_evals(with_dir, "metrics.query")] == ["c0", "c1"]


def test_tool_enable_requires_admin_approval(db: Any, uow: Any, clock: Any, ids: Any) -> None:
    config = _config(_BOUND_CONFIG)
    server = FakeMcpServer({"query_prometheus": _grafana})
    reviews = _reviews(db, uow, clock, ids, config)
    assert reviews.enabled_hashes() == frozenset()
    assert not isinstance(_registry(config, server, frozenset()).get("metrics.query"), McpBoundTool)

    passed, why, results = run_evals(
        "metrics.query", _cases("works", "works", "fails"), _registry(config, server).call, _TRACE
    )
    reviews.record_eval("metrics.query", passed=passed, why=why, results=results, by="ada")
    assert reviews.view("metrics.query").waiting_for == "a trust review on /ui/tools"
    reviews.review("metrics.query", note="Reads Prometheus through Grafana; no writes.", by="ada")
    assert reviews.view("metrics.query").waiting_for == "an admin's approval on /ui/tools"
    assert reviews.enabled_hashes() == frozenset(), "reviewed and evaluated isn't approved"

    reviews.approve("metrics.query", by="bob")
    enabled = reviews.enabled_hashes()
    assert enabled == {binding_hash(binding_identities(config)["metrics.query"])}
    assert isinstance(_registry(config, server, enabled).get("metrics.query"), McpBoundTool)

    reviews.revoke("metrics.query", by="bob")
    assert reviews.enabled_hashes() == frozenset()
    assert reviews.view("metrics.query").waiting_for == (
        "an admin's approval on /ui/tools again (it was revoked)"
    )
    failing = run_evals(
        "metrics.query", _cases("works", "fails"), _registry(config, server).call, _TRACE
    )
    reviews.approve("metrics.query", by="bob")
    reviews.record_eval("metrics.query", passed=False, why=failing[1], results=failing[2], by="ada")
    assert reviews.enabled_hashes() == frozenset(), "a failing run withdraws the approval"


def test_a_changed_binding_needs_review_again(db: Any, uow: Any, clock: Any, ids: Any) -> None:
    config = _config(_BOUND_CONFIG)
    server = FakeMcpServer({"query_prometheus": _grafana})
    reviews = _reviews(db, uow, clock, ids, config)
    run = run_evals(
        "metrics.query", _cases("works", "works", "fails"), _registry(config, server).call, _TRACE
    )
    reviews.record_eval("metrics.query", passed=run[0], why=run[1], results=run[2], by="ada")
    reviews.review("metrics.query", note="Reads Prometheus through Grafana; no writes.", by="ada")
    reviews.approve("metrics.query", by="ada")
    assert reviews.enabled_hashes()

    bound = dict(_BOUND_CONFIG["bindings"]["metrics.query"])
    bound["args"] = {"datasourceUid": "another"}
    changed = _config({**_BOUND_CONFIG, "bindings": {"metrics.query": bound}})
    again = _reviews(db, uow, clock, ids, changed)
    assert again.enabled_hashes() == frozenset(), "another datasource is another tool"
    assert again.view("metrics.query").waiting_for == "passing eval cases (supportagent tool eval)"


def test_an_unapproved_binding_falls_back_to_first_party() -> None:
    config = _config(_BOUND_CONFIG)  # Prometheus is configured first-party too
    registry = _registry(config, FakeMcpServer({"query_prometheus": _grafana}), frozenset())
    tool = registry.get("metrics.query")
    assert tool is not None and not isinstance(tool, McpBoundTool), "the first-party adapter"


def test_an_admin_reviews_and_approves_on_the_tools_page(
    db: Any, uow: Any, clock: Any, ids: Any, master_key: bytes
) -> None:
    config = _config(_BOUND_CONFIG)
    server = FakeMcpServer({"query_prometheus": _grafana})
    run = run_evals(
        "metrics.query", _cases("works", "works", "fails"), _registry(config, server).call, _TRACE
    )
    _reviews(db, uow, clock, ids, config).record_eval(
        "metrics.query", passed=run[0], why=run[1], results=run[2], by="ada"
    )
    oidc = FakeOIDC()
    http = make_client(
        db, clock, ids, master_key, oidc, tool_reviews=lambda: _reviews(db, uow, clock, ids, config)
    )
    login(http, oidc, ADA)
    page = http.get("/ui/tools").text
    assert "metrics.query" in page and "Waiting for a trust review" in page
    token = http.cookies["sa_csrf"]
    note = {"csrf_token": token, "note": "Reads Prometheus through Grafana; no writes."}
    assert (
        http.post("/ui/tools/metrics.query/review", data=note, follow_redirects=False).status_code
        == 303
    )
    assert (
        http.post(
            "/ui/tools/metrics.query/approve", data={"csrf_token": token}, follow_redirects=False
        ).status_code
        == 303
    )
    assert "enabled" in http.get("/ui/tools").text
    logout(http)
    login(http, oidc, BOB)
    assert http.get("/ui/tools").status_code == 403, "admins only"
