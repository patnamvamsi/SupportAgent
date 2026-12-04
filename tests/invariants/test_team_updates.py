"""ADR-0033 (BL-033): team updates on a cadence go through the grant path.

Each due update is a work note proposed through the real gate: the service's
``work_note`` grant covers it, revocation or a takeover stops it, and an
approval-only connector leaves it to a person. The plan path stays
customer-only: the trigger refuses a work note authorized by a plan.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa

from supportagent.adapters.db.repos.outbox import OutboxRepo
from supportagent.adapters.files.comms_loader import load_comms_catalog
from supportagent.app.gate import GateService
from supportagent.app.outbox import OutboxWriter
from supportagent.app.team_updates import TeamUpdateJob
from supportagent.domain.comms import TeamUpdateSpec, team_update_due
from supportagent.domain.errors import AuthorizationDenied, DomainValidationError
from supportagent.domain.kinds import ActionKind
from supportagent.domain.scopes import service_scope
from tests.invariants.test_inv01_gate import (
    CASE_ID,
    TENANT,
    _catalog,
    _outbox_insert,
    _scalar,
    _seed_approved_plan,
    _seed_base,
    _seed_grant,
)

SCOPE = service_scope("payments", ActionKind.WORK_NOTE)
SPEC = TeamUpdateSpec(
    template_id="team_t",
    cadence_minutes=60,
    fields=frozenset({"service", "status", "rca_outcome", "rca_cause", "next_update_eta"}),
)
TEMPLATE = (
    "Team: {{ service }} {{ status }}; RCA {{ rca_outcome }}{{ rca_cause }}; "
    "next {{ next_update_eta }}"
)


def _case(db: Any, clock: Any, *, opened_min_ago: int, status: str = "triaged") -> None:
    _seed_base(db)
    opened = int(clock.now().timestamp()) - opened_min_ago * 60
    with db.begin() as conn:
        conn.execute(
            sa.text(
                "UPDATE cases SET service = 'payments', external_id = 'INC1', status = :s, "
                "opened_ts = :o, decision_json = :d WHERE id = :c"
            ),
            {"s": status, "o": opened, "d": json.dumps({"route_id": "r-team"}), "c": CASE_ID},
        )


def _job(uow: Any, clock: Any, ids: Any, events: Any, *, approval_only: bool = False) -> Any:
    gate = GateService(
        approval_only=approval_only,
        uow=uow,
        clock=clock,
        ids=ids,
        events=events,
        catalog=_catalog(),
        ttl=timedelta(hours=1),
        outbox=OutboxWriter(uow=uow, repo=OutboxRepo(uow), ids=ids),
    )
    return TeamUpdateJob(
        uow=uow,
        gate=gate,
        clock=clock,
        tenant_id=TENANT,
        routes={"r-team": "hourly"},
        specs={"hourly": SPEC},
        templates={"team_t": TEMPLATE},
    )


def _notes(db: Any) -> list[dict[str, Any]]:
    with db.connect() as conn:
        rows = conn.execute(
            sa.text(
                "SELECT status, scope, payload_json FROM proposals "
                "WHERE action_kind = 'work_note' ORDER BY id"
            )
        ).mappings()
        return [dict(r) for r in rows]


def test_internal_cadence_uses_the_work_note_grant(
    db: Any, uow: Any, clock: Any, ids: Any, events: Any
) -> None:
    _case(db, clock, opened_min_ago=30)
    _seed_grant(db, id="grnt_wn", kind="work_note", scope=SCOPE)
    job = _job(uow, clock, ids, events)
    assert job.run_once() == 0, "nothing is due before the first full cadence"

    clock.advance(31 * 60)
    assert job.run_once() == 1
    assert job.run_once() == 0, "one update per slot, however often the job runs"
    [note] = _notes(db)
    assert note["status"] == "executed" and note["scope"] == SCOPE
    assert _scalar(db, "SELECT policy_grant_id FROM outbox") == "grnt_wn"
    assert _scalar(db, "SELECT COUNT(*) FROM outbox WHERE comms_plan_id IS NOT NULL") == 0
    text = json.loads(note["payload_json"])["text"]
    assert text.startswith("Team: payments triaged; RCA not run; next ")

    artifact = {
        "supported_by": "s2",
        "evidence": [
            {"step": "s1", "hypothesis": "h.disk"},
            {"step": "s2", "hypothesis": "h.pool"},
        ],
    }
    with db.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO rca_artifacts (id, tenant_id, case_id, outcome, artifact_json, "
                "created_ts) VALUES ('rca_1', :t, :c, 'SUPPORTED', :a, 1)"
            ),
            {"t": TENANT, "c": CASE_ID, "a": json.dumps(artifact)},
        )
    clock.advance(60 * 60)
    assert job.run_once() == 1, "the next slot"
    later = _notes(db)
    assert len(later) == 2
    assert "RCA supported, cause h.pool;" in json.loads(later[1]["payload_json"])["text"]


def test_internal_cadence_stops_on_takeover_and_revocation(
    db: Any, uow: Any, clock: Any, ids: Any, events: Any
) -> None:
    _case(db, clock, opened_min_ago=61)
    _seed_grant(db, id="grnt_wn", kind="work_note", scope=SCOPE, status="revoked")
    job = _job(uow, clock, ids, events)
    assert job.run_once() == 1
    [note] = _notes(db)
    assert note["status"] == "pending_approval", "a revoked grant leaves the update to a person"
    assert _scalar(db, "SELECT COUNT(*) FROM outbox") == 0

    with db.begin() as conn:
        conn.execute(sa.text("UPDATE cases SET status = 'human_owned'"))
    clock.advance(60 * 60)
    assert job.run_once() == 0, "a person owns the case: no more updates"
    assert len(_notes(db)) == 1


def test_internal_cadence_waits_for_a_person_on_an_approval_only_connector(
    db: Any, uow: Any, clock: Any, ids: Any, events: Any
) -> None:
    _case(db, clock, opened_min_ago=61)
    _seed_grant(db, id="grnt_wn", kind="work_note", scope=SCOPE)
    assert _job(uow, clock, ids, events, approval_only=True).run_once() == 1
    [note] = _notes(db)
    assert note["status"] == "pending_approval"
    assert _scalar(db, "SELECT COUNT(*) FROM outbox") == 0


def test_resolved_cases_and_unrouted_cases_get_none(
    db: Any, uow: Any, clock: Any, ids: Any, events: Any
) -> None:
    _case(db, clock, opened_min_ago=200, status="resolved")
    _seed_grant(db, id="grnt_wn", kind="work_note", scope=SCOPE)
    job = _job(uow, clock, ids, events)
    assert job.run_once() == 0
    with db.begin() as conn:
        conn.execute(
            sa.text("UPDATE cases SET status = 'open', decision_json = :d"),
            {"d": json.dumps({"route_id": "r-other"})},
        )
    assert job.run_once() == 0, "a route that names no team update"


def test_plan_path_stays_customer_only(db: Any, uow: Any) -> None:
    """INV-01 unchanged: an approved plan never authorizes a work note."""
    _seed_approved_plan(db, audience="internal")
    with uow, pytest.raises(AuthorizationDenied):
        _outbox_insert(
            uow,
            action_kind="work_note",
            payload_json='{"template_id": "tmpl_1"}',
            comms_plan_id="plan_1",
        )


def test_only_the_latest_slot_is_proposed() -> None:
    from datetime import UTC, datetime  # noqa: PLC0415

    opened = datetime(2026, 10, 20, 9, 0, tzinfo=UTC)
    assert team_update_due(opened + timedelta(minutes=59), opened, 60) is None
    assert team_update_due(opened + timedelta(minutes=60), opened, 60) == 1
    assert team_update_due(opened + timedelta(hours=5, minutes=1), opened, 60) == 5


def test_spec_and_template_are_checked_at_load(tmp_path: Path) -> None:
    with pytest.raises(DomainValidationError, match="at least"):
        TeamUpdateSpec(template_id="t", cadence_minutes=5, fields=frozenset({"status"}))
    with pytest.raises(DomainValidationError, match="come from the case"):
        TeamUpdateSpec(template_id="t", cadence_minutes=60, fields=frozenset({"summary"}))
    catalog = load_comms_catalog(Path("templates/comms"))
    assert "team-hourly" in catalog.team_updates
    assert "team_update_v1" in catalog.templates

    from supportagent.domain.errors import ConfigError  # noqa: PLC0415

    (tmp_path / "plans.yaml").write_text(
        "version: 1\nplans: {}\nteam_updates:\n"
        "  t: {template_id: tu, cadence_minutes: 60, fields: [status]}\n"
    )
    (tmp_path / "tu.txt").write_text("{{ status }} {{ summary }}\n")
    with pytest.raises(ConfigError, match="summary"):
        load_comms_catalog(tmp_path)
