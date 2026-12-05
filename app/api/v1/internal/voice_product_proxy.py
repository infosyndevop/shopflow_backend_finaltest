
from decimal import Decimal
from uuid import UUID

import httpx

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from app.core.bindings import get_runtime_setting
from app.core.config import settings
from app.core.database import AsyncPGSession, get_db, to_row_model
from app.core.dependencies import get_current_user


router = APIRouter(
    prefix="/voice",
    tags=["Voice Product Intelligence"],
)


# ============================================================
# REQUEST SCHEMAS
# ============================================================

class ProductInterpretRequest(BaseModel):
    query: str = Field(
        min_length=1,
        max_length=300,
    )

    language_hint: str = Field(
        default="en",
        min_length=2,
        max_length=20,
    )


class ConfirmProductRequest(BaseModel):
    variant_id: UUID

    quantity: Decimal = Field(
        gt=0,
        le=100000,
    )


# ============================================================
# HELPERS
# ============================================================

def decimal_to_float(value):
    if value is None:
        return None

    return float(value)


def get_voice_ai_configuration():
    base_url = (
        settings.VOICE_AI_BASE_URL or ""
    ).rstrip("/")

    service_key = (
        settings.VOICE_AI_PRODUCT_INTELLIGENCE_SERVICE_KEY
    )

    if not base_url or not service_key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Voice AI Product Intelligence is not configured",
        )

    return base_url, service_key


# ============================================================
# 1. INTERPRET PRODUCT QUERY
# ============================================================

@router.post("/interpret")
async def interpret_product_query(
    payload: ProductInterpretRequest,
    current_user: dict = Depends(get_current_user),
):
    """
    Sends an employee's product query to Voice AI.

    Tenant identity is obtained from the authenticated JWT.

    This endpoint does not:
    - Create bills
    - Change stock
    - Change product prices
    - Change GST
    - Process payments
    """

    base_url, service_key = get_voice_ai_configuration()

    tenant_id = str(current_user["tenant_id"])

    target_url = (
        f"{base_url}/api/v1/voice/interpret"
    )

    request_data = {
        "query": payload.query.strip(),
        "language_hint": payload.language_hint,
    }

    try:
        timeout = httpx.Timeout(
            30.0,
            connect=5.0,
        )

        async with httpx.AsyncClient(
            timeout=timeout
        ) as client:

            upstream = await client.post(
                target_url,
                json=request_data,
                headers={
                    "X-Tenant-ID": tenant_id,
                    "X-Service-Key": service_key,
                },
            )

    except httpx.TimeoutException:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Voice AI request timed out",
        )

    except httpx.RequestError:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not connect to Voice AI",
        )

    try:
        response_data = upstream.json()

    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Voice AI returned an invalid response",
        )

    if upstream.status_code >= 400:

        detail = (
            response_data.get("detail")
            if isinstance(response_data, dict)
            else None
        )

        raise HTTPException(
            status_code=upstream.status_code,
            detail=detail or "Voice AI product interpretation failed",
        )

    return response_data


# ============================================================
# 2. CONFIRM SELECTED PRODUCT VARIANT
# ============================================================

@router.post("/confirm-product")
async def confirm_voice_product(
    payload: ConfirmProductRequest,
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    tenant_id = current_user["tenant_id"]

    row = await db.fetchrow(
        """
        SELECT
            pv.*,
            p.id AS p_id,
            p.name AS p_name
        FROM product_variants pv
        JOIN products p ON p.id = pv.product_id
        WHERE pv.id = $1
          AND pv.tenant_id = $2
          AND pv.status = 'ACTIVE'
          AND p.tenant_id = $2
          AND p.status = 'ACTIVE'
        LIMIT 1
        """,
        payload.variant_id,
        tenant_id,
    )

    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Product variant not found or inactive",
        )

    variant = to_row_model(row)
    package_quantity = decimal_to_float(variant.package_quantity)
    package_size = f"{variant.package_quantity}{variant.unit}"

    return {
        "success": True,
        "message": "Product confirmed successfully",
        "billing_action": "none",
        "data": {
            "product_id": str(row["p_id"]),
            "variant_id": str(variant.id),
            "tenant_id": str(variant.tenant_id),
            "id": str(variant.id),
            "name": row["p_name"],
            "product_name": row["p_name"],
            "sku": variant.sku,
            "barcode": variant.barcode,
            "package_quantity": package_quantity,
            "package_size": package_size,
            "unit": variant.unit,
            "selling_price": decimal_to_float(variant.selling_price),
            "offer_price": decimal_to_float(variant.offer_price),
            "tax_rate": decimal_to_float(variant.tax_rate),
            "stock_quantity": decimal_to_float(variant.stock_quantity),
            "quantity": decimal_to_float(payload.quantity),
        },
    }
