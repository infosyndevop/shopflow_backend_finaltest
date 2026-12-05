import uuid
from datetime import datetime, timezone
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.core.database import AsyncPGSession, get_db
from app.api.v1.internal.cloud.auth import verify_cloud_service_token
from app.api.v1.internal.cloud.schemas import (
    ActivityItem,
    CloudShopSubscriptionItem,
    CloudShopSubscriptionListResponse,
    CloudSubscriptionActionRequest,
    CloudSubscriptionActivationRequest,
    CloudSubscriptionActivationResponse,
    CloudSubscriptionChangeRequest,
    CloudSubscriptionDetail,
    CloudSubscriptionHistoryResponse,
    CloudSubscriptionOperationResponse,
    PaginatedMeta,
)
from app.services.audit_service import log as audit_log

router = APIRouter(
    tags=["Cloud Internal - Subscription Management"],
    dependencies=[Depends(verify_cloud_service_token)],
)


# ============================================================
# GLOBAL SUBSCRIPTION ENDPOINTS
# ============================================================


@router.get("/subscriptions", response_model=CloudShopSubscriptionListResponse)
async def list_shop_subscriptions(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    plan: str | None = Query(None),
    status_filter: str | None = Query(None, alias="status"),
    db: AsyncPGSession = Depends(get_db),
):
    """
    List all shop subscriptions joined with shop details for CRYVEX Cloud administration.
    Supports bounded pagination and filtering by plan and status.
    Returns HTTP 200 with an empty list if no subscriptions exist.
    """
    where_clauses = []
    params: list = []

    if plan:
        params.append(plan.strip())
        where_clauses.append(f"s.plan ILIKE ${len(params)}")
    if status_filter:
        params.append(status_filter.strip())
        where_clauses.append(f"s.status ILIKE ${len(params)}")

    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

    total = int(
        await db.fetchval(
            f"""
            SELECT COUNT(s.id)
            FROM subscriptions s
            JOIN tenants t ON t.id = s.tenant_id
            {where_sql}
            """,
            *params,
        )
        or 0
    )

    limit_idx = len(params) + 1
    offset_idx = len(params) + 2
    rows = await db.fetch(
        f"""
        SELECT s.id, s.tenant_id, s.plan, s.status, s.start_date, s.end_date,
               s.created_at, s.updated_at,
               t.name AS shop_name, t.business_name, t.status AS shop_status
        FROM subscriptions s
        JOIN tenants t ON t.id = s.tenant_id
        {where_sql}
        ORDER BY s.created_at DESC, s.id DESC
        LIMIT ${limit_idx} OFFSET ${offset_idx}
        """,
        *params,
        limit,
        offset,
    )

    sub_items = [
        CloudShopSubscriptionItem(
            id=row["id"],
            tenant_id=row["tenant_id"],
            shop_name=row["shop_name"],
            business_name=row["business_name"],
            shop_status=row["shop_status"],
            plan=row["plan"],
            status=row["status"],
            start_date=row["start_date"],
            end_date=row["end_date"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
        for row in rows
    ]

    return CloudShopSubscriptionListResponse(
        meta=PaginatedMeta(total=total, limit=limit, offset=offset),
        subscriptions=sub_items,
    )


@router.get("/subscriptions/{subscription_id}", response_model=CloudSubscriptionDetail)
async def get_subscription_by_id(
    subscription_id: UUID,
    db: AsyncPGSession = Depends(get_db),
):
    """
    Get subscription by ID across shops for CRYVEX Cloud administration.
    """
    sub = await db.fetchrow(
        """
        SELECT id, tenant_id, plan, status, start_date, end_date, created_at, updated_at
        FROM subscriptions
        WHERE id = $1
        """,
        subscription_id,
    )
    if not sub:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Subscription not found",
        )
    return CloudSubscriptionDetail(
        id=sub["id"],
        tenant_id=sub["tenant_id"],
        plan=sub["plan"],
        status=sub["status"],
        start_date=sub["start_date"],
        end_date=sub["end_date"],
        created_at=sub["created_at"],
        updated_at=sub["updated_at"],
    )


# ============================================================
# SHOP-SPECIFIC SUBSCRIPTION ENDPOINTS
# ============================================================


@router.get("/shops/{tenant_id}/subscription", response_model=CloudSubscriptionDetail)
async def get_shop_subscription(
    tenant_id: UUID,
    db: AsyncPGSession = Depends(get_db),
):
    """
    Get the subscription for a specific shop.
    """
    exists = await db.fetchval("SELECT id FROM tenants WHERE id = $1", tenant_id)
    if not exists:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )

    sub = await db.fetchrow(
        """
        SELECT id, tenant_id, plan, status, start_date, end_date, created_at, updated_at
        FROM subscriptions
        WHERE tenant_id = $1
        """,
        tenant_id,
    )
    if not sub:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No subscription found for this shop",
        )

    return CloudSubscriptionDetail(
        id=sub["id"],
        tenant_id=sub["tenant_id"],
        plan=sub["plan"],
        status=sub["status"],
        start_date=sub["start_date"],
        end_date=sub["end_date"],
        created_at=sub["created_at"],
        updated_at=sub["updated_at"],
    )


