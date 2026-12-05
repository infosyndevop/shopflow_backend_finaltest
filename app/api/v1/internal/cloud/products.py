from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.core.database import AsyncPGSession, get_db
from app.api.v1.internal.cloud.auth import verify_cloud_service_token
from app.api.v1.internal.cloud.schemas import (
    CloudProductDetailResponse,
    CloudProductListItem,
    CloudProductListResponse,
    CloudProductUsageResponse,
    CloudProductVariantItem,
    CloudStockSummaryResponse,
    PaginatedMeta,
    ProductUsageItem,
)

router = APIRouter(
    prefix="/shops/{tenant_id}/products",
    tags=["Cloud Internal - Product & Inventory Management"],
    dependencies=[Depends(verify_cloud_service_token)],
)


@router.get("", response_model=CloudProductListResponse)
async def list_shop_products(
    tenant_id: UUID,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    status_filter: str | None = Query(None, alias="status"),
    search: str | None = Query(None),
    db: AsyncPGSession = Depends(get_db),
):
    """
    List products scoped to the shop with bounded pagination and optional filtering.
    """
    exists = await db.fetchval("SELECT id FROM tenants WHERE id = $1", tenant_id)
    if not exists:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )

    where_clauses = ["p.tenant_id = $1"]
    params: list = [tenant_id]

    if status_filter:
        params.append(status_filter.upper())
        where_clauses.append(f"p.status = ${len(params)}")
    if search:
        params.append(f"%{search.strip()}%")
        where_clauses.append(f"p.name ILIKE ${len(params)}")

    where_sql = " AND ".join(where_clauses)

    total = int(
        await db.fetchval(
            f"SELECT COUNT(p.id) FROM products p WHERE {where_sql}",
            *params,
        )
        or 0
    )

    limit_idx = len(params) + 1
    offset_idx = len(params) + 2
    rows = await db.fetch(
        f"""
        WITH variant_counts AS (
            SELECT product_id, COUNT(id) AS v_count
            FROM product_variants
            WHERE tenant_id = $1
            GROUP BY product_id
        )
        SELECT p.id, p.tenant_id, p.category_id, p.name, p.description,
               p.status, p.created_at, p.updated_at,
               COALESCE(vc.v_count, 0) AS variant_count
        FROM products p
        LEFT JOIN variant_counts vc ON vc.product_id = p.id
        WHERE {where_sql}
        ORDER BY p.created_at DESC, p.id DESC
        LIMIT ${limit_idx} OFFSET ${offset_idx}
        """,
        *params,
        limit,
        offset,
    )

    product_items = [
        CloudProductListItem(
            id=row["id"],
            tenant_id=row["tenant_id"],
            category_id=row["category_id"],
            name=row["name"],
            description=row["description"],
            status=row["status"],
            variant_count=int(row["variant_count"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
        for row in rows
    ]

    return CloudProductListResponse(
        meta=PaginatedMeta(total=total, limit=limit, offset=offset),
        products=product_items,
    )


# -------------------------------------------------------------
# STATIC ROUTES: Register BEFORE dynamic /{product_id}
# -------------------------------------------------------------


@router.get("/stock/summary", response_model=CloudStockSummaryResponse)
async def get_stock_summary(
    tenant_id: UUID,
    db: AsyncPGSession = Depends(get_db),
):
    """
    Get aggregated inventory stock statistics for the shop.
    """
    exists = await db.fetchval("SELECT id FROM tenants WHERE id = $1", tenant_id)
    if not exists:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )

    total_products = int(
        await db.fetchval("SELECT COUNT(id) FROM products WHERE tenant_id = $1", tenant_id)
        or 0
    )

    v_stats = await db.fetchrow(
        """
        SELECT
            COUNT(id) AS total_variants,
            COALESCE(SUM(stock_quantity), 0.000) AS total_stock_units,
            COUNT(id) FILTER (WHERE status = 'ACTIVE' AND stock_quantity <= low_stock_threshold) AS low_stock_count,
            COUNT(id) FILTER (WHERE status = 'ACTIVE' AND stock_quantity <= 0.000) AS out_of_stock_count,
            COALESCE(SUM(stock_quantity * selling_price) FILTER (WHERE status = 'ACTIVE'), 0.00) AS total_inventory_value
        FROM product_variants
        WHERE tenant_id = $1
        """,
        tenant_id,
    )

    return CloudStockSummaryResponse(
        tenant_id=tenant_id,
        total_products=total_products,
        total_variants=int(v_stats["total_variants"]) if v_stats else 0,
        total_stock_units=v_stats["total_stock_units"] if v_stats else Decimal("0.000"),
        low_stock_variants_count=int(v_stats["low_stock_count"]) if v_stats else 0,
        out_of_stock_variants_count=int(v_stats["out_of_stock_count"]) if v_stats else 0,
        total_inventory_value=v_stats["total_inventory_value"] if v_stats else Decimal("0.00"),
    )


@router.get("/usage", response_model=CloudProductUsageResponse)
async def get_product_usage(
    tenant_id: UUID,
    db: AsyncPGSession = Depends(get_db),
):
    """
    Get product utilization and top sales analytics for the shop.
    """
    exists = await db.fetchval("SELECT id FROM tenants WHERE id = $1", tenant_id)
    if not exists:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )

    total_catalog = int(
        await db.fetchval("SELECT COUNT(id) FROM products WHERE tenant_id = $1", tenant_id)
        or 0
    )

    sales_rows = await db.fetch(
        """
        SELECT
            pv.product_id,
            p.name AS product_name,
            COALESCE(SUM(bi.quantity), 0.000) AS units_sold,
            COALESCE(SUM(bi.line_total), 0.00) AS revenue_gen
        FROM bill_items bi
        JOIN bills b ON b.id = bi.bill_id
        JOIN product_variants pv ON pv.id = bi.product_variant_id
        JOIN products p ON p.id = pv.product_id
        WHERE b.tenant_id = $1 AND b.status != 'CANCELLED'
        GROUP BY pv.product_id, p.name
        ORDER BY SUM(bi.line_total) DESC
        LIMIT 10
        """,
        tenant_id,
    )
    top_items = [
        ProductUsageItem(
            product_id=row["product_id"],
            product_name=row["product_name"],
            units_sold=row["units_sold"],
            revenue_generated=row["revenue_gen"],
        )
        for row in sales_rows
    ]

    total_distinct_sold = int(
        await db.fetchval(
            """
            SELECT COUNT(DISTINCT pv.product_id)
            FROM bill_items bi
            JOIN product_variants pv ON pv.id = bi.product_variant_id
            JOIN bills b ON b.id = bi.bill_id
            WHERE b.tenant_id = $1 AND b.status != 'CANCELLED'
            """,
            tenant_id,
        )
        or 0
    )

    utilization = (
        (
            Decimal(str(total_distinct_sold))
            / Decimal(str(total_catalog))
            * Decimal("100.00")
        ).quantize(Decimal("0.01"))
        if total_catalog > 0
        else Decimal("0.00")
    )

    return CloudProductUsageResponse(
        tenant_id=tenant_id,
        top_selling_products=top_items,
        total_distinct_products_sold=total_distinct_sold,
        total_catalog_products=total_catalog,
        catalog_utilization_percent=utilization,
    )


# -------------------------------------------------------------
# DYNAMIC ROUTES: Scoped by /{product_id}
# -------------------------------------------------------------


@router.get("/{product_id}", response_model=CloudProductDetailResponse)
async def get_shop_product_detail(
    tenant_id: UUID,
    product_id: UUID,
    db: AsyncPGSession = Depends(get_db),
):
    """
    Get full details of a product and its variants strictly scoped to the tenant.
    """
    product = await db.fetchrow(
        """
        SELECT id, tenant_id, category_id, name, description, status, created_at, updated_at
        FROM products
        WHERE id = $1 AND tenant_id = $2
        """,
        product_id,
        tenant_id,
    )
    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Product not found for this shop",
        )

    variants = await db.fetch(
        """
        SELECT id, product_id, package_quantity, unit, barcode, sku,
               selling_price, offer_price, tax_rate, stock_quantity,
               low_stock_threshold, status, created_at, updated_at
        FROM product_variants
        WHERE product_id = $1 AND tenant_id = $2
        ORDER BY created_at ASC, id ASC
        """,
        product_id,
        tenant_id,
    )

    variant_items = [
        CloudProductVariantItem(
            id=v["id"],
            product_id=v["product_id"],
            package_quantity=v["package_quantity"],
            unit=v["unit"],
            barcode=v["barcode"],
            sku=v["sku"],
            selling_price=v["selling_price"],
            offer_price=v["offer_price"],
            tax_rate=v["tax_rate"],
            stock_quantity=v["stock_quantity"],
            low_stock_threshold=v["low_stock_threshold"],
            status=v["status"],
            created_at=v["created_at"],
            updated_at=v["updated_at"],
        )
        for v in variants
    ]

    return CloudProductDetailResponse(
        id=product["id"],
        tenant_id=product["tenant_id"],
        category_id=product["category_id"],
        name=product["name"],
        description=product["description"],
        status=product["status"],
        variants=variant_items,
        created_at=product["created_at"],
        updated_at=product["updated_at"],
    )


