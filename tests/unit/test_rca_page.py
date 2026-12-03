"""BL-040: the RCA page note is built from allowlisted fields and never overclaims."""

from __future__ import annotations

from typing import Any

from supportagent.app.propose import rca_page_spec
from supportagent.domain.kinds import ActionKind


def _spec(**overrides: object) -> str:
    values: dict[str, object] = {
        "case_id": "case_1",
        "service": "payroll-api",
        "external_id": "sys-1",
        "integration": "pagerduty:payroll",
        "outcome": "SUPPORTED",
        "supported": "pg_lock_contention",
        "confirmed_by": ["postgres.locks"],
        "tested": ["pg_slow_query_regression", "pg_lock_contention"],
        "sop_pending": 0,
    }
    values.update(overrides)
    spec = rca_page_spec(**values)  # type: ignore[arg-type]
    assert spec.kind is ActionKind.ENRICH_PAGE
    assert spec.scope == "service:payroll-api:enrich_page"
    return str(spec.payload["text"])


def test_confirmed_cause_names_the_tools() -> None:
    assert _spec() == (
        "SupportAgent RCA for case case_1: SUPPORTED. Cause pg_lock_contention, confirmed by "
        "postgres.locks. Also checked: pg_slow_query_regression."
    )


def test_unentailed_cause_is_never_called_confirmed() -> None:
    text = _spec(confirmed_by=[])
    assert "confirmed by" not in text and "did not confirm it" in text


def test_no_cause_reports_what_was_checked() -> None:
    text = _spec(outcome="INCONCLUSIVE", supported=None, confirmed_by=[], sop_pending=0)
    assert text == (
        "SupportAgent RCA for case case_1: INCONCLUSIVE. Also checked: "
        "pg_slow_query_regression, pg_lock_contention."
    )


def test_the_note_says_who_is_on_call() -> None:
    text = _spec(oncall=["Ada Lovelace", "Bob"])
    assert text.endswith("On call: Ada Lovelace, Bob.")
    assert "On call" not in _spec(), "nothing said when nobody was read"


class _OnCallTools:
    """``oncall.who`` as the registry returns it, or failing like a provider outage."""

    def __init__(self, people: list[dict[str, object]] | None) -> None:
        self.people = people
        self.calls: list[dict[str, object]] = []

    @property
    def names(self) -> frozenset[str]:
        return frozenset({"oncall.who"})

    def call(self, name: str, template: Any, service: Any, trace: Any) -> Any:
        from supportagent.domain.errors import ToolError  # noqa: PLC0415
        from supportagent.ports.tools import ToolResult  # noqa: PLC0415

        self.calls.append(dict(template))
        if self.people is None:
            raise ToolError("pagerduty down")  # noqa: TRY003
        return ToolResult(
            {"schedule": "pagerduty:P1", "provider": "pagerduty", "oncall": self.people}
        )


def _job_oncall(people: list[dict[str, object]] | None, schedule: str | None) -> list[str]:
    from types import SimpleNamespace  # noqa: PLC0415

    from supportagent.app.rca import RcaCase, RcaJob  # noqa: PLC0415
    from supportagent.domain.model.catalog import ServiceEntry  # noqa: PLC0415

    job = RcaJob.__new__(RcaJob)
    tools = _OnCallTools(people)
    job._service = SimpleNamespace(tools=tools)  # type: ignore[assignment]
    service = ServiceEntry(name="payroll-api", oncall_schedule=schedule)
    case = RcaCase(
        id="case_1",
        tenant_id="acme",
        trace_id="tr",
        service=service,
        classification="x/y",
        severity="P2",
        origin="alert",
        opened_ts=1,
    )
    names = job._oncall(case, service)
    if schedule:
        assert tools.calls == [{"schedule": "$service.oncall_schedule"}], "bound from the catalog"
    return names


def test_the_job_reads_who_is_on_call_by_level() -> None:
    people: list[dict[str, object]] = [
        {"name": "Bob   Second", "level": 2},
        {"name": "Ada Lovelace", "level": 1},
        {"name": "Ada Lovelace", "level": 1},
        {"name": "Cy " + "x" * 200, "level": 3},
    ]
    assert _job_oncall(people, "pagerduty:P1") == ["Ada Lovelace", "Bob Second"]
    assert _job_oncall(None, "pagerduty:P1") == [], "a failed lookup leaves it out"
    assert _job_oncall(people, None) == [], "no schedule, no lookup"
