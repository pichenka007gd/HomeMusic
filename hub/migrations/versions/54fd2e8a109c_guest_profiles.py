"""Persistent guest profiles with one-time transfer to registered users."""

import sqlalchemy as sa
from alembic import op

revision = "54fd2e8a109c"
down_revision = "a29046d8e731"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table("guest_profiles",
                    sa.Column("token_hash", sa.String(64), primary_key=True),
                    sa.Column("expires_at", sa.DateTime, nullable=False),
                    sa.Column("favorites", sa.JSON, nullable=False),
                    sa.Column("events", sa.JSON, nullable=False))
    op.create_index("ix_guest_profiles_expires_at", "guest_profiles", ["expires_at"])


def downgrade() -> None:
    op.drop_table("guest_profiles")
