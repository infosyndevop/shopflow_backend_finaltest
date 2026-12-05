"""
app/services/sku_service.py

Tenant-specific automatic numeric SKU generation service using direct asyncpg.
"""

from uuid import UUID

from app.core.database import AsyncPGSession


def format_sku(number: int) -> str:
    """
    Format a positive integer as a standard numeric SKU:
    - Minimum 3 digits with leading zeros (e.g. 1 -> '001', 779 -> '779').
    - Once exceeding 999, expands naturally (e.g. 1000 -> '1000').
    """
    if number <= 0:
        raise ValueError("SKU number must be greater than zero")
    return f"{number:03d}"


class SKUService:
    """
    Service responsible for concurrency-safe tenant-specific SKU allocation
    and cross-table uniqueness verification.
    """

    async def get_max_numeric_sku(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
    ) -> int:
        """
        Determine the maximum numeric SKU for this tenant across both
        product_variants and vegetable_items tables.
        Non-numeric, empty, and NULL SKUs are ignored.
        """
        max_pv = await db.fetchval(
            """
            SELECT COALESCE(MAX(CAST(sku AS INTEGER)), 0)
            FROM product_variants
            WHERE tenant_id = $1
              AND sku IS NOT NULL
              AND sku ~ '^[0-9]+$'
            """,
            tenant_id,
        )
        max_veg = await db.fetchval(
            """
            SELECT COALESCE(MAX(CAST(sku AS INTEGER)), 0)
            FROM vegetable_items
            WHERE tenant_id = $1
              AND sku IS NOT NULL
              AND sku ~ '^[0-9]+$'
            """,
            tenant_id,
        )
        return max(int(max_pv or 0), int(max_veg or 0))

    async def allocate_skus(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        count: int = 1,
    ) -> list[str]:
        """
        Safely allocate `count` sequential numeric SKUs for a tenant.
        Acquires row-level lock on the tenant row to serialize concurrent SKU allocations.
        Does NOT commit the transaction; caller retains transaction boundary.
        """
        if count < 1:
            return []

        # Lock tenant row to serialize SKU generation for this tenant
        await db.fetchval(
            "SELECT id FROM tenants WHERE id = $1 FOR UPDATE",
            tenant_id,
        )

        current_max = await self.get_max_numeric_sku(db, tenant_id)
        return [format_sku(current_max + i) for i in range(1, count + 1)]

    async def allocate_next_sku(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
    ) -> str:
        """Allocate a single next numeric SKU."""
        skus = await self.allocate_skus(db, tenant_id, count=1)
        return skus[0]

    async def check_sku_exists(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        sku: str,
        exclude_variant_id: UUID | None = None,
        exclude_vegetable_id: UUID | None = None,
    ) -> tuple[bool, str | None]:
        """
        Check if an SKU already exists in this tenant across both product_variants
        and vegetable_items tables.
        """
        if not sku or not sku.strip():
            return False, None

        sku_clean = sku.strip()

        if exclude_variant_id is not None:
            pv_exists = await db.fetchval(
                "SELECT id FROM product_variants WHERE tenant_id = $1 AND sku = $2 AND id != $3 LIMIT 1",
                tenant_id,
                sku_clean,
                exclude_variant_id,
            )
        else:
            pv_exists = await db.fetchval(
                "SELECT id FROM product_variants WHERE tenant_id = $1 AND sku = $2 LIMIT 1",
                tenant_id,
                sku_clean,
            )
        if pv_exists is not None:
            return True, "product_variant"

        if exclude_vegetable_id is not None:
            veg_exists = await db.fetchval(
                "SELECT id FROM vegetable_items WHERE tenant_id = $1 AND sku = $2 AND id != $3 LIMIT 1",
                tenant_id,
                sku_clean,
                exclude_vegetable_id,
            )
        else:
            veg_exists = await db.fetchval(
                "SELECT id FROM vegetable_items WHERE tenant_id = $1 AND sku = $2 LIMIT 1",
                tenant_id,
                sku_clean,
            )
        if veg_exists is not None:
            return True, "vegetable_item"

        return False, None


sku_service = SKUService()
