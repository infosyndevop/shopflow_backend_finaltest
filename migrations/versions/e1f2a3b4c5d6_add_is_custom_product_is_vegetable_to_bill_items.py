"""add is_custom_product and is_vegetable to bill_items

Revision ID: e1f2a3b4c5d6
Revises: 2a3b4c5d6e7f
Create Date: 2026-11-07 02:40:00.000000

Adds two boolean flags to bill_items:

  is_custom_product – True when the item has no product master record.
                      The cashier manually entered the name and MRP.
                      product_id and product_variant_id are always NULL
                      when this flag is True.

  is_vegetable      – True when the item is a vegetable / loose-weight
                      product.  Combined with is_custom_product=True it
                      identifies a custom vegetable line that should appear
                      in the vegetable bill history.

Both columns are non-nullable with a server default of 'false' so that
all existing rows are safely backfilled without a data migration.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "e1f2a3b4c5d6"
down_revision: Union[str, None] = "2a3b4c5d6e7f"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Add is_custom_product flag.
    # Existing rows represent registered-product lines → backfilled to false.
    op.add_column(
        "bill_items",
        sa.Column(
            "is_custom_product",
            sa.Boolean(),
            nullable=False,
            server_default="false",
        ),
    )

    # Add is_vegetable flag.
    # Existing vegetable bill items do NOT have this flag set retroactively
    # because the previous schema stored vegetable lines by product_id,
    # not by this flag.  New lines created by the vegetable billing endpoint
    # will have is_vegetable=True going forward.
    op.add_column(
        "bill_items",
        sa.Column(
            "is_vegetable",
            sa.Boolean(),
            nullable=False,
            server_default="false",
        ),
    )


def downgrade() -> None:
    op.drop_column("bill_items", "is_vegetable")
    op.drop_column("bill_items", "is_custom_product")

