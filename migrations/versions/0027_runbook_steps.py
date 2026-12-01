"""0027_runbook_steps: a recovery runbook's steps as they run (ADR-0027, WP-217).

One row per proposed recovery step. A step is proposed only once the step before
it ran and was verified; the row records where it got to (``proposed``,
``verified``, ``failed``, or ``stopped`` when its proposal was rejected or
expired) and why.

Revision ID: 0027
Revises: 0026
Create Date: 2026-12-01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "runbook_steps",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("tenant_id", sa.Text, nullable=False),
        sa.Column("case_id", sa.Text, sa.ForeignKey("cases.id"), nullable=False),
        sa.Column(
            "proposal_id", sa.Text, sa.ForeignKey("proposals.id"), nullable=False, unique=True
        ),
        sa.Column("sop_doc", sa.Text, nullable=False),
        sa.Column("sop_hash", sa.Text, nullable=False),
        sa.Column("step_id", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False, server_default=sa.text("'proposed'")),
        sa.Column("reason", sa.Text, nullable=True),
        sa.Column("created_ts", sa.BigInteger, nullable=False),
        sa.Column("executed_ts", sa.BigInteger, nullable=True),
        sa.Column("decided_ts", sa.BigInteger, nullable=True),
        sa.CheckConstraint(
            "status IN ('proposed', 'verified', 'failed', 'stopped')",
            name="ck_runbook_steps_status",
        ),
    )
    op.create_index("ix_runbook_steps_case", "runbook_steps", ["tenant_id", "case_id"])
    op.create_index("ix_runbook_steps_open", "runbook_steps", ["tenant_id", "status"])


def downgrade() -> None:
    op.drop_index("ix_runbook_steps_open", "runbook_steps")
    op.drop_index("ix_runbook_steps_case", "runbook_steps")
    op.drop_table("runbook_steps")
