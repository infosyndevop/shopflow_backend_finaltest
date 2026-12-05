"""add cancelled_at and cancelled_by to bills

Revision ID: 3b4c5d6e7f8a
Revises: 2a3b4c5d6e7f
Create Date: 2026-11-02 17:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "3b4c5d6e7f8a"
down_revision: Union[str, None] = "2a3b4c5d6e7f"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Add cancelled_by: FK to users.id, nullable, NULL for non-cancelled bills.
    op.add_column(
        "bills",
        sa.Column(
            "cancelled_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
            comment="User who cancelled this bill; NULL if never cancelled.",
        ),
    )

    # Add cancelled_at: timestamptz, nullable, NULL for non-cancelled bills.
    op.add_column(
        "bills",
        sa.Column(
            "cancelled_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="Timestamp when this bill was cancelled; NULL if not cancelled.",
        ),
    )

    # Index cancelled_by for efficient lookup of bills cancelled by a user.
    op.create_index(
        "ix_bills_cancelled_by",
        "bills",
        ["cancelled_by"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_bills_cancelled_by", table_name="bills")
    op.drop_column("bills", "cancelled_at")
    op.drop_column("bills", "cancelled_by")

