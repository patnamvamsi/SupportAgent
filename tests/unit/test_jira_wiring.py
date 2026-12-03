"""WP-307 part 2 (ADR-0032): a ``jira:`` section makes Jira the deployment's connector.

The connector's own behaviour is pinned by the contract suites; this pins the
wiring: the manifest, semantics, source and sink come from Jira, proposals
name ``jira`` in their targets and scopes, doctor checks the site, and a
deployment names one ticket connector.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from supportagent.adapters.fakes.clock import FrozenClock
from supportagent.adapters.fakes.jira import FakeJiraHTTP
from supportagent.adapters.jira import JiraServiceManagement
from supportagent.app.doctor.connectors import connector_doctor
from supportagent.app.propose import build_action_specs
from supportagent.bootstrap import (
    _build_servicenow_source,
    _jira_connector,
    build_ticket_sink,
    connector_manifest,
    outbox_claim_budget_s,
    ticket_connector,
    ticket_semantics,
    ticket_system,
)
from supportagent.config.schema import AppConfig
from supportagent.domain.kinds import ActionKind
from supportagent.domain.model.catalog import Catalog, ServiceEntry
from supportagent.domain.routing import Route
from supportagent.domain.severity import Severity
from tests.unit.test_classify import _case
from tests.unit.test_triage_service import _shadow_config

pytestmark = pytest.mark.unit

CLOCK = FrozenClock(start=datetime(2026, 12, 3, tzinfo=UTC))
JIRA: dict[str, Any] = {
    "base_url": "https://acme.atlassian.net",
    "auth": {"kind": "basic", "user": "bot@acme.test", "token": "t-fake"},
    "integration_account_id": "acct-bot",
    "projects": ["SUP"],
    "service_field": "customfield_service",
    "severities": {"Blocker": "P1"},
}


def _raw(**jira: Any) -> dict[str, Any]:
    raw: dict[str, Any] = _shadow_config().model_dump(mode="python")
    for key in ("client_id", "client_secret", "session_secret"):
        raw["identity"][key] = raw["identity"][key].get_secret_value()
    raw["database"]["url"] = raw["database"]["url"].get_secret_value()
    raw["jira"] = JIRA | jira
    return raw


def _jira_config(**jira: Any) -> AppConfig:
    raw = _raw(**jira)
    raw.pop("servicenow")
    return AppConfig.model_validate(raw)


def test_a_jira_section_makes_jira_the_connector() -> None:
    config = _jira_config()
    assert connector_manifest(config).name == "jira" and ticket_system(config) == "jira"
    assert ticket_connector(config).integration_user == "acct-bot"
    semantics = ticket_semantics(config)
    assert semantics.state_field == "status"
    assert semantics.severity_for("Blocker") is Severity.P1, "the configured mapping"
    fake = FakeJiraHTTP()
    source = _build_servicenow_source(config, clock=CLOCK, transport=fake.transport())
    assert isinstance(source, JiraServiceManagement)
    assert build_ticket_sink(config, clock=CLOCK, transport=fake.transport()) is not None
    assert outbox_claim_budget_s(config, clock=CLOCK) > 0


def test_one_ticket_connector_per_instance() -> None:
    both = _raw()
    both["servicenow"]["auth"] = {"kind": "basic", "user": "u", "password": "p"}
    with pytest.raises(ValidationError, match="servicenow or jira, not both"):
        AppConfig.model_validate(both)
    with pytest.raises(ValidationError, match="basic needs user_env"):
        _jira_config(auth={"kind": "basic", "token": "t"})
    assert _jira_config(auth={"kind": "bearer", "token": "t"}).jira is not None


def test_proposals_name_jira_in_their_targets_and_scopes() -> None:
    case = _case().model_copy(update={"external_id": "10042", "external_table": "incident"})
    catalog = Catalog(version="1", services=[ServiceEntry(name=str(case.service))])
    route = Route(id="r", actions=[ActionKind.WORK_NOTE, ActionKind.TICKET_UPDATE])
    specs = build_action_specs(route, case, catalog, system="jira")
    update = next(s for s in specs if s.kind is ActionKind.TICKET_UPDATE)
    assert update.target.system == "jira"
    assert update.scope == "jira:incident:10042:ticket_update"


def test_doctor_checks_the_jira_site() -> None:
    from tests.unit.test_doctor import _ctx  # noqa: PLC0415

    fake = FakeJiraHTTP(project="SUP")
    reachable, field = connector_doctor("jira").checks
    config = _jira_config()
    ctx = replace(
        _ctx(clock=CLOCK, config=config),
        ticket_ping=_jira_connector(config, transport=fake.transport()).ping,
    )
    assert reachable.run(ctx).status == "pass", reachable.run(ctx).detail
    assert field.run(ctx).status == "pass"
    wider = _jira_config(projects=["SUP", "OPS"])
    ctx = replace(
        _ctx(clock=CLOCK, config=wider),
        ticket_ping=_jira_connector(wider, transport=fake.transport()).ping,
    )
    failed = reachable.run(ctx)
    assert failed.status == "fail" and "OPS" in failed.detail


def test_the_installer_probe_reads_the_account_and_projects() -> None:
    from supportagent.bootstrap import probe_jira  # noqa: PLC0415
    from supportagent.domain.errors import ConfigError  # noqa: PLC0415

    fake = FakeJiraHTTP(project="SUP")
    account = probe_jira(
        "https://acme.atlassian.net",
        user="bot@acme.test",
        token="t",  # noqa: S106 — a fake
        projects=["SUP"],
        transport=fake.transport(),
    )
    assert account == "sa-bot"
    with pytest.raises(ConfigError, match="project OPS isn't readable"):
        probe_jira(
            "https://acme.atlassian.net",
            user="bot@acme.test",
            token="t",  # noqa: S106 — a fake
            projects=["OPS"],
            transport=fake.transport(),
        )


def _history_site() -> FakeJiraHTTP:
    """Three incidents: two inside the window, one resolved with a comment, one too old."""
    from supportagent.ports.tickets import RecordType  # noqa: PLC0415

    fake = FakeJiraHTTP(project="SUP")
    now = datetime(2026, 12, 3, tzinfo=UTC)
    for issue_id, days_ago, priority in (("1", 400, "High"), ("2", 30, "Highest"), ("3", 5, "Low")):
        fake.seed_record(
            RecordType.INCIDENT,
            issue_id,
            number=f"SUP-{issue_id}",
            short_description=f"incident {issue_id} reach ada@acme.test",
            description="the writer stopped",
            priority=priority,
            cmdb_ci="svc-7",
            cmdb_ci_name="payments-api",
            updated_at=now - timedelta(days=days_ago),
        )
    fields = fake.issues["2"]["fields"]
    fields["resolutiondate"] = "2026-11-03T10:00:00.000+0000"
    fields["resolution"] = {"name": "Done"}
    fields["comment"] = {"comments": [{"body": "Restarted the writer."}]}
    return fake


def test_jira_history_is_exported_as_onboarding_stores_any_ticket_history() -> None:
    fake = _history_site()
    connector = _jira_connector(_jira_config(), transport=fake.transport())
    now = datetime(2026, 12, 3, tzinfo=UTC)
    history = connector.export_history(history_months=12, max_incidents=10, now=now)
    assert [r["number"] for r in history.incidents] == ["SUP-2", "SUP-3"], "the window"
    resolved = history.incidents[0]
    assert resolved["priority"] == "1" and resolved["cmdb_ci"] == "payments-api"
    assert resolved["resolved_at"] == "2026-11-03 10:00:00"
    assert resolved["close_notes"] == "Resolution: Done. Restarted the writer."
    assert not history.truncated
    capped = connector.export_history(history_months=12, max_incidents=1, now=now)
    assert len(capped.incidents) == 1 and capped.truncated


def test_onboarding_ingests_the_jira_history(tmp_path: Path) -> None:
    import yaml  # noqa: PLC0415

    from supportagent.bootstrap import IngestTransports, _past_incidents, ingest_system  # noqa: PLC0415

    manifest = tmp_path / "system.yaml"
    manifest.write_text(
        "system: {id: pay, name: Payments}\nsources:\n  jira: {projects: [SUP], history: 99mo}\n"
    )
    out = tmp_path / "workspace"
    reports = ingest_system(
        _jira_config(),
        manifest,
        out,
        transports=IngestTransports(jira=_history_site().transport()),
        env={},
    )
    assert [(r.source, r.status) for r in reports] == [("jira", "read")]
    stored = (out / "sources/servicenow/incidents.yaml").read_text()
    assert "ada@acme.test" not in stored, "redacted like any ticket text"
    assert [i["number"] for i in yaml.safe_load(stored)] == ["SUP-1", "SUP-2", "SUP-3"]
    past = {p.number: p for p in _past_incidents(out)}
    assert past["SUP-2"].severity == "P1" and past["SUP-2"].ci == "payments-api"
    assert past["SUP-2"].resolution.startswith("Resolution: Done.")
