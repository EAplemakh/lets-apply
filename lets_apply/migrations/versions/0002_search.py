"""Per-owner search state, listing lifetime and one delivery per order."""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade() -> None:
    op.add_column("publications", sa.Column("expires_at", sa.Integer))
    op.add_column("publications", sa.Column("checked_at", sa.Integer))
    op.create_index("ix_expiry", "publications", ["owner_id", "expires_at"])
    op.create_table(
        "sources",
        sa.Column("owner_id", sa.Integer, primary_key=True),
        sa.Column("source", sa.String, primary_key=True),
        sa.Column("attempt", sa.Integer, nullable=False),
        sa.Column("success", sa.Integer),
        sa.Column("due", sa.Integer, nullable=False),
        sa.Column("failures", sa.Integer, nullable=False),
        sa.Column("error", sa.String),
        sa.Column("pages", sa.Integer, nullable=False),
        sa.Column("received", sa.Integer, nullable=False),
        sa.Column("duplicates", sa.Integer, nullable=False),
    )
    op.create_table(
        "outbox",
        sa.Column("owner_id", sa.Integer, primary_key=True),
        sa.Column("order_id", sa.Integer, primary_key=True),
        sa.Column("status", sa.String, nullable=False),
        sa.Column("due", sa.Integer, nullable=False),
        sa.Column("message_id", sa.Integer),
        sa.ForeignKeyConstraint(
            ["owner_id", "order_id"], ["orders.owner_id", "orders.id"], ondelete="CASCADE"
        ),
        sa.CheckConstraint("status IN ('pending','sending','sent','unknown','skipped','failed')"),
    )
    op.create_index("ix_pending", "outbox", ["owner_id", "status", "due"])


def downgrade() -> None:
    op.drop_table("outbox")
    op.drop_table("sources")
    op.drop_index("ix_expiry", table_name="publications")
    op.drop_column("publications", "checked_at")
    op.drop_column("publications", "expires_at")
