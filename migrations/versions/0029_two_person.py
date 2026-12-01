"""0029_two_person: two different approvers for high-risk kinds (ADR-0027, WP-218; was WP-206).

``approval_signatures`` holds one row per person who approved a proposal's exact
payload hash (one per person: the same approver twice is refused by the unique
key). ``trg_outbox_inv01`` is recreated with two more rules, both enforced at the
database edge:

- a kind in ``TWO_PERSON_KINDS`` (``service_stop``, ``record_update``) is
  enforceable on the approval path only with signatures from two different
  people for the payload hash it carries;
- a kind in ``SYSTEM_KINDS`` is never enforceable on the grant path: a step on a
  system waits for a person in v0.2.

The kind lists are literals generated from the domain constants, like 0003's.

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from supportagent.domain.kinds import (
    CUSTOMER_FACING_KINDS,
    NEVER_EXECUTABLE_KINDS,
    SYSTEM_KINDS,
    TWO_PERSON_KINDS,
    ActionKind,
)

revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None


def _ordered(values: frozenset[ActionKind]) -> list[str]:
    return [k.value for k in ActionKind if k in values]


def _lit_list(values: list[str]) -> str:
    return "(" + ", ".join(repr(v) for v in values) + ")"


NEVER = _ordered(NEVER_EXECUTABLE_KINDS)
CUSTOMER = _ordered(CUSTOMER_FACING_KINDS)
SYSTEM = _ordered(SYSTEM_KINDS)
TWO_PERSON = _ordered(TWO_PERSON_KINDS)
PLAN_SEND_KINDS = ["customer_comment", "send_email_customer"]


def _condition(prefix: str, now_expr: str, template_expr: str, *, two_person: bool) -> str:
    """0003's INV-01 predicate; with ``two_person``, this revision's two rules added."""
    kind = f"{prefix}.action_kind"
    tenant = f"{prefix}.tenant_id"
    signatures = (
        f"AND ({kind} NOT IN {_lit_list(TWO_PERSON)} OR ("
        "SELECT COUNT(DISTINCT s.approver_id) FROM approval_signatures s "
        "WHERE s.proposal_id = p.id AND s.tenant_id = p.tenant_id "
        "AND s.payload_hash = p.payload_hash) >= 2) "
        if two_person
        else ""
    )
    no_system_grant = f"AND {kind} NOT IN {_lit_list(SYSTEM)} " if two_person else ""
    return (
        f"{kind} IN {_lit_list(NEVER)} "
        "OR NOT ("
        f"({prefix}.approval_id IS NOT NULL AND EXISTS ("
        "SELECT 1 FROM approvals a JOIN proposals p ON p.id = a.proposal_id "
        f"WHERE a.id = {prefix}.approval_id "
        "AND a.status = 'approved' AND p.status = 'approved' "
        f"AND a.tenant_id = {tenant} AND p.tenant_id = {tenant} "
        f"AND a.payload_hash = {prefix}.payload_hash "
        f"AND p.payload_hash = {prefix}.payload_hash "
        f"AND p.action_kind = {kind} "
        f"{signatures}"
        ")) "
        "OR "
        f"({prefix}.policy_grant_id IS NOT NULL "
        f"AND {kind} NOT IN {_lit_list(CUSTOMER)} "
        f"{no_system_grant}"
        "AND EXISTS ("
        "SELECT 1 FROM policy_grants g "
        f"WHERE g.id = {prefix}.policy_grant_id "
        "AND g.status = 'approved' "
        f"AND g.tenant_id = {tenant} "
        f"AND g.action_kind = {kind} AND g.scope = {prefix}.scope "
        f"AND g.valid_to_ts > {now_expr}"
        ")) "
        "OR "
        f"({prefix}.comms_plan_id IS NOT NULL "
        f"AND {kind} IN {_lit_list(PLAN_SEND_KINDS)} "
        "AND EXISTS ("
        "SELECT 1 FROM comms_plans cp JOIN approvals a ON a.id = cp.approval_id "
        f"WHERE cp.id = {prefix}.comms_plan_id "
        "AND cp.status = 'approved' "
        "AND a.status = 'approved' "
        "AND a.payload_hash = cp.plan_hash "
        f"AND cp.tenant_id = {tenant} AND a.tenant_id = {tenant} "
        f"AND {template_expr} = cp.template_id"
        "))"
        ")"
    )


def _trigger(*, two_person: bool) -> None:
    if op.get_bind().dialect.name == "sqlite":
        condition = _condition(
            "new",
            "CAST(strftime('%s','now') AS INTEGER)",
            "json_extract(new.payload_json, '$.template_id')",
            two_person=two_person,
        )
        op.execute("DROP TRIGGER IF EXISTS trg_outbox_inv01")
        op.execute(
            "CREATE TRIGGER trg_outbox_inv01 "
            "BEFORE INSERT ON outbox "
            "BEGIN "
            "SELECT RAISE(ABORT, 'INV-01: outbox row lacks valid authorization') "
            f"WHERE {condition}; "
            "END;"
        )
        return
    condition = _condition(
        "NEW",
        "extract(epoch FROM now())::bigint",
        "(NEW.payload_json::jsonb ->> 'template_id')",
        two_person=two_person,
    )
    # The trigger calls the function by name: replacing the function replaces the rule.
    op.execute(
        "CREATE OR REPLACE FUNCTION fn_outbox_inv01() RETURNS trigger AS $fn$ "
        "BEGIN "
        f"IF {condition} THEN "
        "RAISE EXCEPTION 'INV-01: outbox row lacks valid authorization'; "
        "END IF; "
        "RETURN NEW; "
        "END; "
        "$fn$ LANGUAGE plpgsql"
    )


def upgrade() -> None:
    op.create_table(
        "approval_signatures",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("tenant_id", sa.Text, nullable=False),
        sa.Column("proposal_id", sa.Text, sa.ForeignKey("proposals.id"), nullable=False),
        sa.Column("approver_id", sa.Text, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("payload_hash", sa.Text, nullable=False),
        sa.Column("signed_ts", sa.BigInteger, nullable=False),
        # The same approver twice is one signature, not two.
        sa.UniqueConstraint("proposal_id", "approver_id", name="uq_approval_signatures_person"),
    )
    _trigger(two_person=True)


def downgrade() -> None:
    _trigger(two_person=False)
    op.drop_table("approval_signatures")
