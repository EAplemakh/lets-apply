"""Append-only deal snapshots and one unfinished Telegram form per owner."""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"


def upgrade() -> None:
    op.create_table(
        "application_events",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("owner_id", sa.Integer, nullable=False),
        sa.Column("order_id", sa.Integer, nullable=False),
        sa.Column("previous", sa.Integer, nullable=False),
        sa.Column("created", sa.Integer, nullable=False),
        sa.Column("action", sa.String, nullable=False),
        sa.Column("snapshot", sa.Text, nullable=False),
        sa.ForeignKeyConstraint(["owner_id", "order_id"], ["orders.owner_id", "orders.id"]),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_history", "application_events", ["owner_id", "order_id", "id"])
    op.create_table(
        "application_forms",
        sa.Column("owner_id", sa.Integer, primary_key=True),
        sa.Column("order_id", sa.Integer, nullable=False),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("action", sa.String, nullable=False),
        sa.Column("prompt_id", sa.Integer, nullable=False),
        sa.Column("amount", sa.Integer),
        sa.ForeignKeyConstraint(["owner_id", "order_id"], ["orders.owner_id", "orders.id"]),
    )


def downgrade() -> None:
    op.drop_table("application_forms")
    op.drop_table("application_events")
