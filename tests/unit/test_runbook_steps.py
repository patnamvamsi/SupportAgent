"""WP-217 (ADR-0027 §3): a recovery runbook proposes one step at a time, each verified.

Canonical test IDs from 12-wp §WP-217 that live here:
``test_runbook_step_dry_run_before_approval``,
``test_runbook_verification_runs_after_each_step``.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest
import sqlalchemy as sa

from supportagent.adapters.db.repos.outbox import OutboxRepo
from supportagent.adapters.fakes.control import FakeContainerControl
from supportagent.adapters.fakes.servicenow import FakeServiceNow
from supportagent.app.approvals import ApprovalService
from supportagent.app.gate import GateService
from supportagent.app.handlers import HANDLERS, build_system_handlers
from supportagent.app.outbox import OutboxExecutor, OutboxWriter
from supportagent.app.runbook_run import RunbookSteps
from supportagent.domain.kinds import ActionKind
from supportagent.domain.knowledge import DocMeta
from supportagent.domain.model.catalog import Catalog, ServiceEntry
from supportagent.domain.model.knowledge import SopMatter
from supportagent.domain.rbac import RoleGrant
from supportagent.domain.roles import Role
from supportagent.domain.runbook_run import ContainerState, done, precondition
from supportagent.domain.sop import Sop, SopMatch

pytestmark = pytest.mark.unit

TENANT = "acme"
CASE = "case_feed"
TRACE = "trace_feed"
ADMIN = [RoleGrant(Role.ADMIN)]
CATALOG = Catalog(
    version="1",
    services=[
        ServiceEntry(name="feed", container="proj-feed-1"),
        ServiceEntry(name="consumer", container="proj-consumer-1", depends_on=["feed"]),
        ServiceEntry(name="ledger"),
    ],
)


def _sop(*steps: dict[str, Any]) -> Sop:
    return SopMatter.model_validate({"when": ["compose_stalled"], "steps": list(steps)}).sop(str)


RESTART_THEN_RESTART = _sop(
    {"id": "consumer", "kind": "service_restart", "note": "Restart the consumer.",
     "target": "consumer"},
    {"id": "feed", "kind": "service_restart", "note": "Restart the feed.", "target": "feed",
     "verify": "alert_resolved"},
)  # fmt: skip
META = DocMeta(doc_id="sop-feed", space="ops", title="Feed recovery")


def _matches(sop: Sop) -> list[SopMatch]:
    return [
        SopMatch(META.doc_id, META.title, None, None, sop.digest, "compose_stalled", step)
        for step in sop.steps
    ]


def _seed(db: Any) -> None:
    with db.begin() as conn:
        for uid in ("user_ada", "user_bob"):
            conn.execute(
                sa.text(
                    "INSERT INTO users (id, tenant_id, email, name, created_ts) "
                    "VALUES (:id, :t, :e, :id, 1)"
                ),
                {"id": uid, "t": TENANT, "e": f"{uid}@acme.test"},
            )
        conn.execute(
            sa.text(
                "INSERT INTO cases (id, tenant_id, fingerprint, origin, status, opened_ts, "
                "last_alert_ts, trace_id, service) VALUES (:id, :t, 'fp', 'alert', 'triaged', "
                "1, 1, :tr, 'feed')"
            ),
            {"id": CASE, "t": TENANT, "tr": TRACE},
        )


class World:
    def __init__(self, db: Any, uow: Any, clock: Any, ids: Any, events: Any) -> None:
        _seed(db)
        self.db, self.clock = db, clock
        self.control = FakeContainerControl(
            containers={
                "proj-feed-1": ContainerState(True, 100),
                "proj-consumer-1": ContainerState(True, 100),
            }
        )
        writer = OutboxWriter(uow=uow, repo=OutboxRepo(uow), ids=ids)
        self.gate = GateService(uow=uow, clock=clock, ids=ids, events=events, catalog=CATALOG,
                                ttl=timedelta(hours=24), outbox=writer)  # fmt: skip
        self.approvals = ApprovalService(uow=uow, gate=self.gate, outbox=writer, tenant_id=TENANT)
        self.executor = OutboxExecutor(
            uow=uow, repo=OutboxRepo(uow), clock=clock, ids=ids, events=events,
            sink=FakeServiceNow(), handlers=HANDLERS,
            system_handlers=build_system_handlers(self.control),
        )  # fmt: skip
        self.sop = RESTART_THEN_RESTART
        self.runbooks = RunbookSteps(
            uow=uow, gate=self.gate, control=self.control, catalog=CATALOG,
            sops=lambda: [(META, self.sop, False)], clock=clock, ids=ids, events=events,
            tenant_id=TENANT,
        )  # fmt: skip

    def pending(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                sa.text(
                    "SELECT id, action_kind, payload_json, payload_hash FROM proposals "
                    "WHERE status = 'pending_approval' ORDER BY created_at_ts, id"
                )
            ).mappings()
            return [dict(r) | {"payload": json.loads(r["payload_json"])} for r in rows]

    def approve_and_run(self) -> Any:
        (proposal,) = self.pending()
        self.approvals.approve(
            proposal["id"], "user_ada", seen_hash=proposal["payload_hash"], grants=ADMIN
        )
        return self.executor.run_once(self.clock.now())

    def steps(self) -> list[tuple[str, str]]:
        with self.db.connect() as conn:
            return [
                (str(r[0]), str(r[1]))
                for r in conn.execute(
                    sa.text("SELECT step_id, status FROM runbook_steps ORDER BY created_ts, id")
                )
            ]

    def resolve_alert(self) -> None:
        with self.db.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO events (id, tenant_id, trace_id, span_id, kind, actor, status, "
                    "payload_enc, ts_ms) VALUES ('evt_res', :t, :tr, 'alert_resolved_1', 'ingest', "
                    "'webhook', 'ok', :p, :ts)"
                ),
                {
                    "t": TENANT,
                    "tr": TRACE,
                    "p": b"x",
                    "ts": int(self.clock.now().timestamp()) * 1000,
                },
            )


@pytest.fixture
def world(db: Any, uow: Any, clock: Any, ids: Any, events: Any) -> World:
    return World(db, uow, clock, ids, events)


def test_runbook_step_dry_run_before_approval(world: World) -> None:
    assert world.runbooks.start(CASE, TRACE, _matches(world.sop), "rca_1") == 1
    (first,) = world.pending()
    assert first["action_kind"] == "service_restart"
    assert first["payload"]["dry_run"] == {
        "operation": "restart",
        "container": "proj-consumer-1",
        "before": {"running": True, "started_at": 100},
    }, "the approver sees the state now and the exact operation"
    assert first["payload"]["revert"] is None, "a restart has no revert"
    assert world.control.log == [], "nothing runs before a person approves"
    assert world.runbooks.advance() == 0
    assert world.steps() == [("consumer", "proposed")], "the second step waits for the first"


def test_runbook_verification_runs_after_each_step(world: World) -> None:
    world.runbooks.start(CASE, TRACE, _matches(world.sop), "rca_1")
    assert world.approve_and_run().status == "sent"
    assert world.control.log == [("proj-consumer-1", "restart")]

    assert world.runbooks.advance() == 1
    assert world.steps() == [("consumer", "verified"), ("feed", "proposed")]
    (second,) = world.pending()
    assert second["payload"]["dry_run"]["container"] == "proj-feed-1"
    assert second["payload"]["verify"] == "alert_resolved"

    assert world.approve_and_run().status == "sent"
    assert world.runbooks.advance() == 0, "restarted, but the alert hasn't resolved yet"
    world.resolve_alert()
    assert world.runbooks.advance() == 1
    assert world.steps() == [("consumer", "verified"), ("feed", "verified")]
    assert world.pending() == [], "every step verified: nothing more to propose"


def test_a_step_that_doesnt_verify_hands_the_case_to_a_person(world: World) -> None:
    world.control.crashes.add("proj-consumer-1")
    world.runbooks.start(CASE, TRACE, _matches(world.sop), "rca_1")
    world.approve_and_run()
    assert world.runbooks.advance() == 0, "within the window: it may still come up"
    world.clock.advance(301)
    assert world.runbooks.advance() == 1
    ((step, status),) = world.steps()
    assert (step, status) == ("consumer", "failed")
    with world.db.connect() as conn:
        status = conn.execute(sa.text("SELECT status FROM cases WHERE id = :c"), {"c": CASE})
        assert status.scalar_one() == "human_owned"
    assert world.pending() == [], "the runbook never carries on past an unverified step"


def test_a_precondition_that_no_longer_holds_fails_the_step(world: World) -> None:
    world.runbooks.start(CASE, TRACE, _matches(world.sop), "rca_1")
    world.control.containers["proj-consumer-1"] = ContainerState(True, 150)  # it restarted
    result = world.approve_and_run()
    assert result.status == "failed"
    assert result.error == "precondition failed: the container restarted since the dry run"
    assert world.control.log == []
    world.runbooks.advance()
    assert world.steps() == [("consumer", "failed")]


def test_an_edited_sop_stops_the_runbook(world: World) -> None:
    world.runbooks.start(CASE, TRACE, _matches(world.sop), "rca_1")
    world.approve_and_run()
    world.sop = _sop({"id": "consumer", "kind": "service_restart", "note": "Edited.",
                      "target": "consumer"})  # fmt: skip
    world.runbooks.advance()
    assert world.steps() == [("consumer", "verified")]
    assert world.pending() == [], "a person approved the old text, not the new one"


def test_a_step_with_no_container_is_not_proposed(world: World) -> None:
    unmapped = _sop({"id": "ledger", "kind": "service_restart", "note": "x", "target": "ledger"})
    assert world.runbooks.start(CASE, TRACE, _matches(unmapped), "rca_1") == 0
    assert world.pending() == []
    stop = _sop({"id": "stop", "kind": "service_stop", "note": "x", "target": "consumer"})
    assert world.runbooks.start(CASE, TRACE, _matches(stop), "rca_1") == 1, "two people decide it"


def test_system_kinds_are_never_grant_approved() -> None:
    from supportagent.domain.kinds import KIND_META, SYSTEM_KINDS  # noqa: PLC0415

    assert all(KIND_META[k].paths.startswith("approval only") for k in SYSTEM_KINDS)


@pytest.mark.parametrize(
    ("kind", "before", "now", "why", "is_done"),
    [
        (ActionKind.SERVICE_RESTART, (True, 100), (True, 100), None, False),
        (ActionKind.SERVICE_RESTART, (True, 100), (True, 130), "restarted since", True),
        (ActionKind.SERVICE_RESTART, (True, 100), (False, 100), "isn't running", False),
        (ActionKind.SERVICE_STOP, (True, 100), (False, 100), "isn't running", True),
        (ActionKind.SERVICE_START, (False, 100), (False, 100), None, False),
        (ActionKind.SERVICE_START, (False, 100), (True, 140), "already running", True),
    ],
)
def test_preconditions_and_effects(
    kind: ActionKind,
    before: tuple[bool, int],
    now: tuple[bool, int],
    why: str | None,
    is_done: bool,
) -> None:
    dry = {"before": ContainerState(*before).as_dict()}
    found = precondition(kind, dry, ContainerState(*now))
    assert (found is None) if why is None else (found is not None and why in found)
    assert done(kind, dry, ContainerState(*now)) is is_done


def test_the_approver_sees_the_dry_run_and_the_case_its_runbook(
    world: World, db: Any, clock: Any, ids: Any, master_key: bytes
) -> None:
    from supportagent.adapters.fakes.oidc import FakeOIDC  # noqa: PLC0415
    from tests.unit.api_support import ADA, login, make_client  # noqa: PLC0415

    world.runbooks.start(CASE, TRACE, _matches(world.sop), "rca_1")
    (first,) = world.pending()
    oidc = FakeOIDC()
    http = make_client(db, clock, ids, master_key, oidc, cat=CATALOG)
    login(http, oidc, ADA)
    page = http.get(f"/ui/proposals/{first['id']}").text
    assert "Dry run" in page and "<strong>restart</strong> <code>proj-consumer-1</code>" in page
    assert "none: a restart can&#39;t be undone" in page
    case = http.get(f"/ui/cases/{CASE}").text
    assert "Recovery runbook" in case and "sop-feed/consumer" in case


def test_a_recovery_step_names_its_target_and_a_known_verification() -> None:
    from pydantic import ValidationError  # noqa: PLC0415

    def parse(**step: str) -> Any:
        return SopMatter.model_validate({"when": ["compose_stalled"], "steps": [step]})

    with pytest.raises(ValidationError, match="names its target"):
        parse(id="a", kind="service_restart", note="x")
    with pytest.raises(ValidationError, match="verify is"):
        parse(id="a", kind="service_restart", note="x", target="feed", verify="rm -rf /")
    with pytest.raises(ValidationError, match="no target or verify"):
        parse(id="a", kind="work_note", note="x", target="feed")
    with pytest.raises(ValidationError, match="may propose only"):
        parse(id="a", kind="ticket_update", note="x")
    checked = parse(id="a", kind="service_start", note="x", target="feed",
                    verify="check:compose_stalled")  # fmt: skip
    assert checked.steps[0].verify == "check:compose_stalled"


class FakeRecords:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], str] = {("wp_watermarks.last_ts", "feed"): "100"}

    def read(self, change: Any) -> str | None:
        return self.rows.get((f"{change.table}.{change.column}", change.row_id))

    def update(self, change: Any, before: str) -> int:
        key = (f"{change.table}.{change.column}", change.row_id)
        if self.rows.get(key) != before:
            return 0
        self.rows[key] = change.value
        return 1


def test_a_record_update_is_proposed_with_its_dry_run_and_verified(world: World) -> None:
    records = FakeRecords()
    world.runbooks._records = records
    world.executor._system_handlers = build_system_handlers(world.control, records)
    sop = _sop({"id": "advance", "kind": "record_update", "note": "Advance the watermark.",
                "target": "feed", "record": {"database": "app", "table": "wp_watermarks",
                "key": "id", "id": "feed", "column": "last_ts", "value": "200"}})  # fmt: skip
    assert world.runbooks.start(CASE, TRACE, _matches(sop), "rca_1") == 0, (
        "the feed service doesn't list database app"
    )
    feed = CATALOG.services[0].model_copy(update={"databases": ["app"]})
    world.runbooks._catalog = Catalog(version="1", services=[feed, *CATALOG.services[1:]])
    assert world.runbooks.start(CASE, TRACE, _matches(sop), "rca_1") == 1
    (proposal,) = world.pending()
    assert proposal["payload"]["dry_run"]["before"] == "100"
    assert proposal["payload"]["dry_run"]["change"]["value"] == "200"
    for who in ("user_ada", "user_bob"):  # two people
        world.approvals.approve(
            proposal["id"], who, seen_hash=proposal["payload_hash"], grants=ADMIN
        )
    assert world.executor.run_once(world.clock.now()).status == "sent"
    assert records.rows[("wp_watermarks.last_ts", "feed")] == "200"
    assert world.runbooks.advance() == 1
    assert world.steps() == [("advance", "verified")]
