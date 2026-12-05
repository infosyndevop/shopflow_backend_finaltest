"""add tenant last_bill_number and reporting indexes

Revision ID: c2d3e4f5a6b7
Revises: b1c2d3e4f5a6
Create Date: 2026-11-21 21:00:00.000000

Optimizations:
1. Adds `last_bill_number` integer counter to tenants table with atomic UPDATE ... RETURNING support.
   Backfills the counter from existing bill numbers per tenant.
2. Adds composite indexes for daily transaction reporting:
   - bills(tenant_id, created_at)
   - payments(tenant_id, created_at)
   - kadan_transactions(tenant_id, created_at)
"""

from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c2d3e4f5a6b7'
down_revision: Union[str, Sequence[str], None] = 'b1c2d3e4f5a6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Add last_bill_number counter column to tenants
    op.add_column(
        'tenants',
        sa.Column(
            'last_bill_number',
            sa.Integer(),
            nullable=False,
            server_default='0',
        ),
    )

    # 2. Backfill last_bill_number from existing bills for each tenant
    bind = op.get_bind()
    is_postgres = bind.dialect.name == "postgresql"

    if is_postgres:
        op.execute(
            """
            UPDATE tenants t
            SET last_bill_number = COALESCE((
                SELECT MAX(CAST(SUBSTRING(b.bill_number FROM 6) AS INTEGER))
                FROM bills b
                WHERE b.tenant_id = t.id AND b.bill_number LIKE 'BILL-%'
            ), 0);
            """
        )
    else:
        # SQLite / Generic SQL dialect for local testing
        op.execute(
            """
            UPDATE tenants
            SET last_bill_number = COALESCE((
                SELECT MAX(CAST(SUBSTR(bill_number, 6) AS INTEGER))
                FROM bills
                WHERE bills.tenant_id = tenants.id AND bills.bill_number LIKE 'BILL-%'
            ), 0);
            """
        )

    # 3. Add composite indexes for reporting performance
    op.create_index(
        'ix_bills_tenant_created',
        'bills',
        ['tenant_id', 'created_at'],
        unique=False,
        if_not_exists=True,
    )

    op.create_index(
        'ix_payments_tenant_created',
        'payments',
        ['tenant_id', 'created_at'],
        unique=False,
        if_not_exists=True,
    )

    op.create_index(
        'ix_kadan_transactions_tenant_created',
        'kadan_transactions',
        ['tenant_id', 'created_at'],
        unique=False,
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index('ix_kadan_transactions_tenant_created', table_name='kadan_transactions', if_exists=True)
    op.drop_index('ix_payments_tenant_created', table_name='payments', if_exists=True)
    op.drop_index('ix_bills_tenant_created', table_name='bills', if_exists=True)
    op.drop_column('tenants', 'last_bill_number')
