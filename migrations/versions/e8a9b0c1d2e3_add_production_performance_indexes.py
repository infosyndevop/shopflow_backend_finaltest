"""add production performance indexes and pg_trgm

Revision ID: e8a9b0c1d2e3
Revises: 251d390af9e9
Create Date: 2026-11-17 01:00:00.000000

Adds production performance indexes:
1. pg_trgm extension and GIN trigram index on products(name) for fast ILIKE search.
2. Composite index on products(tenant_id, status, name) for tenant catalogue queries.
3. Composite index on product_variants(tenant_id, status, stock_quantity) for low-stock queries.
4. Composite index on kadan_transactions(tenant_id, bill_id, transaction_type) for bill-detail and cancellation lookups.
5. Composite index on payments(tenant_id, bill_id, status) for bill payment lookups.

All operations are non-destructive, backward-compatible, and safely reversible.
Dialect-aware to support testing environments cleanly.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e8a9b0c1d2e3'
down_revision: Union[str, Sequence[str], None] = '251d390af9e9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    is_postgres = bind.dialect.name == "postgresql"

    if is_postgres:
        # Enable pg_trgm extension for fast partial/substring fuzzy searches
        op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm;")

        # GIN trigram index on products.name for ILIKE %term% acceleration
        op.execute(
            "CREATE INDEX IF NOT EXISTS ix_products_name_trgm "
            "ON products USING gin (name gin_trgm_ops);"
        )

    # Composite B-tree indexes for multi-tenant filter performance
    op.create_index(
        'ix_products_tenant_status_name',
        'products',
        ['tenant_id', 'status', 'name'],
        unique=False,
        if_not_exists=True,
    )

    op.create_index(
        'ix_product_variants_tenant_status_stock',
        'product_variants',
        ['tenant_id', 'status', 'stock_quantity'],
        unique=False,
        if_not_exists=True,
    )

    op.create_index(
        'ix_kadan_transactions_tenant_bill_type',
        'kadan_transactions',
        ['tenant_id', 'bill_id', 'transaction_type'],
        unique=False,
        if_not_exists=True,
    )

    op.create_index(
        'ix_payments_tenant_bill_status',
        'payments',
        ['tenant_id', 'bill_id', 'status'],
        unique=False,
        if_not_exists=True,
    )


def downgrade() -> None:
    bind = op.get_bind()
    is_postgres = bind.dialect.name == "postgresql"

    op.drop_index('ix_payments_tenant_bill_status', table_name='payments', if_exists=True)
    op.drop_index('ix_kadan_transactions_tenant_bill_type', table_name='kadan_transactions', if_exists=True)
    op.drop_index('ix_product_variants_tenant_status_stock', table_name='product_variants', if_exists=True)
    op.drop_index('ix_products_tenant_status_name', table_name='products', if_exists=True)

    if is_postgres:
        op.execute("DROP INDEX IF EXISTS ix_products_name_trgm;")
