"""One owner can bookmark an order containing several source publications."""

import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None


def upgrade() -> None:
    op.create_table(
        "orders",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("owner_id", sa.Integer, nullable=False),
        sa.Column("state", sa.String, nullable=False),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("snapshot", sa.Text, nullable=False),
        sa.CheckConstraint("state IN ('new', 'saved', 'hidden')"),
        sa.UniqueConstraint("owner_id", "id"),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_saved", "orders", ["owner_id", "state"])
    op.create_table(
        "publications",
        sa.Column("owner_id", sa.Integer, primary_key=True),
        sa.Column("source", sa.String, primary_key=True),
        sa.Column("external_id", sa.String, primary_key=True),
        sa.Column("order_id", sa.Integer, nullable=False),
        sa.Column("url_key", sa.String, nullable=False),
        sa.Column("company_key", sa.String, nullable=False),
        sa.Column("role_key", sa.String, nullable=False),
        sa.Column("first_seen", sa.String, nullable=False),
        sa.Column("payload", sa.Text, nullable=False),
        sa.ForeignKeyConstraint(["owner_id", "order_id"], ["orders.owner_id", "orders.id"]),
    )
    op.create_index("ix_order", "publications", ["order_id"])
    op.create_index("ix_url", "publications", ["owner_id", "url_key"])
    op.create_index("ix_role", "publications", ["owner_id", "company_key", "role_key"])


def downgrade() -> None:
    op.drop_table("publications")
    op.drop_table("orders")
