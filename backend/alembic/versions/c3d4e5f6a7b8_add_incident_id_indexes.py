"""add incident_id indexes declared by the models

The models have always declared index=True on incident_id for these tables, but no migration created
the indexes. Every incident trace and approval lookup filters on incident_id.

Revision ID: c3d4e5f6a7b8
Revises: b2c3d4e5f6a7
Create Date: 2026-12-20

"""

from collections.abc import Sequence

from alembic import op

revision: str = "c3d4e5f6a7b8"
down_revision: str | Sequence[str] | None = "b2c3d4e5f6a7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("agent_decisions", "approvals", "audit_logs", "incident_events")


def upgrade() -> None:
    for table in TABLES:
        op.create_index(f"ix_{table}_incident_id", table, ["incident_id"], if_not_exists=True)


def downgrade() -> None:
    for table in TABLES:
        op.drop_index(f"ix_{table}_incident_id", table_name=table, if_exists=True)
