"""0030_tool_reviews: a bound tool's evals, trust review and approval (ADR-0029, WP-302).

One row per binding hash: the capability, the binding's hash (capability,
server URL, tool, class and tier, profile and fixed arguments), the last eval
report and whether it passed, the trust review's note and reviewer, and the
approval. A binding is registered only when its current hash is approved.

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-02
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "tool_reviews",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("tenant_id", sa.Text, nullable=False),
        sa.Column("capability", sa.Text, nullable=False),
        sa.Column("binding_hash", sa.Text, nullable=False),
        sa.Column("binding_json", sa.Text, nullable=False),
        sa.Column("eval_json", sa.Text),
        sa.Column("eval_passed", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("evaluated_ts", sa.BigInteger),
        sa.Column("review_note", sa.Text),
        sa.Column("reviewed_by", sa.Text),
        sa.Column("reviewed_ts", sa.BigInteger),
        sa.Column("approved_by", sa.Text),
        sa.Column("approved_ts", sa.BigInteger),
        sa.Column("revoked_ts", sa.BigInteger),
        sa.Column("updated_ts", sa.BigInteger, nullable=False),
        sa.UniqueConstraint("tenant_id", "binding_hash", name="uq_tool_reviews_binding"),
    )


def downgrade() -> None:
    op.drop_table("tool_reviews")
