from collections import defaultdict
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status

from app.api.v1.internal.voice_auth import verify_voice_ai_service_key
from app.core.database import AsyncPGSession, get_db, to_row_models

router = APIRouter(
    prefix="/tenants/{tenant_id}/catalogue",
    tags=["Internal - Voice AI Catalogue"],
    dependencies=[Depends(verify_voice_ai_service_key)],
)


def _decimal_text(value: Decimal | None) -> str | None:
    return str(value) if value is not None else None


async def _validate_tenant(
    tenant_id: UUID,
    x_tenant_id: str | None,
    db: AsyncPGSession,
):
    if x_tenant_id is not None and x_tenant_id != str(tenant_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant header does not match requested tenant",
        )

    tenant = await db.fetchrow(
        "SELECT id, status FROM tenants WHERE id = $1 LIMIT 1",
        tenant_id,
    )
    if tenant is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )
    if str(tenant["status"]).upper() != "ACTIVE":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Shop is not active",
        )


@router.get("")
async def get_tenant_catalogue(
    tenant_id: UUID,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: AsyncPGSession = Depends(get_db),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=100, ge=1, le=250),
):
    """
    Read-only packaged-product catalogue for Voice AI.
    Loose-only products are excluded.
    """
    await _validate_tenant(tenant_id=tenant_id, x_tenant_id=x_tenant_id, db=db)

    where_sql = """
        p.tenant_id = $1
        AND p.status = 'ACTIVE'
        AND (
            NOT EXISTS (
                SELECT 1 FROM vegetable_items vi
                WHERE vi.product_id = p.id AND vi.tenant_id = $1 AND vi.status = 'ACTIVE'
            )
            OR EXISTS (
                SELECT 1 FROM product_variants pv
                WHERE pv.product_id = p.id AND pv.tenant_id = $1 AND pv.status = 'ACTIVE'
            )
        )
    """

    total_products = int(
        await db.fetchval(f"SELECT COUNT(p.id) FROM products p WHERE {where_sql}", tenant_id)
        or 0
    )

    product_rows = await db.fetch(
        f"""
        SELECT p.*
        FROM products p
        WHERE {where_sql}
        ORDER BY p.name ASC, p.id ASC
        LIMIT $2 OFFSET $3
        """,
        tenant_id,
        page_size,
        (page - 1) * page_size,
    )
    products = to_row_models(product_rows)

    product_ids = [p.id for p in products]
    variants_by_product: dict[UUID, list] = defaultdict(list)
    if product_ids:
        v_rows = await db.fetch(
            """
            SELECT * FROM product_variants
            WHERE tenant_id = $1 AND product_id = ANY($2::uuid[]) AND status = 'ACTIVE'
            ORDER BY created_at ASC
            """,
            tenant_id,
            product_ids,
        )
        for vr in v_rows:
            variants_by_product[vr["product_id"]].append(vr)

    category_ids = list({p.category_id for p in products if p.category_id is not None})
    category_names = {}
    if category_ids:
        cat_rows = await db.fetch(
            """
            SELECT id, name FROM categories
            WHERE tenant_id = $1 AND id = ANY($2::uuid[]) AND status = 'ACTIVE'
            """,
            tenant_id,
            category_ids,
        )
        category_names = {str(r["id"]): r["name"] for r in cat_rows}

    response_products = []
    for product in products:
        active_variants = variants_by_product.get(product.id, [])
        variants = []
        for variant in active_variants:
            package_size = f"{_decimal_text(variant['package_quantity'])}{variant['unit']}"
            variants.append({
                "variant_id": str(variant["id"]),
                "variant_name": package_size,
                "sku": variant["sku"],
                "barcode": variant["barcode"],
                "package_size": package_size,
                "unit": variant["unit"],
                "is_active": True,
                "stock_available": float(variant["stock_quantity"]),
            })

        default_unit = active_variants[0]["unit"] if active_variants else "piece"
        response_products.append({
            "product_id": str(product.id),
            "canonical_name": product.name,
            "description": product.description,
            "category": (
                category_names.get(str(product.category_id))
                if product.category_id
                else None
            ),
            "default_unit": default_unit,
            "source_type": "packaged",
            "is_loose_product": False,
            "is_active": True,
            "variants": variants,
            "aliases": [],
        })

    return {
        "tenant_id": str(tenant_id),
        "page": page,
        "page_size": page_size,
        "total_products": total_products,
        "has_more": (page * page_size < total_products),
        "products": response_products,
    }


@router.get("/vegetables")
async def get_tenant_vegetable_catalogue(
    tenant_id: UUID,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    db: AsyncPGSession = Depends(get_db),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=100, ge=1, le=250),
):
    """
    Read-only loose-product catalogue for Voice AI.
    Does not expose prices or stock.
    """
    await _validate_tenant(tenant_id=tenant_id, x_tenant_id=x_tenant_id, db=db)

    total_items = int(
        await db.fetchval(
            """
            SELECT COUNT(v.id)
            FROM vegetable_items v
            JOIN products p ON p.id = v.product_id
            WHERE v.tenant_id = $1 AND v.status = 'ACTIVE'
              AND p.tenant_id = $1 AND p.status = 'ACTIVE'
            """,
            tenant_id,
        )
        or 0
    )

    rows = await db.fetch(
        """
        SELECT
            v.id AS v_id,
            v.product_id AS v_product_id,
            v.sku AS v_sku,
            v.unit AS v_unit,
            p.name AS product_name,
            p.category_id AS category_id
        FROM vegetable_items v
        JOIN products p ON p.id = v.product_id
        WHERE v.tenant_id = $1 AND v.status = 'ACTIVE'
          AND p.tenant_id = $1 AND p.status = 'ACTIVE'
        ORDER BY p.name ASC, v.id ASC
        LIMIT $2 OFFSET $3
        """,
        tenant_id,
        page_size,
        (page - 1) * page_size,
    )

    category_ids = list({r["category_id"] for r in rows if r["category_id"] is not None})
    category_names = {}
    if category_ids:
        cat_rows = await db.fetch(
            """
            SELECT id, name FROM categories
            WHERE tenant_id = $1 AND id = ANY($2::uuid[]) AND status = 'ACTIVE'
            """,
            tenant_id,
            category_ids,
        )
        category_names = {str(r["id"]): r["name"] for r in cat_rows}

    vegetable_items = [
        {
            "vegetable_id": str(r["v_id"]),
            "product_id": str(r["v_product_id"]),
            "canonical_name": r["product_name"],
            "category": (
                category_names.get(str(r["category_id"]))
                if r["category_id"]
                else None
            ),
            "sku": r["v_sku"],
            "default_unit": r["v_unit"],
            "source_type": "vegetable",
            "is_loose_product": True,
            "is_active": True,
        }
        for r in rows
    ]

    return {
        "tenant_id": str(tenant_id),
        "page": page,
        "page_size": page_size,
        "total_items": total_items,
        "has_more": (page * page_size < total_items),
        "vegetables": vegetable_items,
    }