@router.get(
    "/shops/{tenant_id}/subscription/history",
    response_model=CloudSubscriptionHistoryResponse,
)
async def get_shop_subscription_history(
    tenant_id: UUID,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: AsyncPGSession = Depends(get_db),
):
    """
    Get subscription event history for a shop derived from the audit log.
    Truthfully notes the schema single-row design.
    """
    exists = await db.fetchval("SELECT id FROM tenants WHERE id = $1", tenant_id)
    if not exists:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )

    sub = await db.fetchrow(
        """
        SELECT id, tenant_id, plan, status, start_date, end_date, created_at, updated_at
        FROM subscriptions
        WHERE tenant_id = $1
        """,
        tenant_id,
    )
    current_sub = (
        CloudSubscriptionDetail(
            id=sub["id"],
            tenant_id=sub["tenant_id"],
            plan=sub["plan"],
            status=sub["status"],
            start_date=sub["start_date"],
            end_date=sub["end_date"],
            created_at=sub["created_at"],
            updated_at=sub["updated_at"],
        )
        if sub
        else None
    )

    logs = await db.fetch(
        """
        SELECT id, action, entity_type, entity_id, description, user_id,
               created_at, old_values, new_values
        FROM audit_logs
        WHERE tenant_id = $1
          AND (entity_type = 'subscription' OR action LIKE 'CLOUD_SUBSCRIPTION_%')
        ORDER BY created_at DESC, id DESC
        LIMIT $2 OFFSET $3
        """,
        tenant_id,
        limit,
        offset,
    )

    events = [
        ActivityItem(
            id=log["id"],
            action=log["action"],
            entity_type=log["entity_type"],
            entity_id=log["entity_id"],
            description=log["description"],
            actor_user_id=log["user_id"],
            created_at=log["created_at"],
            changes={"old": log["old_values"], "new": log["new_values"]}
            if (log["old_values"] or log["new_values"])
            else None,
        )
        for log in logs
    ]

    return CloudSubscriptionHistoryResponse(
        tenant_id=tenant_id,
        current_subscription=current_sub,
        history_events=events,
        history_tracking_note=(
            "The database schema maintains a single subscription row per tenant (with a unique constraint on tenant_id) "
            "and does not have a separate subscription_history table. Historical changes are tracked via the audit trail."
        ),
    )


