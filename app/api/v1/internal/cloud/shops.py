from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.core.database import AsyncPGSession, get_db
from app.api.v1.internal.cloud.auth import verify_cloud_service_token
from app.api.v1.internal.cloud.schemas import (
    ActivityItem,
    CloudShopActivityResponse,
    CloudShopDetailResponse,
    CloudShopKPIs,
    CloudShopListItem,
    CloudShopListResponse,
    CloudShopStatusUpdateRequest,
    CloudShopStatusUpdateResponse,
    PaginatedMeta,
    ShopWithoutSubscriptionItem,
    ShopsWithoutSubscriptionResponse,
)
from app.services.audit_service import log as audit_log

router = APIRouter(
    prefix="/shops",
    tags=["Cloud Internal - Shop Management"],
    dependencies=[Depends(verify_cloud_service_token)],
)


@router.get("", response_model=CloudShopListResponse)
async def list_shops(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    status_filter: str | None = Query(None, alias="status"),
    search: str | None = Query(None),
    db: AsyncPGSession = Depends(get_db),
):
    """
    List shops with bounded pagination, deterministic ordering, and optional filters.
    """
    where_clauses = []
    params: list = []

    if status_filter:
        params.append(status_filter.upper())
        where_clauses.append(f"t.status = ${len(params)}")
    if search:
        params.append(f"%{search.strip()}%")
        p_idx = len(params)
        where_clauses.append(
            f"(t.name ILIKE ${p_idx} OR t.business_name ILIKE ${p_idx} "
            f"OR t.phone ILIKE ${p_idx} OR t.email ILIKE ${p_idx})"
        )

    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

    total = int(
        await db.fetchval(
            f"SELECT COUNT(t.id) FROM tenants t {where_sql}",
            *params,
        )
        or 0
    )

    limit_idx = len(params) + 1
    offset_idx = len(params) + 2
    rows = await db.fetch(
        f"""
        SELECT t.id, t.name, t.business_name, t.phone, t.email, t.status,
               t.created_at, t.updated_at,
               s.plan AS sub_plan, s.status AS sub_status
        FROM tenants t
        LEFT JOIN subscriptions s ON s.tenant_id = t.id
        {where_sql}
        ORDER BY t.created_at DESC, t.id DESC
        LIMIT ${limit_idx} OFFSET ${offset_idx}
        """,
        *params,
        limit,
        offset,
    )

    shop_items = [
        CloudShopListItem(
            id=row["id"],
            name=row["name"],
            business_name=row["business_name"],
            phone=row["phone"],
            email=row["email"],
            status=row["status"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            subscription_plan=row["sub_plan"],
            subscription_status=row["sub_status"],
        )
        for row in rows
    ]

    return CloudShopListResponse(
        meta=PaginatedMeta(total=total, limit=limit, offset=offset),
        shops=shop_items,
    )


@router.get("/without-subscription", response_model=ShopsWithoutSubscriptionResponse)
async def list_shops_without_subscription(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: AsyncPGSession = Depends(get_db),
):
    """
    Find shops that lack a subscription record or have missing/blank essential subscription fields.
    Clearly distinguishes MISSING from INCOMPLETE subscriptions.
    """
    incomplete_sql = """
        s.id IS NULL
        OR s.plan IS NULL OR TRIM(s.plan) = ''
        OR s.status IS NULL OR TRIM(s.status) = ''
    """

    total = int(
        await db.fetchval(
            f"""
            SELECT COUNT(t.id)
            FROM tenants t
            LEFT JOIN subscriptions s ON s.tenant_id = t.id
            WHERE {incomplete_sql}
            """
        )
        or 0
    )

    rows = await db.fetch(
        f"""
        SELECT t.id AS tenant_id, t.name, t.business_name, t.status AS tenant_status,
               t.created_at,
               s.id AS sub_id, s.plan AS sub_plan, s.status AS sub_status
        FROM tenants t
        LEFT JOIN subscriptions s ON s.tenant_id = t.id
        WHERE {incomplete_sql}
        ORDER BY t.created_at DESC, t.id DESC
        LIMIT $1 OFFSET $2
        """,
        limit,
        offset,
    )

    items = []
    for row in rows:
        missing_fields = []
        sub_id = row["sub_id"]
        if sub_id is None:
            config_status = "MISSING"
            missing_fields.append("subscription_record")
        else:
            config_status = "INCOMPLETE"
            if not row["sub_plan"] or not row["sub_plan"].strip():
                missing_fields.append("plan")
            if not row["sub_status"] or not row["sub_status"].strip():
                missing_fields.append("status")

        items.append(
            ShopWithoutSubscriptionItem(
                tenant_id=row["tenant_id"],
                name=row["name"],
                business_name=row["business_name"],
                status=row["tenant_status"],
                created_at=row["created_at"],
                subscription_configuration_status=config_status,
                subscription_id=sub_id,
                missing_fields=missing_fields,
            )
        )

    return ShopsWithoutSubscriptionResponse(
        meta=PaginatedMeta(total=total, limit=limit, offset=offset),
        shops=items,
    )


@router.get("/{tenant_id}", response_model=CloudShopDetailResponse)
async def get_shop_detail(
    tenant_id: UUID,
    db: AsyncPGSession = Depends(get_db),
):
    """
    Get detailed information for a specific shop.
    """
    tenant = await db.fetchrow(
        """
        SELECT id, name, business_name, phone, email, address, status, created_at, updated_at
        FROM tenants
        WHERE id = $1
        """,
        tenant_id,
    )
    if not tenant:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )

    sub = await db.fetchrow(
        """
        SELECT id, plan, status, start_date, end_date
        FROM subscriptions
        WHERE tenant_id = $1
        """,
        tenant_id,
    )
    sub_data = None
    if sub:
        sub_data = {
            "id": str(sub["id"]),
            "plan": sub["plan"],
            "status": sub["status"],
            "start_date": sub["start_date"].isoformat(),
            "end_date": sub["end_date"].isoformat() if sub["end_date"] else None,
        }

    user_count = int(
        await db.fetchval("SELECT COUNT(id) FROM users WHERE tenant_id = $1", tenant_id) or 0
    )
    product_count = int(
        await db.fetchval("SELECT COUNT(id) FROM products WHERE tenant_id = $1", tenant_id)
        or 0
    )

    stats = {
        "user_count": user_count,
        "product_count": product_count,
    }

    return CloudShopDetailResponse(
        id=tenant["id"],
        name=tenant["name"],
        business_name=tenant["business_name"],
        phone=tenant["phone"],
        email=tenant["email"],
        address=tenant["address"],
        status=tenant["status"],
        created_at=tenant["created_at"],
        updated_at=tenant["updated_at"],
        subscription=sub_data,
        stats=stats,
    )


