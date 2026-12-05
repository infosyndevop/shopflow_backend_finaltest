import time
from uuid import UUID
from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from app.core.database import AsyncPGSession, get_db
from app.core.dependencies import get_current_user
from app.core.profiler import BillingHttpRequestProfiler
from app.schemas.unified_billing import (
    UnifiedBillCreate,
    UnifiedBillListResponse,
    UnifiedBillResponse,
    UnifiedBillResponseData,
)
from app.services.unified_billing_service import unified_billing_service

router = APIRouter(
    prefix="/unified-billing",
    tags=["Unified Billing"],
)


@router.post(
    "/bills",
    response_model=UnifiedBillResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a unified bill containing both packaged and loose-weight (vegetable) products.",
)
async def create_unified_bill(
    data: UnifiedBillCreate,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    x_idempotency_key: str | None = Header(default=None, alias="X-Idempotency-Key"),
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """
    Unified Billing Endpoint:
    Combines packaged and loose-weight (vegetable) products into exactly ONE bill
    with ONE bill ID, ONE bill number, atomic stock deduction, and single payment flow.
    """
    tenant_id = current_user["tenant_id"]
    user_id = current_user["user_id"]
    active_key = (idempotency_key or x_idempotency_key or "").strip()

    req_profiler = BillingHttpRequestProfiler("POST /api/v1/unified-billing/bills", tenant_id)

    t_service_start = time.perf_counter()
    result = await unified_billing_service.create_unified_bill(
        db=db,
        tenant_id=tenant_id,
        user_id=user_id,
        data=data,
        idempotency_key=active_key if active_key else None,
    )
    service_ms = (time.perf_counter() - t_service_start) * 1000.0
    req_profiler.record_service_execution(service_ms, result.get("perf_metrics"))

    if result.get("idempotent_replay"):
        replayed_dict = result["response_data"]
        req_profiler.finish_http(log_result=True)
        return UnifiedBillResponse(
            type="success",
            message="Bill created successfully",
            data=UnifiedBillResponseData.model_validate(replayed_dict),
        )

    t_resp_start = time.perf_counter()
    resp = UnifiedBillResponse(
        type="success",
        message="Unified bill created successfully",
        data=result["response_data"],
    )
    req_profiler.record_response_construction((time.perf_counter() - t_resp_start) * 1000.0)
    req_profiler.finish_http(log_result=True)
    return resp


@router.get(
    "/bills",
    response_model=UnifiedBillListResponse,
    summary="List unified bills for the authenticated tenant with pagination.",
)
async def get_unified_bills(
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    tenant_id = current_user["tenant_id"]
    bills, total = await unified_billing_service.get_unified_bills(
        db=db,
        tenant_id=tenant_id,
        limit=limit,
        offset=offset,
    )

    page = (offset // limit) + 1 if limit > 0 else 1

    return UnifiedBillListResponse(
        type="success",
        data=bills,
        total=total,
        page=page,
        page_size=limit,
    )


@router.get(
    "/bills/{bill_id}",
    response_model=UnifiedBillResponse,
    summary="Get single unified bill by ID.",
)
async def get_unified_bill_by_id(
    bill_id: UUID,
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    tenant_id = current_user["tenant_id"]
    bill = await unified_billing_service.get_unified_bill_by_id(
        db=db,
        tenant_id=tenant_id,
        bill_id=bill_id,
    )

    if bill is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Bill not found",
        )

    return UnifiedBillResponse(
        type="success",
        message="Bill retrieved successfully",
        data=bill,
    )