@router.post(
    "/shops/{tenant_id}/subscription/upgrade",
    response_model=CloudSubscriptionOperationResponse,
)
async def upgrade_subscription(
    tenant_id: UUID,
    payload: CloudSubscriptionChangeRequest,
    db: AsyncPGSession = Depends(get_db),
):
    """
    Upgrade shop subscription plan with transactional auditing.
    """
    exists = await db.fetchval("SELECT id FROM tenants WHERE id = $1", tenant_id)
    if not exists:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )

    now = datetime.now(timezone.utc)
    new_plan = payload.new_plan.upper()

    async with db.transaction():
        sub = await db.fetchrow(
            "SELECT id, tenant_id, plan, status, start_date, end_date FROM subscriptions WHERE tenant_id = $1",
            tenant_id,
        )
        if not sub:
            sub_id = uuid.uuid4()
            sub = await db.fetchrow(
                """
                INSERT INTO subscriptions (id, tenant_id, plan, status, start_date, end_date, created_at, updated_at)
                VALUES ($1, $2, $3, 'ACTIVE', $4, $5, $4, $4)
                RETURNING id, tenant_id, plan, status, start_date, end_date
                """,
                sub_id,
                tenant_id,
                new_plan,
                now,
                payload.end_date,
            )
            await audit_log(
                db=db,
                tenant_id=tenant_id,
                user_id=None,
                action="CLOUD_SUBSCRIPTION_UPGRADED",
                entity_type="subscription",
                entity_id=sub["id"],
                description=(
                    f"CRYVEX Cloud created upgraded subscription with plan {sub['plan']}. "
                    f"Reason: {payload.reason or 'Not specified'}"
                ),
                old_values=None,
                new_values={
                    "plan": sub["plan"],
                    "status": sub["status"],
                    "reason": payload.reason,
                    "actor": "CRYVEX_CLOUD_SERVICE",
                },
            )
        else:
            old_plan = sub["plan"]
            old_status = sub["status"]
            end_date = payload.end_date if payload.end_date else sub["end_date"]
            sub = await db.fetchrow(
                """
                UPDATE subscriptions
                SET plan = $1, status = 'ACTIVE', end_date = $2, updated_at = $3
                WHERE id = $4
                RETURNING id, tenant_id, plan, status, start_date, end_date
                """,
                new_plan,
                end_date,
                now,
                sub["id"],
            )
            await audit_log(
                db=db,
                tenant_id=tenant_id,
                user_id=None,
                action="CLOUD_SUBSCRIPTION_UPGRADED",
                entity_type="subscription",
                entity_id=sub["id"],
                description=(
                    f"CRYVEX Cloud upgraded subscription from {old_plan} to {sub['plan']}. "
                    f"Reason: {payload.reason or 'Not specified'}"
                ),
                old_values={"plan": old_plan, "status": old_status},
                new_values={
                    "plan": sub["plan"],
                    "status": sub["status"],
                    "reason": payload.reason,
                    "actor": "CRYVEX_CLOUD_SERVICE",
                },
            )

    return CloudSubscriptionOperationResponse(
        success=True,
        subscription_id=sub["id"],
        tenant_id=sub["tenant_id"],
        plan=sub["plan"],
        status=sub["status"],
        start_date=sub["start_date"],
        end_date=sub["end_date"],
        message=f"Subscription successfully upgraded to {sub['plan']}",
    )