@router.get("/{product_id}/variants", response_model=list[CloudProductVariantItem])
async def get_shop_product_variants(
    tenant_id: UUID,
    product_id: UUID,
    db: AsyncPGSession = Depends(get_db),
):
    """
    Get list of variants for a specific product strictly scoped to the tenant.
    """
    exists = await db.fetchval(
        "SELECT id FROM products WHERE id = $1 AND tenant_id = $2",
        product_id,
        tenant_id,
    )
    if not exists:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Product not found for this shop",
        )

    variants = await db.fetch(
        """
        SELECT id, product_id, package_quantity, unit, barcode, sku,
               selling_price, offer_price, tax_rate, stock_quantity,
               low_stock_threshold, status, created_at, updated_at
        FROM product_variants
        WHERE product_id = $1 AND tenant_id = $2
        ORDER BY created_at ASC, id ASC
        """,
        product_id,
        tenant_id,
    )

    return [
        CloudProductVariantItem(
            id=v["id"],
            product_id=v["product_id"],
            package_quantity=v["package_quantity"],
            unit=v["unit"],
            barcode=v["barcode"],
            sku=v["sku"],
            selling_price=v["selling_price"],
            offer_price=v["offer_price"],
            tax_rate=v["tax_rate"],
            stock_quantity=v["stock_quantity"],
            low_stock_threshold=v["low_stock_threshold"],
            status=v["status"],
            created_at=v["created_at"],
            updated_at=v["updated_at"],
        )
        for v in variants
    ]
