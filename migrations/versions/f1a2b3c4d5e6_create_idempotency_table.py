"""create idempotency_records table

Revision ID: f1a2b3c4d5e6
Revises: e8a9b0c1d2e3
Create Date: 2026-11-18 19:30:00.000000

Adds dedicated PostgreSQL-backed idempotency tracking for financial transactions:
- Enforces strict unique constraint on (tenant_id, user_id, idempotency_key).
- Coordinates reservation, request hashing, execution state, and response caching.
- Guarantees zero duplicate bills, stock deductions, or Kadan transactions.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f1a2b3c4d5e6'
down_revision: Union[str, Sequence[str], None] = 'e8a9b0c1d2e3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'idempotency_records',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('tenant_id', sa.UUID(), nullable=False),
        sa.Column('user_id', sa.UUID(), nullable=False),
        sa.Column('idempotency_key', sa.String(length=255), nullable=False),
        sa.Column('request_hash', sa.String(length=64), nullable=False),
        sa.Column('status', sa.String(length=32), nullable=False, server_default='PENDING'),
        sa.Column('response_json', sa.Text(), nullable=True),
        sa.Column('bill_id', sa.UUID(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['bill_id'], ['bills.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('tenant_id', 'user_id', 'idempotency_key', name='uq_idempotency_tenant_user_key')
    )
    op.create_index(
        'ix_idempotency_records_tenant_id',
        'idempotency_records',
        ['tenant_id'],
        unique=False
    )
    op.create_index(
        'ix_idempotency_records_user_id',
        'idempotency_records',
        ['user_id'],
        unique=False
    )
    op.create_index(
        'ix_idempotency_records_idempotency_key',
        'idempotency_records',
        ['idempotency_key'],
        unique=False
    )
    op.create_index(
        'ix_idempotency_records_expires_at',
        'idempotency_records',
        ['expires_at'],
        unique=False
    )


def downgrade() -> None:
    op.drop_index('ix_idempotency_records_expires_at', table_name='idempotency_records')
    op.drop_index('ix_idempotency_records_idempotency_key', table_name='idempotency_records')
    op.drop_index('ix_idempotency_records_user_id', table_name='idempotency_records')
    op.drop_index('ix_idempotency_records_tenant_id', table_name='idempotency_records')
    op.drop_table('idempotency_records')