@router.post(
    "/shops/{tenant_id}/subscription/downgrade",
    response_model=CloudSubscriptionOperationResponse,
)
async def downgrade_subscription(
    tenant_id: UUID,
    payload: CloudSubscriptionChangeRequest,
    db: AsyncPGSession = Depends(get_db),
):
    """
    Downgrade shop subscription plan with transactional auditing.
    """
    exists = await db.fetchval("SELECT id FROM tenants WHERE id = $1", tenant_id)
    if not exists:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )

    now = datetime.now(timezone.utc)
    new_plan = payload.new_plan.upper()

    async with db.transaction():
        sub = await db.fetchrow(
            "SELECT id, tenant_id, plan, status, start_date, end_date FROM subscriptions WHERE tenant_id = $1",
            tenant_id,
        )
        if not sub:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No active subscription found to downgrade",
            )

        old_plan = sub["plan"]
        old_status = sub["status"]
        end_date = payload.end_date if payload.end_date else sub["end_date"]
        sub = await db.fetchrow(
            """
            UPDATE subscriptions
            SET plan = $1, end_date = $2, updated_at = $3
            WHERE id = $4
            RETURNING id, tenant_id, plan, status, start_date, end_date
            """,
            new_plan,
            end_date,
            now,
            sub["id"],
        )

        await audit_log(
            db=db,
            tenant_id=tenant_id,
            user_id=None,
            action="CLOUD_SUBSCRIPTION_DOWNGRADED",
            entity_type="subscription",
            entity_id=sub["id"],
            description=(
                f"CRYVEX Cloud downgraded subscription from {old_plan} to {sub['plan']}. "
                f"Reason: {payload.reason or 'Not specified'}"
            ),
            old_values={"plan": old_plan, "status": old_status},
            new_values={
                "plan": sub["plan"],
                "status": sub["status"],
                "reason": payload.reason,
                "actor": "CRYVEX_CLOUD_SERVICE",
            },
        )

    return CloudSubscriptionOperationResponse(
        success=True,
        subscription_id=sub["id"],
        tenant_id=sub["tenant_id"],
        plan=sub["plan"],
        status=sub["status"],
        start_date=sub["start_date"],
        end_date=sub["end_date"],
        message=f"Subscription successfully downgraded to {sub['plan']}",
    )


@router.post(
    "/shops/{tenant_id}/subscription/suspend",
    response_model=CloudSubscriptionOperationResponse,
)
async def suspend_subscription(
    tenant_id: UUID,
    payload: CloudSubscriptionActionRequest,
    db: AsyncPGSession = Depends(get_db),
):
    """
    Suspend shop subscription with transactional auditing.
    """
    exists = await db.fetchval("SELECT id FROM tenants WHERE id = $1", tenant_id)
    if not exists:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )

    now = datetime.now(timezone.utc)
    async with db.transaction():
        sub = await db.fetchrow(
            "SELECT id, tenant_id, plan, status, start_date, end_date FROM subscriptions WHERE tenant_id = $1",
            tenant_id,
        )
        if not sub:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No subscription found for this shop",
            )

        prev_status = sub["status"]
        sub = await db.fetchrow(
            """
            UPDATE subscriptions
            SET status = 'SUSPENDED', updated_at = $1
            WHERE id = $2
            RETURNING id, tenant_id, plan, status, start_date, end_date
            """,
            now,
            sub["id"],
        )

        await audit_log(
            db=db,
            tenant_id=tenant_id,
            user_id=None,
            action="CLOUD_SUBSCRIPTION_SUSPENDED",
            entity_type="subscription",
            entity_id=sub["id"],
            description=(
                f"CRYVEX Cloud suspended subscription. "
                f"Reason: {payload.reason or 'Not specified'}"
            ),
            old_values={"status": prev_status},
            new_values={
                "status": sub["status"],
                "reason": payload.reason,
                "actor": "CRYVEX_CLOUD_SERVICE",
            },
        )

    return CloudSubscriptionOperationResponse(
        success=True,
        subscription_id=sub["id"],
        tenant_id=sub["tenant_id"],
        plan=sub["plan"],
        status=sub["status"],
        start_date=sub["start_date"],
        end_date=sub["end_date"],
        message="Subscription suspended successfully",
    )


