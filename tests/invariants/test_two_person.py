"""WP-218 (ADR-0027; was WP-206): two people for high-risk kinds, and no grant for system kinds.

Enforced at the database edge (migration 0029), on both engines, as INV-01 is.

Canonical test IDs from 12-wp §WP-218 that live here:
``test_action_refused_without_approval_or_grant``, ``test_two_person_required_for_high_risk``,
``test_same_approver_twice_rejected``, ``test_two_person_both_engines``.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
import sqlalchemy as sa

from supportagent.adapters.db.repos.outbox import OutboxRepo
from supportagent.app.approvals import ApprovalService
from supportagent.app.gate import GateService
from supportagent.app.outbox import OutboxWriter
from supportagent.domain.errors import AuthorizationDenied, DomainValidationError
from supportagent.domain.kinds import SYSTEM_KINDS, TWO_PERSON_KINDS, ActionKind
from supportagent.domain.model.action import ActionSpec, TargetRef
from supportagent.domain.model.catalog import Catalog, ServiceEntry
from supportagent.domain.model.proposal import Proposal
from supportagent.domain.rbac import RoleGrant
from supportagent.domain.roles import Role
from supportagent.domain.trace import TraceContext
from tests.invariants.test_inv01_gate import (
    APPROVER,
    CASE_ID,
    CREATOR,
    PAYLOAD_HASH,
    TENANT,
    _outbox_insert,
    _seed_approval,
    _seed_base,
    _seed_grant,
    _seed_proposal,
)

ADMIN = [RoleGrant(Role.ADMIN)]
CATALOG = Catalog(version="1", services=[ServiceEntry(name="feed", container="proj-feed-1")])
STOP = {
    "template_id": "recovery_step_v1",
    "target_service": "feed",
    "dry_run": {"operation": "stop", "container": "proj-feed-1",
                "before": {"running": True, "started_at": 100}},
    "text": "stop proj-feed-1",
}  # fmt: skip


def _sign(db: Any, approver: str, *, proposal: str = "prop_1", h: str = PAYLOAD_HASH) -> None:
    with db.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO approval_signatures (id, tenant_id, proposal_id, approver_id, "
                "payload_hash, signed_ts) VALUES (:id, :t, :p, :u, :h, 1)"
            ),
            {"id": f"sig_{approver}", "t": TENANT, "p": proposal, "u": approver, "h": h},
        )


def test_action_refused_without_approval_or_grant(db: Any, uow: Any) -> None:
    _seed_base(db)
    with uow, pytest.raises(AuthorizationDenied):
        _outbox_insert(uow, action_kind="service_restart")  # no authorization at all
    for n, kind in enumerate(sorted(k.value for k in SYSTEM_KINDS)):
        _seed_grant(db, id=f"grnt_{n}", kind=kind)
        with uow, pytest.raises(AuthorizationDenied):
            _outbox_insert(uow, id=f"obx_{n}", action_kind=kind, idempotency_key=f"i{n}",
                           policy_grant_id=f"grnt_{n}")  # fmt: skip
    # One person's approval is enough for a restart.
    _seed_proposal(db, kind="service_restart")
    _seed_approval(db)
    with uow:
        _outbox_insert(uow, id="obx_ok", action_kind="service_restart", approval_id="appr_1",
                       idempotency_key="ok")  # fmt: skip
        uow.commit()


@pytest.mark.parametrize("kind", sorted(k.value for k in TWO_PERSON_KINDS))
def test_two_person_both_engines(db: Any, uow: Any, kind: str) -> None:
    """The trigger counts two different people's signatures for the exact payload hash."""
    _seed_base(db)
    _seed_proposal(db, kind=kind)
    _seed_approval(db)
    with uow, pytest.raises(AuthorizationDenied):
        _outbox_insert(uow, action_kind=kind, approval_id="appr_1")  # no signatures
    _sign(db, APPROVER)
    with uow, pytest.raises(AuthorizationDenied):
        _outbox_insert(uow, action_kind=kind, approval_id="appr_1")  # one person
    _sign(db, CREATOR, h="sha256:other")
    with uow, pytest.raises(AuthorizationDenied):
        _outbox_insert(uow, action_kind=kind, approval_id="appr_1")  # signed another payload
    with db.begin() as conn:
        conn.execute(sa.text("DELETE FROM approval_signatures WHERE approver_id = :u"),
                     {"u": CREATOR})  # fmt: skip
    _sign(db, CREATOR)
    with uow:
        _outbox_insert(uow, action_kind=kind, approval_id="appr_1")
        uow.commit()


