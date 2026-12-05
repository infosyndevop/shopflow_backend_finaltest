from decimal import Decimal
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    status,
)
from app.core.database import AsyncPGSession, get_db
from app.core.dependencies import get_current_user, require_roles
from app.core.cache import cache_service
from app.core.redis import make_tenant_key

from app.schemas.bill import (
    BillCreate,
    BillCreateResponse,
    BillCreateResponseData,
    BillResponse,
    DateSummaryResponse,
    BillDeleteResponse,
    BillCancelByNumberResponse,
)

from app.services.billing_service import billing_service
from app.repositories.bill_repository import bill_repository
from app.core.profiler import BillingHttpRequestProfiler
import time


router = APIRouter(
    prefix="/bills",
    tags=["Billing"],
)


# ============================================================
# CREATE BILL
# ============================================================

@router.post(
    "",
    response_model=BillCreateResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_bill(
    data: BillCreate,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    x_idempotency_key: str | None = Header(default=None, alias="X-Idempotency-Key"),
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    tenant_id = current_user["tenant_id"]
    user_id = current_user["user_id"]
    active_key = (idempotency_key or x_idempotency_key or "").strip()

    req_profiler = BillingHttpRequestProfiler("POST /api/v1/bills", tenant_id)

    t_service_start = time.perf_counter()
    result = await billing_service.create_bill(
        db=db,
        tenant_id=tenant_id,
        user_id=user_id,
        data=data,
        idempotency_key=active_key if active_key else None,
    )
    service_ms = (time.perf_counter() - t_service_start) * 1000.0
    req_profiler.record_service_execution(service_ms, result.get("perf_metrics"))

    # Check if replayed from PostgreSQL authoritative idempotency store
    if result.get("idempotent_replay"):
        replayed_data = result["response_data"]
        req_profiler.finish_http(log_result=True)
        return BillCreateResponse(
            type="success",
            message="Bill created successfully",
            data=BillCreateResponseData.model_validate(replayed_data),
        )

    t_resp_start = time.perf_counter()
    bill = result["bill"]
    kadan = result.get("kadan")

    kadan_amount = (
        kadan.get("kadan_amount", Decimal("0.00"))
        if kadan
        else Decimal("0.00")
    )

    response = BillCreateResponse(
        type="success",
        message="Bill created successfully",
        data=BillCreateResponseData(
            bill_id=bill.id,
            bill_number=bill.bill_number,
            subtotal=bill.subtotal,
            discount_amount=bill.discount_amount,
            tax_amount=bill.tax_amount,
            total_amount=bill.total_amount,
            paid_amount=data.paid_amount,
            kadan_amount=kadan_amount,
            payment_method=data.payment_method,
            created_at=bill.created_at,
        ),
    )
    req_profiler.record_response_construction((time.perf_counter() - t_resp_start) * 1000.0)

    bill_date = (
        bill.created_at.strftime("%Y-%m-%d")
        if hasattr(bill.created_at, "strftime")
        else str(bill.created_at)[:10]
    )
    bill_month = (
        bill.created_at.strftime("%Y-%m")
        if hasattr(bill.created_at, "strftime")
        else str(bill.created_at)[:7]
    )
    customer_id = getattr(bill, "customer_id", None)

    t_redis_start = time.perf_counter()
    try:
        await cache_service.invalidate_after_billing(
            tenant_id=tenant_id,
            target_date=bill_date,
            target_month=bill_month,
            customer_id=customer_id,
        )
    except Exception as cache_exc:
        import logging
        logging.getLogger(__name__).warning(f"Billing cache invalidation warning: {cache_exc}")
    req_profiler.record_redis_invalidation((time.perf_counter() - t_redis_start) * 1000.0)

    req_profiler.finish_http(log_result=True)
    return response


# ============================================================
# GET ALL BILLS
# ============================================================

@router.get("")
async def get_bills(
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    tenant_id = current_user["tenant_id"]

    bills = await bill_repository.get_bills(
        db=db,
        tenant_id=tenant_id,
        limit=limit,
        offset=offset,
    )

    return {
        "type": "success",
        "message": "Bills fetched successfully",
        "data": bills,
    }


# ============================================================
# DATE SUMMARY
# ============================================================

@router.get(
    "/date-summary",
    response_model=DateSummaryResponse,
)
async def get_date_summary(
    date: str = Query(
        ...,
        description="Date in YYYY-MM-DD format",
    ),
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    tenant_id = current_user["tenant_id"]
    cache_key = make_tenant_key(tenant_id, "dashboard", "date-summary", date)

    cached = await cache_service.get_json(cache_key)
    if cached is not None:
        return DateSummaryResponse.model_validate(cached)

    summary = await billing_service.get_date_summary(
        db=db,
        tenant_id=tenant_id,
        target_date_str=date,
    )
    await cache_service.set_json(cache_key, summary, ttl_seconds=30)
    return summary


# ============================================================
# BUILD BILL DETAIL RESPONSE WITH KADAN
# ============================================================

async def _build_bill_detail_response(
    db: AsyncPGSession,
    tenant_id: UUID,
    bill,
) -> BillResponse:
    """
    Build a bill response and attach the CREDIT transaction
    associated with this bill, if one exists.

    Historical bill Kadan and current customer outstanding
    are deliberately returned as separate values.
    """

    response = BillResponse.model_validate(bill)

    transaction = (
        await bill_repository.get_kadan_details_for_bill(
            db=db,
            tenant_id=tenant_id,
            bill_id=bill.id,
        )
    )

    # No Kadan CREDIT transaction was created for this bill.
    if transaction is None:
        response.kadan = None
        return response

    # Calculate actual completed payments for this bill.
    paid_amount = sum(
        (
            Decimal(str(payment.amount))
            for payment in (bill.payments or [])
            if (payment.status or "").upper() == "COMPLETED"
        ),
        Decimal("0.00"),
    )

    account = transaction.kadan_account

    current_outstanding = (
        Decimal(str(account.outstanding_amount))
        if account is not None
        and account.outstanding_amount is not None
        else Decimal("0.00")
    )

    response.kadan = {
        "paid_amount": paid_amount,
        # Historical amount added by this bill.
        "kadan_amount": Decimal(str(transaction.amount)),
        # Existing field: now represents current account balance.
        "outstanding_amount": current_outstanding,
        "transaction_id": transaction.id,
        "account_id": transaction.kadan_account_id,
        "transaction_type": transaction.transaction_type,
        "balance_after_transaction": transaction.balance_after,
        "notes": transaction.notes,
        "created_at": transaction.created_at,
    }

    return response


# ============================================================
# GET BILL BY NUMBER
# ============================================================

@router.get(
    "/number/{bill_number}",
    response_model=BillResponse,
)
async def get_bill_by_number(
    bill_number: str,
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    tenant_id = current_user["tenant_id"]

    bill = await bill_repository.get_bill_by_number(
        db=db,
        tenant_id=tenant_id,
        bill_number=bill_number,
    )

    if bill is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Bill not found",
        )

    return await _build_bill_detail_response(
        db=db,
        tenant_id=tenant_id,
        bill=bill,
    )


# ============================================================
# CANCEL BILL BY BILL NUMBER
# ============================================================

@router.delete(
    "/number/{bill_number}",
    response_model=BillCancelByNumberResponse,
    status_code=status.HTTP_200_OK,
)
async def cancel_bill_by_number(
    bill_number: str,
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(
        require_roles(["OWNER", "MANAGER","EMPLOYEE"])
    ),
):
    """
    Cancel a bill by its human-readable bill number (e.g. BILL-000025).

    - Looks up the bill using bill_number AND the authenticated shop's
      tenant_id, so one shop can never cancel another shop's bill.
    - Restores all stock (product variants and loose products).
    - Reverses any Kadan credit transaction.
    - Cancels associated payment records.
    - Stamps cancelled_by and cancelled_at on the bill row.
    - Returns HTTP 404 if the bill does not exist in this shop.
    - Returns HTTP 409 if the bill is already cancelled.
    - The entire operation is atomic; any failure rolls back.
    """
    tenant_id = current_user["tenant_id"]
    user_id = current_user["user_id"]

    res = await billing_service.cancel_bill_by_number(
        db=db,
        tenant_id=tenant_id,
        user_id=user_id,
        bill_number=bill_number,
    )
    customer_id = res.get("customer_id")
    bill_date = res.get("bill_date")
    bill_month = res.get("bill_month")

    try:
        await cache_service.invalidate_after_billing(
            tenant_id=tenant_id,
            target_date=bill_date,
            target_month=bill_month,
            customer_id=customer_id,
        )
    except Exception as cache_exc:
        import logging
        logging.getLogger(__name__).warning(f"Billing cache invalidation warning: {cache_exc}")
    return res

# ============================================================
# GET BILL BY ID
# ============================================================

@router.get(
    "/{bill_id}",
    response_model=BillResponse,
)
async def get_bill(
    bill_id: UUID,
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    tenant_id = current_user["tenant_id"]

    bill = await bill_repository.get_bill_by_id(
        db=db,
        tenant_id=tenant_id,
        bill_id=bill_id,
    )

    if bill is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Bill not found",
        )

    return await _build_bill_detail_response(
        db=db,
        tenant_id=tenant_id,
        bill=bill,
    )


# ============================================================
# DELETE BILL (SAFE CANCELLATION + STOCK RESTORATION)
# ============================================================

@router.delete(
    "/{bill_id}",
    response_model=BillDeleteResponse,
    status_code=status.HTTP_200_OK,
)
async def delete_bill(
    bill_id: UUID,
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(
        require_roles(["OWNER", "MANAGER","EMPLOYEE"])
    ),
):
    tenant_id = current_user["tenant_id"]
    user_id = current_user["user_id"]

    res = await billing_service.delete_bill(
        db=db,
        tenant_id=tenant_id,
        user_id=user_id,
        bill_id=bill_id,
    )
    res_data = res.get("data", {}) if isinstance(res, dict) else {}
    customer_id = res_data.get("customer_id")
    bill_date = res_data.get("bill_date")
    bill_month = res_data.get("bill_month")

    try:
        await cache_service.invalidate_after_billing(
            tenant_id=tenant_id,
            target_date=bill_date,
            target_month=bill_month,
            customer_id=customer_id,
        )
    except Exception as cache_exc:
        import logging
        logging.getLogger(__name__).warning(f"Billing cache invalidation warning: {cache_exc}")
    return res
