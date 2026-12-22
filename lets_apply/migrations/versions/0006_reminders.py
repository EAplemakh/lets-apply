"""One durable queue for cards, first-run digests and next actions."""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"


def upgrade() -> None:
    op.rename_table("outbox", "cards")
    op.create_table(
        "outbox",
        sa.Column("owner_id", sa.Integer, primary_key=True),
        sa.Column("kind", sa.String, primary_key=True),
        sa.Column("key", sa.String, primary_key=True),
        sa.Column("order_id", sa.Integer),
        sa.Column("orders", sa.JSON),
        sa.Column("status", sa.String, nullable=False),
        sa.Column("due", sa.Integer, nullable=False),
        sa.Column("message_id", sa.Integer),
        sa.Column("sent_at", sa.Integer),
        sa.ForeignKeyConstraint(
            ["owner_id", "order_id"], ["orders.owner_id", "orders.id"], ondelete="CASCADE"
        ),
        sa.CheckConstraint("status IN ('pending','sending','sent','unknown','skipped','failed')"),
        sa.CheckConstraint(
            "(kind IN ('card','step') AND order_id IS NOT NULL) OR "
            "(kind = 'digest' AND order_id IS NULL AND orders IS NOT NULL)"
        ),
    )
    op.execute("""
        INSERT INTO outbox (owner_id, kind, key, order_id, status, due, message_id)
        SELECT owner_id, 'card', order_id, order_id, status, due, message_id FROM cards
    """)
    op.execute("""
        INSERT INTO outbox (owner_id, kind, key, orders, status, due)
        SELECT owner_id, 'digest', source, json_extract(digest, '$.orders'), 'pending',
               json_extract(digest, '$.due') FROM sources WHERE digest IS NOT NULL
    """)
    op.drop_table("cards")
    op.drop_column("sources", "digest")
    op.create_index("ix_pending", "outbox", ["owner_id", "status", "due"])
    op.create_table(
        "source_errors",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("owner_id", sa.Integer, nullable=False),
        sa.Column("source", sa.String, nullable=False),
        sa.Column("created", sa.Integer, nullable=False),
        sa.Column("partial", sa.Boolean, nullable=False),
    )


def downgrade() -> None:
    op.drop_table("source_errors")
    op.add_column("sources", sa.Column("digest", sa.Text))
    op.execute("""
        UPDATE sources SET digest = (
            SELECT json_object('orders', json(orders), 'due', due) FROM outbox
            WHERE owner_id = sources.owner_id AND kind = 'digest'
              AND key = sources.source AND status = 'pending'
        )
    """)
    op.create_table(
        "cards",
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
    op.execute("""
        INSERT INTO cards (owner_id, order_id, status, due, message_id)
        SELECT owner_id, order_id, status, due, message_id FROM outbox WHERE kind = 'card'
    """)
    op.drop_table("outbox")
    op.rename_table("cards", "outbox")
    op.create_index("ix_pending", "outbox", ["owner_id", "status", "due"])
