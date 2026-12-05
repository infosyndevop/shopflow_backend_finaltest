from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from app.core.database import AsyncPGSession, RowModel, to_row_model, to_row_models


class ProductRepository:

    async def create_product(
        self,
        db: AsyncPGSession,
        product: dict | RowModel,
    ) -> RowModel:
        data = product.to_dict() if isinstance(product, RowModel) else dict(product)
        product_id = data.get("id") or uuid4()
        now = datetime.now(timezone.utc)
        row = await db.fetchrow(
            """
            INSERT INTO products (id, tenant_id, category_id, name, description, status, created_at, updated_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $7)
            RETURNING *
            """,
            product_id,
            data["tenant_id"],
            data.get("category_id"),
            data["name"],
            data.get("description"),
            data.get("status", "ACTIVE"),
            now,
        )
        res = to_row_model(row)
        res.variants = []
        return res

    async def create_variant(
        self,
        db: AsyncPGSession,
        variant: dict | RowModel,
    ) -> RowModel:
        data = variant.to_dict() if isinstance(variant, RowModel) else dict(variant)
        variant_id = data.get("id") or uuid4()
        now = datetime.now(timezone.utc)
        row = await db.fetchrow(
            """
            INSERT INTO product_variants (
                id, tenant_id, product_id, package_quantity, unit, barcode, sku,
                selling_price, offer_price, tax_rate, stock_quantity,
                low_stock_threshold, status, created_at, updated_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $14)
            RETURNING *
            """,
            variant_id,
            data["tenant_id"],
            data["product_id"],
            data["package_quantity"],
            data["unit"],
            data.get("barcode"),
            data.get("sku"),
            data["selling_price"],
            data.get("offer_price"),
            data.get("tax_rate", 0),
            data.get("stock_quantity", 0),
            data.get("low_stock_threshold", 5),
            data.get("status", "ACTIVE"),
            now,
        )
        return to_row_model(row)

    async def _attach_variants(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        products: list[RowModel],
    ) -> list[RowModel]:
        if not products:
            return []
        product_ids = [p.id for p in products]
        v_rows = await db.fetch(
            """
            SELECT * FROM product_variants
            WHERE tenant_id = $1 AND product_id = ANY($2::uuid[])
            ORDER BY created_at ASC
            """,
            tenant_id,
            product_ids,
        )
        by_product: dict[UUID, list[RowModel]] = {pid: [] for pid in product_ids}
        for vr in v_rows:
            vm = RowModel(vr)
            by_product.setdefault(vm.product_id, []).append(vm)
        for p in products:
            p.variants = by_product.get(p.id, [])
        return products

    async def get_product_by_id(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        product_id: UUID,
    ) -> RowModel | None:
        row = await db.fetchrow(
            """
            SELECT * FROM products
            WHERE id = $1 AND tenant_id = $2 AND status = 'ACTIVE'
            LIMIT 1
            """,
            product_id,
            tenant_id,
        )
        if row is None:
            return None
        product = to_row_model(row)
        await self._attach_variants(db, tenant_id, [product])
        return product

    async def get_all_products(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
    ) -> list[RowModel]:
        rows = await db.fetch(
            """
            SELECT * FROM products
            WHERE tenant_id = $1 AND status = 'ACTIVE'
            ORDER BY name ASC
            """,
            tenant_id,
        )
        products = to_row_models(rows)
        return await self._attach_variants(db, tenant_id, products)

    async def search_products(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        search_term: str,
    ) -> list[RowModel]:
        search_pattern = f"%{search_term}%"
        rows = await db.fetch(
            """
            SELECT * FROM products
            WHERE tenant_id = $1 AND status = 'ACTIVE' AND name ILIKE $2
            ORDER BY name ASC
            """,
            tenant_id,
            search_pattern,
        )
        products = to_row_models(rows)
        return await self._attach_variants(db, tenant_id, products)

    def _hydrate_variant_with_product(self, row: Any) -> RowModel:
        data = dict(row)
        product_data = {}
        variant_data = {}
        for k, v in data.items():
            if k.startswith("p_"):
                product_data[k[2:]] = v
            else:
                variant_data[k] = v
        variant = RowModel(variant_data)
        variant.product = RowModel(product_data) if product_data.get("id") is not None else None
        return variant

    async def get_variant_by_barcode(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        barcode: str,
    ) -> RowModel | None:
        row = await db.fetchrow(
            """
            SELECT
                pv.*,
                p.id AS p_id,
                p.tenant_id AS p_tenant_id,
                p.category_id AS p_category_id,
                p.name AS p_name,
                p.description AS p_description,
                p.status AS p_status,
                p.created_at AS p_created_at,
                p.updated_at AS p_updated_at
            FROM product_variants pv
            JOIN products p ON p.id = pv.product_id
            WHERE pv.tenant_id = $1 AND pv.barcode = $2 AND pv.status = 'ACTIVE'
            LIMIT 1
            """,
            tenant_id,
            barcode,
        )
        return self._hydrate_variant_with_product(row) if row is not None else None

    async def get_variant_by_id(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        variant_id: UUID,
    ) -> RowModel | None:
        row = await db.fetchrow(
            """
            SELECT
                pv.*,
                p.id AS p_id,
                p.tenant_id AS p_tenant_id,
                p.category_id AS p_category_id,
                p.name AS p_name,
                p.description AS p_description,
                p.status AS p_status,
                p.created_at AS p_created_at,
                p.updated_at AS p_updated_at
            FROM product_variants pv
            JOIN products p ON p.id = pv.product_id
            WHERE pv.id = $1 AND pv.tenant_id = $2 AND pv.status = 'ACTIVE'
            LIMIT 1
            """,
            variant_id,
            tenant_id,
        )
        return self._hydrate_variant_with_product(row) if row is not None else None

    async def get_low_stock_variants(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
    ) -> list[RowModel]:
        rows = await db.fetch(
            """
            SELECT
                pv.*,
                p.id AS p_id,
                p.tenant_id AS p_tenant_id,
                p.category_id AS p_category_id,
                p.name AS p_name,
                p.description AS p_description,
                p.status AS p_status,
                p.created_at AS p_created_at,
                p.updated_at AS p_updated_at
            FROM product_variants pv
            JOIN products p ON p.id = pv.product_id
            WHERE pv.tenant_id = $1
              AND pv.status = 'ACTIVE'
              AND pv.stock_quantity <= pv.low_stock_threshold
            ORDER BY pv.stock_quantity ASC
            """,
            tenant_id,
        )
        return [self._hydrate_variant_with_product(r) for r in rows]

    async def get_variants_ordered_by_stock(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
    ) -> list[RowModel]:
        rows = await db.fetch(
            """
            SELECT
                pv.*,
                p.id AS p_id,
                p.tenant_id AS p_tenant_id,
                p.category_id AS p_category_id,
                p.name AS p_name,
                p.description AS p_description,
                p.status AS p_status,
                p.created_at AS p_created_at,
                p.updated_at AS p_updated_at
            FROM product_variants pv
            JOIN products p ON p.id = pv.product_id
            WHERE pv.tenant_id = $1 AND pv.status = 'ACTIVE'
            ORDER BY pv.stock_quantity ASC, pv.created_at DESC
            """,
            tenant_id,
        )
        return [self._hydrate_variant_with_product(r) for r in rows]


product_repository = ProductRepository()