@router.get("/{tenant_id}/overview", response_model=CloudShopKPIs)
async def get_shop_kpis(
    tenant_id: UUID,
    db: AsyncPGSession = Depends(get_db),
):
    """
    Get verified shop-specific operational KPIs for CRYVEX Cloud administration.
    """
    tenant = await db.fetchrow(
        "SELECT id, name, status FROM tenants WHERE id = $1",
        tenant_id,
    )
    if not tenant:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )

    now_utc = datetime.now(timezone.utc)
    today_start = now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
    month_start = today_start.replace(day=1)

    total_users = int(
        await db.fetchval("SELECT COUNT(id) FROM users WHERE tenant_id = $1", tenant_id) or 0
    )
    active_users = int(
        await db.fetchval(
            "SELECT COUNT(id) FROM users WHERE tenant_id = $1 AND status = 'ACTIVE'",
            tenant_id,
        )
        or 0
    )
    total_products = int(
        await db.fetchval("SELECT COUNT(id) FROM products WHERE tenant_id = $1", tenant_id)
        or 0
    )
    active_products = int(
        await db.fetchval(
            "SELECT COUNT(id) FROM products WHERE tenant_id = $1 AND status = 'ACTIVE'",
            tenant_id,
        )
        or 0
    )
    low_stock_count = int(
        await db.fetchval(
            """
            SELECT COUNT(id)
            FROM product_variants
            WHERE tenant_id = $1 AND status = 'ACTIVE' AND stock_quantity <= low_stock_threshold
            """,
            tenant_id,
        )
        or 0
    )
    total_customers = int(
        await db.fetchval("SELECT COUNT(id) FROM customers WHERE tenant_id = $1", tenant_id)
        or 0
    )
    total_bills = int(
        await db.fetchval("SELECT COUNT(id) FROM bills WHERE tenant_id = $1", tenant_id) or 0
    )
    bills_today = int(
        await db.fetchval(
            "SELECT COUNT(id) FROM bills WHERE tenant_id = $1 AND created_at >= $2",
            tenant_id,
            today_start,
        )
        or 0
    )
    bills_this_month = int(
        await db.fetchval(
            "SELECT COUNT(id) FROM bills WHERE tenant_id = $1 AND created_at >= $2",
            tenant_id,
            month_start,
        )
        or 0
    )
    total_sales_amount = (
        await db.fetchval(
            """
            SELECT COALESCE(SUM(total_amount), 0.00)
            FROM bills
            WHERE tenant_id = $1 AND status != 'CANCELLED'
            """,
            tenant_id,
        )
        or Decimal("0.00")
    )
    total_revenue_collected = (
        await db.fetchval(
            """
            SELECT COALESCE(SUM(amount), 0.00)
            FROM payments
            WHERE tenant_id = $1 AND status = 'COMPLETED'
            """,
            tenant_id,
        )
        or Decimal("0.00")
    )
    sub = await db.fetchrow(
        "SELECT plan, status, end_date FROM subscriptions WHERE tenant_id = $1",
        tenant_id,
    )

    return CloudShopKPIs(
        tenant_id=tenant["id"],
        tenant_name=tenant["name"],
        status=tenant["status"],
        total_users=total_users,
        active_users=active_users,
        total_products=total_products,
        active_products=active_products,
        low_stock_variants_count=low_stock_count,
        total_customers=total_customers,
        total_bills=total_bills,
        bills_today=bills_today,
        bills_this_month=bills_this_month,
        total_sales_amount=total_sales_amount,
        total_revenue_collected=total_revenue_collected,
        subscription_plan=sub["plan"] if sub else None,
        subscription_status=sub["status"] if sub else None,
        subscription_end_date=sub["end_date"] if sub else None,
    )