def _service(db: Any, uow: Any, clock: Any, ids: Any, events: Any) -> ApprovalService:
    writer = OutboxWriter(uow=uow, repo=OutboxRepo(uow), ids=ids)
    gate = GateService(uow=uow, clock=clock, ids=ids, events=events, catalog=CATALOG,
                       ttl=timedelta(hours=24), outbox=writer)  # fmt: skip
    return ApprovalService(uow=uow, gate=gate, outbox=writer, tenant_id=TENANT)


def _stop_proposal(db: Any, uow: Any, clock: Any, ids: Any, events: Any) -> Proposal:
    _seed_base(db)
    with db.begin() as conn:
        conn.execute(sa.text("UPDATE cases SET service = 'feed' WHERE id = :c"), {"c": CASE_ID})
    writer = OutboxWriter(uow=uow, repo=OutboxRepo(uow), ids=ids)
    gate = GateService(uow=uow, clock=clock, ids=ids, events=events, catalog=CATALOG,
                       ttl=timedelta(hours=24), outbox=writer)  # fmt: skip
    spec = ActionSpec(
        kind=ActionKind.SERVICE_STOP,
        target=TargetRef(service="feed", system="docker", ref="proj-feed-1"),
        scope="sop:sop-feed@abc:stop:service_stop",
        payload=STOP,
    )
    found = gate.submit(CASE_ID, spec, TraceContext(TENANT, "trace_seed", "span"))
    assert isinstance(found, Proposal)
    return found


def _outbox_rows(db: Any) -> int:
    with db.connect() as conn:
        return int(conn.execute(sa.text("SELECT COUNT(*) FROM outbox")).scalar_one())


def test_two_person_required_for_high_risk(
    db: Any, uow: Any, clock: Any, ids: Any, events: Any
) -> None:
    proposal = _stop_proposal(db, uow, clock, ids, events)
    approvals = _service(db, uow, clock, ids, events)
    first = approvals.approve(proposal.id, APPROVER, seen_hash=proposal.payload_hash, grants=ADMIN)
    assert (first.approval_id, first.outbox_id) == (None, None), "one person isn't enough"
    assert _outbox_rows(db) == 0
    second = approvals.approve(proposal.id, CREATOR, seen_hash=proposal.payload_hash, grants=ADMIN)
    assert second.approval_id is not None and second.outbox_id is not None
    assert _outbox_rows(db) == 1


def test_same_approver_twice_rejected(db: Any, uow: Any, clock: Any, ids: Any, events: Any) -> None:
    proposal = _stop_proposal(db, uow, clock, ids, events)
    approvals = _service(db, uow, clock, ids, events)
    approvals.approve(proposal.id, APPROVER, seen_hash=proposal.payload_hash, grants=ADMIN)
    with pytest.raises(DomainValidationError, match="second, different person"):
        approvals.approve(proposal.id, APPROVER, seen_hash=proposal.payload_hash, grants=ADMIN)
    assert _outbox_rows(db) == 0
    with db.begin() as conn, pytest.raises(sa.exc.IntegrityError):
        conn.execute(
            sa.text(
                "INSERT INTO approval_signatures (id, tenant_id, proposal_id, approver_id, "
                "payload_hash, signed_ts) VALUES ('dup', :t, :p, :u, :h, :ts)"
            ),
            {"t": TENANT, "p": proposal.id, "u": APPROVER, "h": proposal.payload_hash,
             "ts": int(clock.now().timestamp())},
        )  # fmt: skip
