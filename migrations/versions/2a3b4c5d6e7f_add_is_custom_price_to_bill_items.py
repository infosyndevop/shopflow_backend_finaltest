"""add is_custom_price to bill_items

Revision ID: 2a3b4c5d6e7f
Revises: 165e081013bb
Create Date: 2026-11-02 16:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "2a3b4c5d6e7f"
down_revision: Union[str, None] = "165e081013bb"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Add is_custom_price flag to bill_items.
    # Existing rows are set to false (normal-price billing).
    op.add_column(
        "bill_items",
        sa.Column(
            "is_custom_price",
            sa.Boolean(),
            nullable=False,
            server_default="false",
        ),
    )


def downgrade() -> None:
    op.drop_column("bill_items", "is_custom_price")

