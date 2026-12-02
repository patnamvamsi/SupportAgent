"""0031_tenant_keys: content-hashed ids are unique per tenant, not across them (WP-305).

``graph_facts``, ``graph_questions`` and ``onboarding_requests`` take their ids
from a hash of what they describe (a fact, a question, a plugin's access
request), with no tenant in it. Two tenants with the same fact shared one
primary key. Each primary key becomes ``(tenant_id, id)``: the ids, and the
vault entries keyed by request id, stay as they are.

Revision ID: 0031
Revises: 0030
Create Date: 2026-12-02
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None

TABLES = ("graph_facts", "graph_questions", "onboarding_requests")


def _repkey(table: str, columns: list[str]) -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        # SQLite can't alter a primary key: copy the table, as it is, under the new key.
        inspector = sa.inspect(bind)
        old = sa.Table(table, sa.MetaData(), autoload_with=bind)
        new = sa.Table(
            table,
            sa.MetaData(),
            *(
                sa.Column(c.name, c.type, nullable=c.nullable, server_default=c.server_default)
                for c in old.columns
            ),
            sa.PrimaryKeyConstraint(*columns, name=f"pk_{table}"),
            *(
                sa.CheckConstraint(sa.text(ck["sqltext"]), name=ck["name"])
                for ck in inspector.get_check_constraints(table)
            ),
            *(
                sa.Index(ix["name"], *ix["column_names"], unique=bool(ix["unique"]))
                for ix in inspector.get_indexes(table)
            ),
        )
        with op.batch_alter_table(table, recreate="always", copy_from=new):
            pass
        return
    name = sa.inspect(bind).get_pk_constraint(table)["name"]
    op.drop_constraint(name, table, type_="primary")
    op.create_primary_key(f"pk_{table}", table, columns)


def upgrade() -> None:
    for table in TABLES:
        _repkey(table, ["tenant_id", "id"])


def downgrade() -> None:
    for table in TABLES:
        _repkey(table, ["id"])