@router.get("/{tenant_id}/activity", response_model=CloudShopActivityResponse)
async def get_shop_activity(
    tenant_id: UUID,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: AsyncPGSession = Depends(get_db),
):
    """
    Get paginated, chronological activity timeline for this shop.
    """
    exists = await db.fetchval("SELECT id FROM tenants WHERE id = $1", tenant_id)
    if not exists:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )

    total = int(
        await db.fetchval(
            "SELECT COUNT(id) FROM audit_logs WHERE tenant_id = $1",
            tenant_id,
        )
        or 0
    )

    rows = await db.fetch(
        """
        SELECT id, action, entity_type, entity_id, description, user_id,
               created_at, old_values, new_values
        FROM audit_logs
        WHERE tenant_id = $1
        ORDER BY created_at DESC, id DESC
        LIMIT $2 OFFSET $3
        """,
        tenant_id,
        limit,
        offset,
    )

    activity_items = [
        ActivityItem(
            id=row["id"],
            action=row["action"],
            entity_type=row["entity_type"],
            entity_id=row["entity_id"],
            description=row["description"],
            actor_user_id=row["user_id"],
            created_at=row["created_at"],
            changes={"old": row["old_values"], "new": row["new_values"]}
            if (row["old_values"] or row["new_values"])
            else None,
        )
        for row in rows
    ]

    return CloudShopActivityResponse(
        meta=PaginatedMeta(total=total, limit=limit, offset=offset),
        activity=activity_items,
    )


@router.patch("/{tenant_id}/status", response_model=CloudShopStatusUpdateResponse)
async def update_shop_status(
    tenant_id: UUID,
    payload: CloudShopStatusUpdateRequest,
    db: AsyncPGSession = Depends(get_db),
):
    """
    Update shop status with transaction safety and audit tracking.
    """
    tenant = await db.fetchrow(
        "SELECT id, status FROM tenants WHERE id = $1",
        tenant_id,
    )
    if not tenant:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )

    prev_status = tenant["status"]
    target_status = payload.status

    if prev_status == target_status:
        return CloudShopStatusUpdateResponse(
            success=True,
            tenant_id=tenant["id"],
            previous_status=prev_status,
            new_status=target_status,
            message=f"Shop is already in {target_status} status",
        )

    now = datetime.now(timezone.utc)
    async with db.transaction():
        updated_status = await db.fetchval(
            """
            UPDATE tenants
            SET status = $1, updated_at = $2
            WHERE id = $3
            RETURNING status
            """,
            target_status,
            now,
            tenant_id,
        )

        await audit_log(
            db=db,
            tenant_id=tenant["id"],
            user_id=None,
            action="CLOUD_SHOP_STATUS_CHANGED",
            entity_type="tenant",
            entity_id=tenant["id"],
            description=(
                f"CRYVEX Cloud changed shop status from {prev_status} to {target_status}. "
                f"Reason: {payload.reason or 'Not specified'}"
            ),
            old_values={"status": prev_status},
            new_values={
                "status": target_status,
                "reason": payload.reason,
                "actor": "CRYVEX_CLOUD_SERVICE",
            },
        )

    return CloudShopStatusUpdateResponse(
        success=True,
        tenant_id=tenant["id"],
        previous_status=prev_status,
        new_status=updated_status,
        message=f"Shop status successfully updated to {updated_status}",
    )
