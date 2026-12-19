"""Keep a weekly Spotify import quota per account."""

import sqlalchemy as sa
from alembic import op

revision = "9a4b981ff4f2"
down_revision = "8ce1af369d51"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("spotify_import_at", sa.DateTime(), nullable=True))
    op.execute("""
        UPDATE users SET spotify_import_at = (
            SELECT max(created_at) FROM imports WHERE user_id = users.id AND source = 'spotify'
        )
    """)


def downgrade() -> None:
    op.drop_column("users", "spotify_import_at")