@router.post(
    "/shops/{tenant_id}/subscription/activate",
    response_model=CloudSubscriptionActivationResponse,
    status_code=status.HTTP_200_OK,
    summary="Activate shop subscription",
    description="Activates a subscription configuration for a shop with transactional auditing.",
)
async def activate_subscription(
    tenant_id: UUID,
    payload: CloudSubscriptionActivationRequest,
    db: AsyncPGSession = Depends(get_db),
):
    """
    Activate shop subscription with complete configuration and transactional auditing.
    """
    exists = await db.fetchval("SELECT id FROM tenants WHERE id = $1", tenant_id)
    if not exists:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Shop with id '{tenant_id}' not found",
        )

    existing_id = await db.fetchval(
        "SELECT id FROM subscriptions WHERE tenant_id = $1",
        tenant_id,
    )
    if existing_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Tenant '{tenant_id}' already has a subscription. Duplicate subscriptions are not permitted.",
        )

    now = datetime.now(timezone.utc)
    sub_id = uuid.uuid4()

    try:
        async with db.transaction():
            sub = await db.fetchrow(
                """
                INSERT INTO subscriptions (id, tenant_id, plan, status, start_date, end_date, created_at, updated_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $7)
                RETURNING id, tenant_id, plan, status, start_date, end_date, created_at, updated_at
                """,
                sub_id,
                tenant_id,
                payload.plan,
                payload.status,
                payload.start_date,
                payload.end_date,
                now,
            )

            await audit_log(
                db=db,
                tenant_id=tenant_id,
                user_id=None,
                action="CLOUD_SUBSCRIPTION_ACTIVATED",
                entity_type="subscription",
                entity_id=sub["id"],
                description=f"CRYVEX Cloud activated subscription with plan {sub['plan']}. Reason: {payload.reason}",
                old_values=None,
                new_values={
                    "subscription_id": sub["id"],
                    "plan": sub["plan"],
                    "status": sub["status"],
                    "start_date": sub["start_date"],
                    "end_date": sub["end_date"],
                    "reason": payload.reason,
                    "actor": "CRYVEX_CLOUD_SERVICE",
                },
            )
    except asyncpg.UniqueViolationError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Subscription conflict: Tenant '{tenant_id}' already has a subscription.",
        )

    return CloudSubscriptionActivationResponse(
        success=True,
        subscription_id=sub["id"],
        tenant_id=sub["tenant_id"],
        plan=sub["plan"],
        status=sub["status"],
        start_date=sub["start_date"],
        end_date=sub["end_date"],
        created_at=sub["created_at"],
        updated_at=sub["updated_at"],
        message="Subscription activated successfully",
    )


@router.post(
    "/shops/{tenant_id}/subscription/cancel",
    response_model=CloudSubscriptionOperationResponse,
)
async def cancel_subscription(
    tenant_id: UUID,
    payload: CloudSubscriptionActionRequest,
    db: AsyncPGSession = Depends(get_db),
):
    """
    Cancel shop subscription with transactional auditing.
    """
    exists = await db.fetchval("SELECT id FROM tenants WHERE id = $1", tenant_id)
    if not exists:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )

    now = datetime.now(timezone.utc)
    async with db.transaction():
        sub = await db.fetchrow(
            "SELECT id, tenant_id, plan, status, start_date, end_date FROM subscriptions WHERE tenant_id = $1",
            tenant_id,
        )
        if not sub:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No subscription found for this shop",
            )

        prev_status = sub["status"]
        sub = await db.fetchrow(
            """
            UPDATE subscriptions
            SET status = 'CANCELLED', updated_at = $1
            WHERE id = $2
            RETURNING id, tenant_id, plan, status, start_date, end_date
            """,
            now,
            sub["id"],
        )

        await audit_log(
            db=db,
            tenant_id=tenant_id,
            user_id=None,
            action="CLOUD_SUBSCRIPTION_CANCELLED",
            entity_type="subscription",
            entity_id=sub["id"],
            description=(
                f"CRYVEX Cloud cancelled subscription. "
                f"Reason: {payload.reason or 'Not specified'}"
            ),
            old_values={"status": prev_status},
            new_values={
                "status": sub["status"],
                "reason": payload.reason,
                "actor": "CRYVEX_CLOUD_SERVICE",
            },
        )

    return CloudSubscriptionOperationResponse(
        success=True,
        subscription_id=sub["id"],
        tenant_id=sub["tenant_id"],
        plan=sub["plan"],
        status=sub["status"],
        start_date=sub["start_date"],
        end_date=sub["end_date"],
        message="Subscription cancelled successfully",
    )
