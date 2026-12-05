"""create tenant_bill_counters table and unique constraint on bills

Revision ID: d3e4f5a6b7c8
Revises: c2d3e4f5a6b7
Create Date: 2026-11-21 22:20:00.000000

Creates a dedicated per-tenant counter table (tenant_bill_counters) to completely
isolate bill numbering lock contention from the tenants table.
Safely ensures a unique constraint on bills(tenant_id, bill_number) exists,
skipping recreation if already present in production.
"""

from typing import Sequence, Union
import logging

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

logger = logging.getLogger("alembic.runtime.migration")

# revision identifiers, used by Alembic.
revision: str = "d3e4f5a6b7c8"
down_revision: Union[str, Sequence[str], None] = "c2d3e4f5a6b7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _table_exists(bind, table_name: str) -> bool:
    inspector = sa.inspect(bind)
    return inspector.has_table(table_name)


def _constraint_or_index_exists(bind, table_name: str, name: str) -> bool:
    inspector = sa.inspect(bind)
    try:
        uqs = inspector.get_unique_constraints(table_name)
        if any(uq.get("name") == name for uq in uqs):
            return True
        idxs = inspector.get_indexes(table_name)
        if any(idx.get("name") == name for idx in idxs):
            return True
    except Exception:
        pass

    if bind.dialect.name == "postgresql":
        res_class = bind.execute(
            sa.text("SELECT 1 FROM pg_class WHERE relname = :name"),
            {"name": name},
        ).scalar()
        if res_class:
            return True

        res_con = bind.execute(
            sa.text(
                """
                SELECT 1 FROM pg_constraint c
                JOIN pg_class t ON c.conrelid = t.oid
                WHERE t.relname = :table_name AND c.conname = :name
                """
            ),
            {"table_name": table_name, "name": name},
        ).scalar()
        if res_con:
            return True

    return False


def upgrade() -> None:
    bind = op.get_bind()

    # 1. Create tenant_bill_counters table if not already existing
    if not _table_exists(bind, "tenant_bill_counters"):
        logger.info("Creating tenant_bill_counters table")
        op.create_table(
            "tenant_bill_counters",
            sa.Column(
                "tenant_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("tenants.id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column(
                "last_bill_number",
                sa.Integer(),
                nullable=False,
                server_default="0",
            ),
        )
    else:
        logger.info("Table tenant_bill_counters already exists. Skipping creation.")

    # 2. Backfill counters from tenants.last_bill_number and bills table
    op.execute(
        """
        INSERT INTO tenant_bill_counters (tenant_id, last_bill_number)
        SELECT
            t.id,
            COALESCE(
                t.last_bill_number,
                (
                    SELECT MAX(CAST(SUBSTRING(b.bill_number FROM '[0-9]+$') AS INTEGER))
                    FROM bills b
                    WHERE b.tenant_id = t.id
                      AND b.bill_number ~ '^BILL-[0-9]+$'
                ),
                0
            )
        FROM tenants t
        ON CONFLICT (tenant_id) DO NOTHING;
        """
    )

    # 3. Add unique constraint on bills(tenant_id, bill_number) only if not already present
    if not _constraint_or_index_exists(bind, "bills", "uq_bills_tenant_bill_number"):
        logger.info("Adding unique constraint uq_bills_tenant_bill_number to bills table")
        op.create_unique_constraint(
            "uq_bills_tenant_bill_number",
            "bills",
            ["tenant_id", "bill_number"],
        )
    else:
        logger.info(
            "Constraint or relation 'uq_bills_tenant_bill_number' already exists on bills. Skipping."
        )


def downgrade() -> None:
    bind = op.get_bind()
    # Only drop table if it exists
    if _table_exists(bind, "tenant_bill_counters"):
        op.drop_table("tenant_bill_counters")
    # Note: We do NOT drop uq_bills_tenant_bill_number because it originated in f7955749ce29
