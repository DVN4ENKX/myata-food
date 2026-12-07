"""security token_version and active table_session unique index

Revision ID: 9a1f2c3d4e5b
Revises: 3cd448ea3044
Create Date: 2026-12-06 17:00:00.000000
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "9a1f2c3d4e5b"
down_revision: str | None = "3cd448ea3044"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("users", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("token_version", sa.Integer(), nullable=False, server_default="0")
        )

    op.create_index(
        "uq_table_sessions_active_table",
        "table_sessions",
        ["table_id"],
        unique=True,
        sqlite_where=sa.text("ended_at IS NULL"),
        postgresql_where=sa.text("ended_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_table_sessions_active_table", table_name="table_sessions")
    with op.batch_alter_table("users", schema=None) as batch_op:
        batch_op.drop_column("token_version")
