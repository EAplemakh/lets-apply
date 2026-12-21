"""Per-source cursors, counters, initial digest and archived thread bookmarks."""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"


def upgrade() -> None:
    op.add_column("publications", sa.Column("thread_id", sa.Integer))
    op.add_column(
        "publications", sa.Column("freelance", sa.Boolean, nullable=False, server_default="0")
    )
    op.add_column(
        "publications", sa.Column("listed", sa.Boolean, nullable=False, server_default="1")
    )
    op.add_column("sources", sa.Column("cursor", sa.Text))
    op.add_column("sources", sa.Column("digest", sa.Text))
    op.add_column("sources", sa.Column("reasons", sa.Text))
    for name in ("added", "errors"):
        op.add_column("sources", sa.Column(name, sa.Integer, nullable=False, server_default="0"))


def downgrade() -> None:
    for name in ("cursor", "digest", "reasons", "added", "errors"):
        op.drop_column("sources", name)
    for name in ("thread_id", "freelance", "listed"):
        op.drop_column("publications", name)
