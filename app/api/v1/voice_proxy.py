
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

    # Passed through to Voice AI V4. Existing frontend requests
    # remain compatible because this field has a default.
    top_k: int = Field(
        default=5,
        ge=1,
        le=20,
    )


class EmployeeFeedbackRequest(BaseModel):
    interpretation_id: str = Field(
        min_length=1,
        max_length=128,
    )
    selected_product_id: str = Field(
        min_length=1,
        max_length=128,
    )
    selected_variant_id: str = Field(
        min_length=1,
        max_length=128,
    )
    selection_type: str = Field(
        default="suggestion_selection",
        min_length=1,
        max_length=50,
    )


class ConfirmProductRequest(BaseModel):
    variant_id: UUID

    quantity: Decimal = Field(
        gt=0,
        le=100000,
    )


# ============================================================
# CONFIGURATION
# ============================================================

def get_voice_ai_configuration():

    base_url = (
        str(get_runtime_setting("VOICE_AI_BASE_URL", default=settings.VOICE_AI_BASE_URL) or "")
    ).rstrip("/")

    service_key = (
        get_runtime_setting(
            "VOICE_AI_PRODUCT_INTELLIGENCE_SERVICE_KEY",
            default=settings.VOICE_AI_PRODUCT_INTELLIGENCE_SERVICE_KEY,
        )
    )

    if not base_url or not service_key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Voice AI Product Intelligence is not configured",
        )

    return base_url, service_key


# ============================================================
# 1. PRODUCT QUERY INTERPRETATION
# ============================================================

@router.post("/interpret")
async def interpret_product_query(
    payload: ProductInterpretRequest,
    current_user: dict = Depends(get_current_user),
):

    """
    Sends employee query to Voice AI.

    Tenant ID comes from authenticated ShopFlow JWT.

    No billing or stock modification happens here.
    """

    base_url, service_key = get_voice_ai_configuration()

    tenant_id = str(current_user["tenant_id"])

    # The deployed Voice AI V4 application exposes this exact route.
    # Keep ShopFlow's public /api/v1/voice/interpret route unchanged.
    target_url = (
        f"{base_url}/api/v4/products/interpret"
    )

    request_data = {
        "query": payload.query.strip(),
        "top_k": payload.top_k,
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
                    "X-Employee-ID": str(current_user["user_id"]),
                    "X-Service-Key": service_key,
                },
            )

    except httpx.TimeoutException:

        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Voice AI service timed out",
        )

    except httpx.RequestError:

        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not connect to Voice AI service",
        )

    try:
        response_data = upstream.json()

    except ValueError:

        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Invalid response received from Voice AI",
        )

    if upstream.status_code >= 400:

        detail = (
            response_data.get("detail")
            if isinstance(response_data, dict)
            else None
        )

        raise HTTPException(
            status_code=upstream.status_code,
            detail=detail or "Voice AI interpretation failed",
        )

    return response_data


# ============================================================
# 2. RECORD EMPLOYEE PRODUCT SELECTION FOR VOICE AI LEARNING
# ============================================================

@router.post("/feedback")
async def submit_voice_feedback(
    payload: EmployeeFeedbackRequest,
    current_user: dict = Depends(get_current_user),
):
    """
    Forward an authenticated employee's confirmed selection to
    Voice AI V4. Tenant and employee identities are taken only
    from the verified ShopFlow JWT, never from the request body.

    This endpoint queues learning feedback only. It does not
    create bills or change product, price, tax, stock or payment data.
    """

    base_url, service_key = get_voice_ai_configuration()

    tenant_id = str(current_user["tenant_id"])
    employee_id = str(current_user["user_id"])

    target_url = f"{base_url}/api/v4/learning/feedback"

    request_data = payload.model_dump()

    try:
        timeout = httpx.Timeout(30.0, connect=5.0)

        async with httpx.AsyncClient(timeout=timeout) as client:
            upstream = await client.post(
                target_url,
                json=request_data,
                headers={
                    "X-Tenant-ID": tenant_id,
                    "X-Employee-ID": employee_id,
                    "X-Service-Key": service_key,
                },
            )

    except httpx.TimeoutException:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Voice AI feedback request timed out",
        )

    except httpx.RequestError:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not connect to Voice AI feedback service",
        )

    try:
        response_data = upstream.json()
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Voice AI returned an invalid feedback response",
        )

    if upstream.status_code >= 400:
        detail = (
            response_data.get("detail")
            if isinstance(response_data, dict)
            else None
        )
        raise HTTPException(
            status_code=upstream.status_code,
            detail=detail or "Voice AI feedback submission failed",
        )

    return response_data


# ============================================================
# 3. CONFIRM PRODUCT VARIANT
# ============================================================

@router.post("/confirm-product")
async def confirm_voice_product(
    payload: ConfirmProductRequest,
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """
    Confirms the selected variant against live ShopFlow data.
    Does not create bills or modify stock.
    """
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
            "package_quantity": float(variant.package_quantity),
            "package_size": package_size,
            "unit": variant.unit,
            "selling_price": float(variant.selling_price),
            "offer_price": (
                float(variant.offer_price)
                if variant.offer_price is not None
                else None
            ),
            "tax_rate": float(variant.tax_rate),
            "stock_quantity": float(variant.stock_quantity),
            "quantity": float(payload.quantity),
        },
    }
