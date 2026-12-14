"""hierarchy detach

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-14 14:00:42.211090
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("hierarchy", schema=None) as batch_op:
        batch_op.alter_column("parent_id", existing_type=sa.VARCHAR(length=255), nullable=True)


def downgrade() -> None:
    with op.batch_alter_table("hierarchy", schema=None) as batch_op:
        batch_op.alter_column("parent_id", existing_type=sa.VARCHAR(length=255), nullable=False)
