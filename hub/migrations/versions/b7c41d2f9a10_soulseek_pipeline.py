"""Saved Soulseek candidate lists for the split search/download pipeline."""

import sqlalchemy as sa
from alembic import op

revision = "b7c41d2f9a10"
down_revision = "684ced222921"
branch_labels = depends_on = None


def upgrade() -> None:
    op.create_table(
        "soulseek_tracks",
        sa.Column("track_id", sa.Integer(), sa.ForeignKey("tracks.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="new"),
        sa.Column("imprint", sa.JSON),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("searched_at", sa.DateTime),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("error", sa.Text),
    )
    op.create_index("ix_soulseek_tracks_status", "soulseek_tracks", ["status"])
    op.create_table(
        "soulseek_candidates",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("track_id", sa.Integer(), sa.ForeignKey("tracks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("rank", sa.Integer(), nullable=False),
        sa.Column("peer", sa.String(500), nullable=False),
        sa.Column("filename", sa.String(4096), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("verdict", sa.String(512)),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("track_id", "peer", "filename"),
    )
    op.create_index("ix_soulseek_candidates_track_id", "soulseek_candidates", ["track_id"])


def downgrade() -> None:
    op.drop_table("soulseek_candidates")
    op.drop_table("soulseek_tracks")
