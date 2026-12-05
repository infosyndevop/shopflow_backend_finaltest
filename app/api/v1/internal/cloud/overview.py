from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, Request

from app.core.bindings import get_env_from_request
from app.core.database import AsyncPGSession, get_db, open_db_session
from app.api.v1.internal.cloud.auth import verify_cloud_service_token
from app.api.v1.internal.cloud.schemas import (
    BillsOverviewMetrics,
    OverallDashboardMetrics,
    SubscriptionOverviewMetrics,
    SystemHealthResponse,
)

router = APIRouter(
    prefix="/overview",
    tags=["Cloud Internal - Overview"],
    dependencies=[Depends(verify_cloud_service_token)],
)


@router.get("", response_model=OverallDashboardMetrics)
async def get_overall_dashboard(
    db: AsyncPGSession = Depends(get_db),
):
    """
    Get aggregate platform KPIs across all shops for CRYVEX Cloud dashboard.
    Uses efficient SQL aggregate queries.
    """
    now_utc = datetime.now(timezone.utc)
    today_start = now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
    month_start = today_start.replace(day=1)

    total_shops = int(await db.fetchval("SELECT COUNT(id) FROM tenants") or 0)
    active_shops = int(
        await db.fetchval("SELECT COUNT(id) FROM tenants WHERE status = 'ACTIVE'") or 0
    )
    trial_shops = int(
        await db.fetchval(
            "SELECT COUNT(DISTINCT tenant_id) FROM subscriptions WHERE UPPER(plan) = 'TRIAL'"
        )
        or 0
    )
    suspended_shops = int(
        await db.fetchval("SELECT COUNT(id) FROM tenants WHERE status = 'SUSPENDED'") or 0
    )
    expired_shops = int(
        await db.fetchval("SELECT COUNT(id) FROM tenants WHERE status = 'EXPIRED'") or 0
    )
    new_shops_this_month = int(
        await db.fetchval(
            "SELECT COUNT(id) FROM tenants WHERE created_at >= $1", month_start
        )
        or 0
    )
    active_users = int(
        await db.fetchval("SELECT COUNT(id) FROM users WHERE status = 'ACTIVE'") or 0
    )
    bills_generated_today = int(
        await db.fetchval(
            "SELECT COUNT(id) FROM bills WHERE created_at >= $1", today_start
        )
        or 0
    )
    monthly_revenue = await db.fetchval(
        """
        SELECT COALESCE(SUM(amount), 0.00)
        FROM payments
        WHERE status = 'COMPLETED' AND created_at >= $1
        """,
        month_start,
    ) or Decimal("0.00")

    return OverallDashboardMetrics(
        total_shops=total_shops,
        active_shops=active_shops,
        trial_shops=trial_shops,
        suspended_shops=suspended_shops,
        expired_shops=expired_shops,
        new_shops_this_month=new_shops_this_month,
        active_users=active_users,
        bills_generated_today=bills_generated_today,
        monthly_revenue=monthly_revenue,
    )


@router.get("/health", response_model=SystemHealthResponse)
async def get_overview_health(request: Request):
    """
    Check API and database connectivity for CRYVEX Cloud monitoring.
    Never exposes internal secrets or connection strings.
    """
    now = datetime.now(timezone.utc)
    try:
        async with open_db_session(env=get_env_from_request(request)) as db:
            val = await db.fetchval("SELECT 1")
            db_ok = val == 1

        status_val: Literal["ok", "degraded"] = "ok" if db_ok else "degraded"
        return SystemHealthResponse(
            status=status_val,
            database_connected=db_ok,
            service="shopflow-api-internal-cloud",
            timestamp=now,
        )
    except Exception:
        return SystemHealthResponse(
            status="error",
            database_connected=False,
            service="shopflow-api-internal-cloud",
            timestamp=now,
        )


@router.get("/subscriptions", response_model=SubscriptionOverviewMetrics)
async def get_overview_subscriptions(
    db: AsyncPGSession = Depends(get_db),
):
    """
    Overview of subscription plans, statuses, and upcoming expirations.
    """
    now_utc = datetime.now(timezone.utc)
    in_7_days = now_utc + timedelta(days=7)

    total_subscriptions = int(
        await db.fetchval("SELECT COUNT(id) FROM subscriptions") or 0
    )

    plan_rows = await db.fetch(
        "SELECT plan, COUNT(id) AS cnt FROM subscriptions GROUP BY plan"
    )
    by_plan = {row["plan"]: int(row["cnt"]) for row in plan_rows}

    status_rows = await db.fetch(
        "SELECT status, COUNT(id) AS cnt FROM subscriptions GROUP BY status"
    )
    by_status = {row["status"]: int(row["cnt"]) for row in status_rows}

    expiring_soon_count = int(
        await db.fetchval(
            """
            SELECT COUNT(id)
            FROM subscriptions
            WHERE end_date IS NOT NULL
              AND end_date >= $1
              AND end_date <= $2
              AND status = 'ACTIVE'
            """,
            now_utc,
            in_7_days,
        )
        or 0
    )

    return SubscriptionOverviewMetrics(
        total_subscriptions=total_subscriptions,
        by_plan=by_plan,
        by_status=by_status,
        expiring_soon_count=expiring_soon_count,
    )


@router.get("/bills", response_model=BillsOverviewMetrics)
async def get_overview_bills(
    db: AsyncPGSession = Depends(get_db),
):
    """
    Overview of billing metrics across the platform.
    """
    now_utc = datetime.now(timezone.utc)
    today_start = now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
    month_start = today_start.replace(day=1)

    total_bills = int(await db.fetchval("SELECT COUNT(id) FROM bills") or 0)
    bills_today = int(
        await db.fetchval("SELECT COUNT(id) FROM bills WHERE created_at >= $1", today_start)
        or 0
    )
    bills_this_month = int(
        await db.fetchval("SELECT COUNT(id) FROM bills WHERE created_at >= $1", month_start)
        or 0
    )
    total_billed = await db.fetchval(
        "SELECT COALESCE(SUM(total_amount), 0.00) FROM bills WHERE status != 'CANCELLED'"
    ) or Decimal("0.00")
    total_collected = await db.fetchval(
        "SELECT COALESCE(SUM(amount), 0.00) FROM payments WHERE status = 'COMPLETED'"
    ) or Decimal("0.00")

    status_rows = await db.fetch(
        "SELECT status, COUNT(id) AS cnt FROM bills GROUP BY status"
    )
    by_status = {row["status"]: int(row["cnt"]) for row in status_rows}

    return BillsOverviewMetrics(
        total_bills_all_time=total_bills,
        bills_today=bills_today,
        bills_this_month=bills_this_month,
        total_billed_amount=total_billed,
        total_collected_revenue=total_collected,
        by_status=by_status,
    )
