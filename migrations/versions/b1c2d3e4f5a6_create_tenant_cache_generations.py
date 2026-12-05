"""create tenant_cache_generations table

Revision ID: b1c2d3e4f5a6
Revises: f1a2b3c4d5e6
Create Date: 2026-11-18 22:00:00.000000

Adds PostgreSQL-backed durable cache generation tracking for tenants:
- Guarantees monotonic cache versions that survive Redis outages/restarts.
- Prevents stale cache data from resurfacing upon Redis recovery.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b1c2d3e4f5a6'
down_revision: Union[str, Sequence[str], None] = 'f1a2b3c4d5e6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'tenant_cache_generations',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('tenant_id', sa.UUID(), nullable=False),
        sa.Column('resource_type', sa.String(length=64), nullable=False, server_default='products'),
        sa.Column('generation', sa.Integer(), nullable=False, server_default='1'),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('tenant_id', 'resource_type', name='uq_tenant_cache_resource')
    )
    op.create_index(
        'ix_tenant_cache_generations_tenant_id',
        'tenant_cache_generations',
        ['tenant_id'],
        unique=False
    )


def downgrade() -> None:
    op.drop_index('ix_tenant_cache_generations_tenant_id', table_name='tenant_cache_generations')
    op.drop_table('tenant_cache_generations')
