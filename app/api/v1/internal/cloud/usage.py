from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status

from app.core.database import AsyncPGSession, get_db
from app.api.v1.internal.cloud.auth import verify_cloud_service_token
from app.api.v1.internal.cloud.schemas import CloudShopUsageResponse

router = APIRouter(
    prefix="/shops/{tenant_id}/usage",
    tags=["Cloud Internal - Shop Usage"],
    dependencies=[Depends(verify_cloud_service_token)],
)


@router.get("", response_model=CloudShopUsageResponse)
async def get_shop_usage(
    tenant_id: UUID,
    db: AsyncPGSession = Depends(get_db),
):
    """
    Get operational usage statistics for a shop derived from actual persisted records.
    """
    exists = await db.fetchval("SELECT id FROM tenants WHERE id = $1", tenant_id)
    if not exists:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )

    total_bills = int(
        await db.fetchval("SELECT COUNT(id) FROM bills WHERE tenant_id = $1", tenant_id) or 0
    )
    total_products = int(
        await db.fetchval("SELECT COUNT(id) FROM products WHERE tenant_id = $1", tenant_id) or 0
    )
    total_users = int(
        await db.fetchval("SELECT COUNT(id) FROM users WHERE tenant_id = $1", tenant_id) or 0
    )
    total_customers = int(
        await db.fetchval("SELECT COUNT(id) FROM customers WHERE tenant_id = $1", tenant_id) or 0
    )
    total_audit_events = int(
        await db.fetchval("SELECT COUNT(id) FROM audit_logs WHERE tenant_id = $1", tenant_id) or 0
    )
    active_days_count = int(
        await db.fetchval(
            "SELECT COUNT(DISTINCT date_trunc('day', created_at)) FROM bills WHERE tenant_id = $1",
            tenant_id,
        )
        or 0
    )
    sub_plan = await db.fetchval(
        "SELECT plan FROM subscriptions WHERE tenant_id = $1",
        tenant_id,
    )

    return CloudShopUsageResponse(
        tenant_id=tenant_id,
        total_bills=total_bills,
        total_products=total_products,
        total_users=total_users,
        total_customers=total_customers,
        total_audit_events=total_audit_events,
        active_days_count=active_days_count,
        subscription_plan=sub_plan,
        calculated_at=datetime.now(timezone.utc),
    )
