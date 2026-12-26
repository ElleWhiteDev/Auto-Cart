"""Add Homestead connections

Revision ID: e1b7c4d9a206
Revises: c3f8d5a1e2b4
Create Date: 2026-12-26 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'e1b7c4d9a206'
down_revision = 'c3f8d5a1e2b4'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'homestead_connections',
        sa.Column('household_id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('code_hash', sa.String(64), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['household_id'], ['households.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('household_id'),
        sa.UniqueConstraint('code_hash', name='unique_homestead_code'),
    )


def downgrade():
    op.drop_table('homestead_connections')
