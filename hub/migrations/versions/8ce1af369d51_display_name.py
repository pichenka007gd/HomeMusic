"""Add an optional display name without changing the Navidrome login."""

import sqlalchemy as sa
from alembic import op

revision = "8ce1af369d51"
down_revision = "54fd2e8a109c"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("display_name", sa.String(40), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "display_name")
