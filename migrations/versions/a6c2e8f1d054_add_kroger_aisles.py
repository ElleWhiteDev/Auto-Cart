"""Add the household's Kroger store and saved aisles

Revision ID: a6c2e8f1d054
Revises: f4a9d2c7b813
Create Date: 2026-12-27 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'a6c2e8f1d054'
down_revision = 'f4a9d2c7b813'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('households', sa.Column('kroger_location_id', sa.String(20), nullable=True))
    op.add_column('households', sa.Column('kroger_store_address', sa.Text(), nullable=True))
    op.create_table(
        'kroger_aisles',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('household_id', sa.Integer(), nullable=False),
        sa.Column('location_id', sa.String(20), nullable=False),
        sa.Column('ingredient_name', sa.String(100), nullable=False),
        sa.Column('aisle', sa.Text(), nullable=False),
        sa.Column('picked', sa.Boolean(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['household_id'], ['households.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint(
            'household_id', 'location_id', 'ingredient_name', name='unique_household_aisle'
        ),
    )


def downgrade():
    op.drop_table('kroger_aisles')
    op.drop_column('households', 'kroger_store_address')
    op.drop_column('households', 'kroger_location_id')
