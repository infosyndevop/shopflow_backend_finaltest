"""add_sku_to_vegetable_items

Revision ID: 165e081013bb
Revises: a6cf579c832e
Create Date: 2026-11-02 15:09:35.658013
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '165e081013bb'
down_revision: Union[str, Sequence[str], None] = 'a6cf579c832e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade database schema."""
    op.add_column(
        'vegetable_items',
        sa.Column('sku', sa.String(length=100), nullable=True),
    )
    op.create_index(
        op.f('ix_vegetable_items_sku'),
        'vegetable_items',
        ['sku'],
        unique=False,
    )
    op.create_unique_constraint(
        'uq_vegetable_items_tenant_sku',
        'vegetable_items',
        ['tenant_id', 'sku'],
    )


def downgrade() -> None:
    """Downgrade database schema."""
    op.drop_constraint(
        'uq_vegetable_items_tenant_sku',
        'vegetable_items',
        type_='unique',
    )
    op.drop_index(
        op.f('ix_vegetable_items_sku'),
        table_name='vegetable_items',
    )
    op.drop_column('vegetable_items', 'sku')
