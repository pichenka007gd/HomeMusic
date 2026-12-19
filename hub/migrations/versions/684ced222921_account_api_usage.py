"""Persist request quotas for regular accounts."""

import sqlalchemy as sa
from alembic import op

revision = "684ced222921"
down_revision = "9a4b981ff4f2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table("account_api_usage",
                    sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
                    sa.Column("burst_window", sa.Integer(), nullable=False),
                    sa.Column("burst_count", sa.Integer(), nullable=False),
                    sa.Column("day_window", sa.Integer(), nullable=False),
                    sa.Column("day_count", sa.Integer(), nullable=False))


def downgrade() -> None:
    op.drop_table("account_api_usage")
