from collections import defaultdict
import logging
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    status,
)

from app.core.database import AsyncPGSession, get_db, to_row_models
from app.core.dependencies import get_current_user, require_roles
from app.core.cache import cache_service
from app.core.redis import make_tenant_key

logger = logging.getLogger("shopflow.products")

from app.schemas.product import (
    BarcodeProductResponse,
    LowStockAlertResponse,
    ProductCreateData,
    ProductCreateResponse,
    ProductResponse,
    ProductStockResponse,
    ProductUpdateResponse,
    ProductVariantCreate,
    ProductVariantResponse,
    ProductVariantUpdate,
    ProductVariantInventoryUpdate,
    ProductVariantInventoryResponse,
    ProductWithVariantsCreate,
    VariantProductResponse,
)

from app.services.product_service import product_service


# =========================================================
# ROUTER
# =========================================================

router = APIRouter(
    prefix="/products",
    tags=["Products"],
)


# =========================================================
# CREATE PRODUCT
# =========================================================

@router.post(
    "",
    response_model=ProductCreateResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_product(
    data: ProductWithVariantsCreate,
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(require_roles(["OWNER", "MANAGER","EMPLOYEE"])),
):

    tenant_id = current_user["tenant_id"]

    product = await product_service.create_product(
        db=db,
        tenant_id=tenant_id,
        user_id=current_user["user_id"],
        data=data,
    )

    await cache_service.invalidate_products(tenant_id, db=db)

    return ProductCreateResponse(
        type="success",
        message="Product created successfully",
        data=ProductCreateData(
            product_id=product.id
        )
    )


# =========================================================
# ADD VARIANT TO AN EXISTING PRODUCT
# POST /api/v1/products/{product_id}/variants
# =========================================================

@router.post(
    "/{product_id}/variants",
    response_model=ProductVariantResponse,
    status_code=status.HTTP_201_CREATED,
)
async def add_product_variant(
    product_id: UUID,
    data: ProductVariantCreate,
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(
        require_roles(["OWNER", "MANAGER", "EMPLOYEE"])
    ),
):
    tenant_id = current_user["tenant_id"]

    variant = await product_service.add_variant(
        db=db,
        tenant_id=tenant_id,
        user_id=current_user["user_id"],
        product_id=product_id,
        data=data,
    )

    await cache_service.invalidate_product_detail(
        tenant_id=tenant_id,
        product_id=product_id,
        barcode=data.barcode,
        variant_id=variant.id,
        db=db,
    )

    return variant


async def rehydrate_products_with_live_variants(
    db: AsyncPGSession,
    tenant_id: UUID,
    cached_products: list[dict],
) -> list[ProductResponse]:
    """
    Rehydrate cached product metadata with 100% authoritative dynamic variant values
    directly from PostgreSQL using batched queries.
    Guarantees that selling_price, offer_price, tax_rate, stock_quantity, low_stock_threshold,
    and status are NEVER served stale from Redis.
    """
    if not cached_products:
        return []

    product_ids: list[UUID] = []
    for p in cached_products:
        if isinstance(p, dict) and "id" in p:
            try:
                product_ids.append(UUID(str(p["id"])))
            except Exception:
                continue

    if not product_ids:
        raise ValueError("Cached product entries contain no valid product IDs")

    active_rows = await db.fetch(
        "SELECT id FROM products WHERE tenant_id = $1 AND id = ANY($2::uuid[]) AND status = 'ACTIVE'",
        tenant_id,
        product_ids,
    )
    active_ids = {r["id"] for r in active_rows}

    variant_rows = await db.fetch(
        """
        SELECT * FROM product_variants
        WHERE tenant_id = $1 AND product_id = ANY($2::uuid[])
        ORDER BY created_at ASC
        """,
        tenant_id,
        product_ids,
    )
    live_variants = to_row_models(variant_rows)

    variants_by_prod: dict[UUID, list[ProductVariantResponse]] = defaultdict(list)
    for v in live_variants:
        variants_by_prod[v.product_id].append(ProductVariantResponse.model_validate(v))

    rehydrated: list[ProductResponse] = []
    for p in cached_products:
        if not isinstance(p, dict) or "id" not in p:
            continue
        try:
            pid = UUID(str(p["id"]))
        except Exception:
            continue

        if pid not in active_ids:
            continue

        # Combine stable metadata with live dynamic variants
        p_copy = dict(p)
        p_copy["variants"] = variants_by_prod.get(pid, [])
        rehydrated.append(ProductResponse.model_validate(p_copy))

    return rehydrated


# =========================================================
# GET ALL PRODUCTS
# =========================================================

@router.get(
    "",
    response_model=list[ProductResponse],
)
async def get_all_products(
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):

    tenant_id = current_user["tenant_id"]

    # 1. Authoritative generation check against PostgreSQL
    try:
        gen = await cache_service.get_product_cache_generation(tenant_id, db=db)
        cache_key = make_tenant_key(tenant_id, "products", f"v{gen}", "all")

        cached = await cache_service.get_json(cache_key)
        if cached is not None and isinstance(cached, list):
            try:
                return await rehydrate_products_with_live_variants(db, tenant_id, cached)
            except Exception as exc:
                logger.warning(
                    f"Product list cache rehydration failed: {exc}. Falling back to live PostgreSQL."
                )
    except Exception as exc:
        logger.warning(
            f"Authoritative cache generation check failed for list: {exc}. Bypassing unverified cache to live DB."
        )

    # 2. Authoritative PostgreSQL fetch
    products = await product_service.get_all_products(
        db=db,
        tenant_id=tenant_id,
    )

    try:
        gen = await cache_service.get_product_cache_generation(tenant_id, db=db)
        cache_key = make_tenant_key(tenant_id, "products", f"v{gen}", "all")
        serialized = [ProductResponse.model_validate(p).model_dump() for p in products]
        await cache_service.set_json(cache_key, serialized, ttl_seconds=300)
    except Exception as exc:
        logger.debug(f"Product list response cache population skipped: {exc}")

    return products


# =========================================================
# SEARCH PRODUCTS BY NAME
# =========================================================

@router.get(
    "/search",
    response_model=list[ProductResponse],
)
async def search_products(
    q: str = Query(
        ...,
        min_length=1,
        max_length=100,
        description="Product name to search for",
    ),
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):

    tenant_id = current_user["tenant_id"]
    normalized_q = q.lower().strip()

    # 1. Authoritative generation check against PostgreSQL
    try:
        gen = await cache_service.get_product_cache_generation(tenant_id, db=db)
        cache_key = make_tenant_key(tenant_id, "products", f"v{gen}", "search", normalized_q)

        cached = await cache_service.get_json(cache_key)
        if cached is not None and isinstance(cached, list):
            try:
                return await rehydrate_products_with_live_variants(db, tenant_id, cached)
            except Exception as exc:
                logger.warning(
                    f"Product search cache rehydration failed: {exc}. Falling back to live PostgreSQL."
                )
    except Exception as exc:
        logger.warning(
            f"Authoritative cache generation check failed for search: {exc}. Bypassing unverified cache to live DB."
        )

    # 2. Authoritative PostgreSQL search
    products = await product_service.search_products(
        db=db,
        tenant_id=tenant_id,
        search_term=q,
    )

    try:
        gen = await cache_service.get_product_cache_generation(tenant_id, db=db)
        cache_key = make_tenant_key(tenant_id, "products", f"v{gen}", "search", normalized_q)
        serialized = [ProductResponse.model_validate(p).model_dump() for p in products]
        await cache_service.set_json(cache_key, serialized, ttl_seconds=120)
    except Exception as exc:
        logger.debug(f"Product search response cache population skipped: {exc}")

    return products


# =========================================================
# LOW STOCK ALERTS
#
# GET /api/v1/products/low-stock
#
# Returns ACTIVE variants where:
#
# stock_quantity <= low_stock_threshold
#
# Example:
#
# Stock = 3
# Threshold = 5
# -> LOW_STOCK
#
# Stock = 0
# Threshold = 5
# -> OUT_OF_STOCK
# =========================================================

@router.get(
    "/low-stock",
    response_model=list[LowStockAlertResponse],
)
async def get_low_stock_alerts(
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):

    tenant_id = current_user["tenant_id"]

    # Dynamic stock data: always fetched live from authoritative PostgreSQL
    alerts = await product_service.get_low_stock_alerts(
        db=db,
        tenant_id=tenant_id,
    )

    return alerts


# =========================================================
# GET ALL VARIANTS ORDERED BY STOCK ASC
#
# GET /api/v1/products/stock
#
# Returns all ACTIVE variants for the tenant ordered by
# stock_quantity ASC (lowest stock first).
# =========================================================

@router.get(
    "/stock",
    response_model=list[ProductStockResponse],
)
async def get_stock_overview(
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):

    tenant_id = current_user["tenant_id"]

    # Dynamic stock overview: always fetched live from authoritative PostgreSQL
    stock = await product_service.get_stock_overview(
        db=db,
        tenant_id=tenant_id,
    )

    return stock


# =========================================================
# GET PRODUCT BY BARCODE
# =========================================================

@router.get(
    "/barcode/{barcode}",
    response_model=BarcodeProductResponse,
)
async def get_product_by_barcode(
    barcode: str,
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):

    tenant_id = current_user["tenant_id"]

    # Always fetch live from PostgreSQL to guarantee 100% accurate dynamic stock and pricing
    variant = await product_service.get_product_by_barcode(
        db=db,
        tenant_id=tenant_id,
        barcode=barcode,
    )

    return BarcodeProductResponse(
        product_id=variant.product_id,
        variant_id=variant.id,
        product_name=variant.product.name,
        package_quantity=variant.package_quantity,
        unit=variant.unit,
        barcode=variant.barcode,
        selling_price=variant.selling_price,
        offer_price=variant.offer_price,
        tax_rate=variant.tax_rate,
        stock_quantity=variant.stock_quantity,
        low_stock_threshold=variant.low_stock_threshold,
    )


# =========================================================
# GET PRODUCT VARIANT BY ID
# =========================================================

@router.get(
    "/variant/{variant_id}",
    response_model=VariantProductResponse,
)
async def get_variant_by_id(
    variant_id: UUID,
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):

    tenant_id = current_user["tenant_id"]

    # Always fetch live from PostgreSQL to guarantee authoritative stock, price, and availability
    variant = await product_service.get_variant_by_id(
        db=db,
        tenant_id=tenant_id,
        variant_id=variant_id,
    )

    return VariantProductResponse(
        variant_id=variant.id,
        product_id=variant.product_id,
        tenant_id=variant.tenant_id,

        product_name=variant.product.name,
        product_description=variant.product.description,
        category_id=variant.product.category_id,

        package_quantity=variant.package_quantity,
        unit=variant.unit,

        barcode=variant.barcode,
        sku=variant.sku,

        selling_price=variant.selling_price,
        offer_price=variant.offer_price,

        tax_rate=variant.tax_rate,

        stock_quantity=variant.stock_quantity,
        low_stock_threshold=variant.low_stock_threshold,

        status=variant.status,
    )


# =========================================================
# UPDATE PRODUCT / VARIANT
# =========================================================

@router.patch(
    "/variant/{variant_id}",
    response_model=ProductUpdateResponse,
)
async def update_variant(
    variant_id: UUID,
    data: ProductVariantUpdate,
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(require_roles(["OWNER", "MANAGER","EMPLOYEE"])),
):

    # -----------------------------------------------------
    # Get tenant from authenticated context
    # -----------------------------------------------------

    tenant_id = current_user["tenant_id"]

    try:

        # -------------------------------------------------
        # Update product / variant
        # -------------------------------------------------

        result = await product_service.update_variant(
            db=db,
            tenant_id=tenant_id,
            user_id=current_user["user_id"],
            variant_id=variant_id,
            data=data,
        )

        prod_id = result.get("product_id") if isinstance(result, dict) else getattr(result, "product_id", None)
        await cache_service.invalidate_product_detail(
            tenant_id=tenant_id,
            product_id=prod_id or variant_id,
            variant_id=variant_id,
            db=db,
        )

        # -------------------------------------------------
        # Success response
        # -------------------------------------------------

        return ProductUpdateResponse(
            type="success",
            message="Product updated successfully",
            data=result,
            reason=None,
            error=None,
        )

    except HTTPException as exc:

        # -------------------------------------------------
        # Expected application failure
        # -------------------------------------------------

        return ProductUpdateResponse(
            type="failed",
            message="Product update failed",
            data=None,
            reason=str(exc.detail),
            error=None,
        )

    except Exception:

        # -------------------------------------------------
        # Unexpected server error
        # -------------------------------------------------

        return ProductUpdateResponse(
            type="failed",
            message="Product update failed",
            data=None,
            reason=None,
            error="Internal server error",
        )


# =========================================================
# UPDATE PRODUCT VARIANT INVENTORY
# =========================================================

@router.patch(
    "/variants/{variant_id}/inventory",
    response_model=ProductVariantInventoryResponse,
)
async def update_variant_inventory(
    variant_id: UUID,
    data: ProductVariantInventoryUpdate,
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(require_roles(["OWNER", "MANAGER", "EMPLOYEE"])),
):

    # -----------------------------------------------------
    # Get tenant from authenticated context
    # -----------------------------------------------------

    tenant_id = current_user["tenant_id"]

    try:
        # -------------------------------------------------
        # Update product variant inventory
        # -------------------------------------------------

        result = await product_service.update_variant_inventory(
            db=db,
            tenant_id=tenant_id,
            user_id=current_user["user_id"],
            variant_id=variant_id,
            data=data,
        )

        prod_id = result.get("product_id") if isinstance(result, dict) else getattr(result, "product_id", None)
        await cache_service.invalidate_product_detail(
            tenant_id=tenant_id,
            product_id=prod_id or variant_id,
            variant_id=variant_id,
            db=db,
        )

        # -------------------------------------------------
        # Success response
        # -------------------------------------------------

        return ProductVariantInventoryResponse(
            type="success",
            message="Product variant inventory updated successfully",
            data=result,
            reason=None,
            error=None,
        )

    except HTTPException as exc:
        return ProductVariantInventoryResponse(
            type="failed",
            message="Inventory update failed",
            data=None,
            reason=str(exc.detail),
            error=None,
        )

    except Exception:
        return ProductVariantInventoryResponse(
            type="failed",
            message="Inventory update failed",
            data=None,
            reason=None,
            error="Internal server error",
        )


# =========================================================
# GET PRODUCT BY ID
#
# IMPORTANT:
# This dynamic route must remain AFTER:
#
# /search
# /low-stock
# /barcode/{barcode}
# /variant/{variant_id}
# /variants/{variant_id}/inventory
# =========================================================

@router.get(
    "/{product_id}",
    response_model=ProductResponse,
)
async def get_product_by_id(
    product_id: UUID,
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):

    tenant_id = current_user["tenant_id"]

    # 1. Authoritative generation check against PostgreSQL
    try:
        gen = await cache_service.get_product_cache_generation(tenant_id, db=db)
        cache_key = make_tenant_key(tenant_id, "products", "detail", f"v{gen}", str(product_id))

        cached = await cache_service.get_json(cache_key)
        if cached is not None and isinstance(cached, dict):
            try:
                rehydrated = await rehydrate_products_with_live_variants(db, tenant_id, [cached])
                if rehydrated:
                    return rehydrated[0]
                # Product was deactivated or deleted in PostgreSQL
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Product not found",
                )
            except HTTPException:
                raise
            except Exception as exc:
                logger.warning(
                    f"Product detail cache rehydration failed: {exc}. Falling back to live PostgreSQL."
                )
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning(
            f"Authoritative cache generation check failed for detail: {exc}. Bypassing unverified cache to live DB."
        )

    # 2. Authoritative PostgreSQL fetch
    product = await product_service.get_product_by_id(
        db=db,
        tenant_id=tenant_id,
        product_id=product_id,
    )

    try:
        gen = await cache_service.get_product_cache_generation(tenant_id, db=db)
        cache_key = make_tenant_key(tenant_id, "products", "detail", f"v{gen}", str(product_id))
        serialized = ProductResponse.model_validate(product).model_dump()
        await cache_service.set_json(cache_key, serialized, ttl_seconds=300)
    except Exception as exc:
        logger.debug(f"Product detail response cache population skipped: {exc}")

    return product


# =========================================================
# DELETE / DEACTIVATE PRODUCT
# =========================================================

@router.delete(
    "/{product_id}",
)
async def delete_product(
    product_id: UUID,
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(require_roles(["OWNER"])),
):
    """
    Soft-delete / deactivate a product.
    Only OWNER can delete products.
    """
    res = await product_service.deactivate_product(
        db=db,
        tenant_id=current_user["tenant_id"],
        user_id=current_user["user_id"],
        product_id=product_id,
    )
    await cache_service.invalidate_product_detail(
        tenant_id=current_user["tenant_id"],
        product_id=product_id,
        db=db,
    )
    return res

