"""Persist the owner's pause across restarts."""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"


def upgrade() -> None:
    op.create_table("paused", sa.Column("owner_id", sa.Integer, primary_key=True))


def downgrade() -> None:
    op.drop_table("paused")
