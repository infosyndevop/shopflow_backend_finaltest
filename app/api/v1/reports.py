from fastapi import APIRouter, Depends, Query
from app.core.database import AsyncPGSession, get_db
from app.core.dependencies import get_current_user
from app.core.cache import cache_service
from app.core.redis import make_tenant_key
from app.schemas.reports import ReportResponse
from app.schemas.daily_transactions import DailyTransactionsReportResponse
from app.services.report_service import report_service
from app.services.daily_transactions_service import daily_transactions_service

router = APIRouter(
    prefix="/reports",
    tags=["Reports"],
)


# ============================================================
# DAILY TRANSACTION REPORTING
# ============================================================

@router.get(
    "/daily-transactions",
    response_model=DailyTransactionsReportResponse,
    summary="Daily Transaction Reporting: complete daily financial summary, bills, payments, and Kadan transactions.",
)
async def get_daily_transactions(
    date: str = Query(
        ...,
        description="Date in YYYY-MM-DD format (Asia/Kolkata)",
        pattern=r"^\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])$",
        examples=["2026-11-21"],
    ),
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """
    Retrieve complete daily transaction report:
    - Tenant isolation enforced strictly from authenticated user credentials.
    - Day boundaries evaluated in Asia/Kolkata timezone, converted to UTC.
    - Single-batch database execution with O(1) query complexity (zero N+1 loops).
    """
    tenant_id = current_user["tenant_id"]

    return await daily_transactions_service.get_daily_transactions_report(
        db=db,
        tenant_id=tenant_id,
        date_str=date,
    )


@router.get(
    "/monthly",
    response_model=ReportResponse,
)
async def get_monthly_report(
    month: str = Query(..., description="Month in YYYY-MM format"),
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """
    Get a complete monthly report for the specified month (YYYY-MM).
    """
    tenant_id = current_user["tenant_id"]
    cache_key = make_tenant_key(tenant_id, "reports", "monthly", month)

    cached = await cache_service.get_json(cache_key)
    if cached is not None:
        return ReportResponse.model_validate(cached)

    report = await report_service.get_monthly_report(
        db=db,
        tenant_id=tenant_id,
        month_str=month,
    )
    await cache_service.set_json(cache_key, report, ttl_seconds=120)
    return report


@router.get(
    "/weekly",
    response_model=ReportResponse,
)
async def get_weekly_report(
    week_start: str = Query(..., description="Date in YYYY-MM-DD format (will be normalized to Monday)"),
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """
    Get a complete weekly report starting from the specified date (normalized to Monday).
    """
    tenant_id = current_user["tenant_id"]
    cache_key = make_tenant_key(tenant_id, "reports", "weekly", week_start)

    cached = await cache_service.get_json(cache_key)
    if cached is not None:
        return ReportResponse.model_validate(cached)

    report = await report_service.get_weekly_report(
        db=db,
        tenant_id=tenant_id,
        week_start_str=week_start,
    )
    await cache_service.set_json(cache_key, report, ttl_seconds=120)
    return report


# ============================================================
# MOST-SOLD PRODUCT — MONTHLY
# ============================================================

@router.get(
    "/most-sold-product",
)
async def get_most_sold_product(
    month: str = Query(
        ...,
        description="Month in YYYY-MM format",
        examples=["2026-09"],
    ),
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """
    Return the product variant that sold the highest quantity during the
    selected month.

    Ranking is based on SUM(bill_items.quantity).
    Only COMPLETED bills are included.
    tenant_id is derived from the authenticated user — never from query params.
    """
    # tenant_id comes exclusively from the verified JWT — never from query params.
    tenant_id = current_user["tenant_id"]
    cache_key = make_tenant_key(tenant_id, "reports", "most-sold", month)

    cached = await cache_service.get_json(cache_key)
    if cached is not None:
        return cached

    res = await report_service.get_most_sold_product(
        db=db,
        tenant_id=tenant_id,
        month_str=month,
    )
    await cache_service.set_json(cache_key, res, ttl_seconds=120)
    return res


# ============================================================
# MOST-SOLD PRODUCT — LAST 3 MONTHS
# ============================================================

@router.get(
    "/most-sold-products/last-3-months",
)
async def get_last_3_months_most_sold(
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """
    Return a month-by-month analysis of the top-selling variant for each of
    the last 3 calendar months (Asia/Kolkata), plus the single overall
    top-selling variant across the full 3-month window.

    The 3-month window is calculated automatically from server time in IST.
    tenant_id is derived from the authenticated user — never from query params.
    """
    # tenant_id comes exclusively from the verified JWT — never from query params.
    tenant_id = current_user["tenant_id"]
    cache_key = make_tenant_key(tenant_id, "reports", "most-sold-last-3-months")

    cached = await cache_service.get_json(cache_key)
    if cached is not None:
        return cached

    res = await report_service.get_last_3_months_most_sold(
        db=db,
        tenant_id=tenant_id,
    )
    await cache_service.set_json(cache_key, res, ttl_seconds=120)
    return res
