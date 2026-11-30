"""0028_versions: learning lineage (ARCH §10, §10.1; WP-217, ADR-0027 §2).

One row per version of a distilled artifact (a recovery runbook first). A draft
has no approver and isn't active. Deploying sets ``approved_by`` and makes it
the artifact's one active version; rolling back restores the version before.
``holdout_disjoint_check`` records ARCH §10.1's check (1: passed) and
``eval_report`` the training and holdout cases it was judged on.

Revision ID: 0028
Revises: 0027
Create Date: 2026-12-01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "versions",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("tenant_id", sa.Text, nullable=False),
        sa.Column("artifact", sa.Text, nullable=False),
        sa.Column("sha", sa.Text, nullable=False),
        sa.Column("content", sa.Text, nullable=False),
        sa.Column("eval_report", sa.Text, nullable=False),
        sa.Column("holdout_disjoint_check", sa.Integer, nullable=False),
        sa.Column("approved_by", sa.Text, sa.ForeignKey("users.id"), nullable=True),
        sa.Column("active", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("ts", sa.BigInteger, nullable=False),
        sa.Column("deployed_ts", sa.BigInteger, nullable=True),
        sa.UniqueConstraint("tenant_id", "artifact", "sha", name="uq_versions_artifact_sha"),
        # ARCH §10.1: nothing goes live without a person and a passed holdout check.
        sa.CheckConstraint(
            "active = 0 OR (approved_by IS NOT NULL AND holdout_disjoint_check = 1)",
            name="ck_versions_active_approved",
        ),
    )
    op.create_index("ix_versions_artifact", "versions", ["tenant_id", "artifact", "active"])


def downgrade() -> None:
    op.drop_index("ix_versions_artifact", "versions")
    op.drop_table("versions")
