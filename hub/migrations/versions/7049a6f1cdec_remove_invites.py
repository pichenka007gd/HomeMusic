"""Remove registration codes, leaving user accounts and sessions intact."""

import sqlalchemy as sa
from alembic import op

revision = '7049a6f1cdec'
down_revision = 'b7c41d2f9a10'
branch_labels = depends_on = None


def upgrade() -> None:
    op.drop_table('invites')


def downgrade() -> None:
    op.create_table(
        'invites',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('code', sa.String(32), nullable=False, unique=True),
        sa.Column('note', sa.String(128), nullable=False),
        sa.Column('created_by', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL')),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('expires_at', sa.DateTime(), nullable=False),
        sa.Column('used_at', sa.DateTime()),
        sa.Column('used_by', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL')),
    )
