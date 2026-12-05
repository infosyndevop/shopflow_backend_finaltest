"""add unique constraint to product_variants sku

Revision ID: 4c5d6e7f8a9b
Revises: 3b4c5d6e7f8a
Create Date: 2026-11-02 18:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "4c5d6e7f8a9b"
down_revision: Union[str, None] = "3b4c5d6e7f8a"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    # 1. Check whether the unique constraint already exists
    existing_constraints = [
        c["name"]
        for c in inspector.get_unique_constraints("product_variants")
        if c.get("name")
    ]
    if "uq_product_variants_tenant_sku" in existing_constraints:
        return

    # 2. Check for existing duplicate non-empty SKUs within each tenant
    duplicate_check = bind.execute(
        sa.text(
            """
            SELECT tenant_id, sku, COUNT(*) as cnt
            FROM product_variants
            WHERE sku IS NOT NULL AND TRIM(sku) != ''
            GROUP BY tenant_id, sku
            HAVING COUNT(*) > 1
            """
        )
    ).fetchall()

    if duplicate_check:
        dup_details = ", ".join(
            f"(tenant={row[0]}, sku='{row[1]}', count={row[2]})"
            for row in duplicate_check
        )
        raise RuntimeError(
            f"Cannot add unique constraint uq_product_variants_tenant_sku. "
            f"Existing duplicate SKUs detected: {dup_details}. "
            "Please resolve duplicate SKUs before running this migration."
        )

    # 3. Check for multiple empty-string SKUs within each tenant
    empty_duplicate_check = bind.execute(
        sa.text(
            """
            SELECT tenant_id, COUNT(*) as cnt
            FROM product_variants
            WHERE sku IS NOT NULL AND TRIM(sku) = ''
            GROUP BY tenant_id
            HAVING COUNT(*) > 1
            """
        )
    ).fetchall()

    if empty_duplicate_check:
        empty_details = ", ".join(
            f"(tenant={row[0]}, count={row[1]})"
            for row in empty_duplicate_check
        )
        raise RuntimeError(
            f"Cannot add unique constraint uq_product_variants_tenant_sku. "
            f"Multiple empty-string SKUs detected in tenant(s): {empty_details}. "
            "Please normalize empty-string SKUs to NULL before running this migration."
        )

    # 4. Add tenant-scoped unique constraint on product_variants(tenant_id, sku)
    op.create_unique_constraint(
        "uq_product_variants_tenant_sku",
        "product_variants",
        ["tenant_id", "sku"],
    )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_constraints = [
        c["name"]
        for c in inspector.get_unique_constraints("product_variants")
        if c.get("name")
    ]
    if "uq_product_variants_tenant_sku" in existing_constraints:
        op.drop_constraint(
            "uq_product_variants_tenant_sku",
            "product_variants",
            type_="unique",
        )
