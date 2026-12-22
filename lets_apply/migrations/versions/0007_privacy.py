"""Keep preferences separate from the anonymous stop flag for this single-user instance."""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"


def upgrade() -> None:
    op.create_table(
        "thresholds",
        sa.Column("owner_id", sa.Integer, primary_key=True),
        sa.Column("notify_fit", sa.Integer, nullable=False),
        sa.Column("notify_check", sa.Integer, nullable=False),
        sa.CheckConstraint("notify_fit BETWEEN 0 AND 100 AND notify_check BETWEEN 0 AND 100"),
    )
    op.create_table(
        "instance",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("stopped", sa.Boolean, nullable=False),
        sa.Column("restored_at", sa.Integer, nullable=False),
        sa.CheckConstraint("id = 1"),
    )
    op.execute("INSERT INTO instance (id, stopped, restored_at) VALUES (1, 0, 0)")
    op.add_column("outbox", sa.Column("recheck", sa.Boolean, nullable=False, server_default="0"))
    op.add_column("publications", sa.Column("inactive_since", sa.Integer))


def downgrade() -> None:
    op.drop_column("outbox", "recheck")
    op.drop_column("publications", "inactive_since")
    op.drop_table("instance")
    op.drop_table("thresholds")
