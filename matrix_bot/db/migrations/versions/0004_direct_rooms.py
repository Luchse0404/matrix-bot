"""direct rooms

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-14 12:31:19.365250
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import matrix_bot.db.models

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "direct_rooms",
        sa.Column("user_id", sa.String(length=255), nullable=False),
        sa.Column("room_id", sa.String(length=255), nullable=False),
        sa.Column("created_at", matrix_bot.db.models.UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_direct_rooms")),
        sa.UniqueConstraint("room_id", name=op.f("uq_direct_rooms_room_id")),
    )


def downgrade() -> None:
    op.drop_table("direct_rooms")
