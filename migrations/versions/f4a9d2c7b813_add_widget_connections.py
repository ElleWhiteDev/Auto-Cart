"""Add widget connections

Revision ID: f4a9d2c7b813
Revises: e1b7c4d9a206
Create Date: 2026-12-26 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'f4a9d2c7b813'
down_revision = 'e1b7c4d9a206'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'widget_connections',
        sa.Column('household_id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('code_hash', sa.String(64), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['household_id'], ['households.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('household_id', 'user_id'),
        sa.UniqueConstraint('code_hash', name='unique_widget_code'),
    )


def downgrade():
    op.drop_table('widget_connections')
