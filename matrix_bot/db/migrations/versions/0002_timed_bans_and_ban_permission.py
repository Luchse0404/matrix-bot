"""timed bans and ban permission

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-14 11:46:39.424389
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import matrix_bot.db.models

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("bans", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("expires_at", matrix_bot.db.models.UTCDateTime(), nullable=True)
        )
        batch_op.create_index(batch_op.f("ix_bans_expires_at"), ["expires_at"], unique=False)

    with op.batch_alter_table("roles", schema=None) as batch_op:
        batch_op.add_column(sa.Column("can_ban", sa.Boolean(), server_default="0", nullable=False))


def downgrade() -> None:
    with op.batch_alter_table("roles", schema=None) as batch_op:
        batch_op.drop_column("can_ban")

    with op.batch_alter_table("bans", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_bans_expires_at"))
        batch_op.drop_column("expires_at")
