from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.core.database import AsyncPGSession, get_db
from app.api.v1.internal.cloud.auth import verify_cloud_service_token
from app.api.v1.internal.cloud.schemas import (
    ActivityItem,
    CloudShopActivityResponse,
    CloudUserAccessResetRequest,
    CloudUserAccessResetResponse,
    CloudUserDetailResponse,
    CloudUserListItem,
    CloudUserListResponse,
    CloudUserStatusUpdateRequest,
    CloudUserStatusUpdateResponse,
    PaginatedMeta,
)
from app.services.audit_service import log as audit_log

router = APIRouter(
    prefix="/shops/{tenant_id}/users",
    tags=["Cloud Internal - Shop User Management"],
    dependencies=[Depends(verify_cloud_service_token)],
)


@router.get("", response_model=CloudUserListResponse)
async def list_shop_users(
    tenant_id: UUID,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: AsyncPGSession = Depends(get_db),
):
    """
    List all users scoped strictly to the specified tenant.
    Never returns password hashes or auth secrets.
    """
    exists = await db.fetchval("SELECT id FROM tenants WHERE id = $1", tenant_id)
    if not exists:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )

    total = int(
        await db.fetchval("SELECT COUNT(id) FROM users WHERE tenant_id = $1", tenant_id)
        or 0
    )

    rows = await db.fetch(
        """
        SELECT u.id, u.tenant_id, u.name, u.phone, u.email, u.status,
               u.last_login_at, u.created_at,
               r.name AS role_name
        FROM users u
        LEFT JOIN user_roles ur ON ur.user_id = u.id
        LEFT JOIN roles r ON r.id = ur.role_id
        WHERE u.tenant_id = $1
        ORDER BY u.created_at DESC, u.id DESC
        LIMIT $2 OFFSET $3
        """,
        tenant_id,
        limit,
        offset,
    )

    user_items = [
        CloudUserListItem(
            id=row["id"],
            tenant_id=row["tenant_id"],
            name=row["name"],
            phone=row["phone"],
            email=row["email"],
            status=row["status"],
            role_name=row["role_name"],
            last_login_at=row["last_login_at"],
            created_at=row["created_at"],
        )
        for row in rows
    ]

    return CloudUserListResponse(
        meta=PaginatedMeta(total=total, limit=limit, offset=offset),
        users=user_items,
    )


@router.get("/{user_id}", response_model=CloudUserDetailResponse)
async def get_shop_user(
    tenant_id: UUID,
    user_id: UUID,
    db: AsyncPGSession = Depends(get_db),
):
    """
    Get user details strictly scoped to the tenant.
    """
    row = await db.fetchrow(
        """
        SELECT u.id, u.tenant_id, u.name, u.phone, u.email, u.status,
               u.last_login_at, u.created_at, u.updated_at,
               r.id AS role_id, r.name AS role_name
        FROM users u
        LEFT JOIN user_roles ur ON ur.user_id = u.id
        LEFT JOIN roles r ON r.id = ur.role_id
        WHERE u.id = $1 AND u.tenant_id = $2
        """,
        user_id,
        tenant_id,
    )
    if not row:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found for this shop",
        )

    return CloudUserDetailResponse(
        id=row["id"],
        tenant_id=row["tenant_id"],
        name=row["name"],
        phone=row["phone"],
        email=row["email"],
        status=row["status"],
        role_name=row["role_name"],
        role_id=row["role_id"],
        last_login_at=row["last_login_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


@router.patch("/{user_id}/status", response_model=CloudUserStatusUpdateResponse)
async def update_user_status(
    tenant_id: UUID,
    user_id: UUID,
    payload: CloudUserStatusUpdateRequest,
    db: AsyncPGSession = Depends(get_db),
):
    """
    Update a shop user's status with tenant isolation and audit logging.
    """
    user = await db.fetchrow(
        "SELECT id, name, status FROM users WHERE id = $1 AND tenant_id = $2",
        user_id,
        tenant_id,
    )
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found for this shop",
        )

    prev_status = user["status"]
    target_status = payload.status

    if prev_status == target_status:
        return CloudUserStatusUpdateResponse(
            success=True,
            user_id=user["id"],
            tenant_id=tenant_id,
            previous_status=prev_status,
            new_status=target_status,
            message=f"User is already in {target_status} status",
        )

    now = datetime.now(timezone.utc)
    async with db.transaction():
        updated_status = await db.fetchval(
            """
            UPDATE users
            SET status = $1, updated_at = $2
            WHERE id = $3 AND tenant_id = $4
            RETURNING status
            """,
            target_status,
            now,
            user_id,
            tenant_id,
        )

        await audit_log(
            db=db,
            tenant_id=tenant_id,
            user_id=None,
            action="CLOUD_USER_STATUS_CHANGED",
            entity_type="user",
            entity_id=user["id"],
            description=(
                f"CRYVEX Cloud changed user {user['name']} status from {prev_status} to {target_status}. "
                f"Reason: {payload.reason or 'Not specified'}"
            ),
            old_values={"status": prev_status},
            new_values={
                "status": target_status,
                "reason": payload.reason,
                "actor": "CRYVEX_CLOUD_SERVICE",
            },
        )

    return CloudUserStatusUpdateResponse(
        success=True,
        user_id=user["id"],
        tenant_id=tenant_id,
        previous_status=prev_status,
        new_status=updated_status,
        message=f"User status successfully updated to {updated_status}",
    )


@router.post("/{user_id}/access-reset", response_model=CloudUserAccessResetResponse)
async def initiate_access_reset(
    tenant_id: UUID,
    user_id: UUID,
    payload: CloudUserAccessResetRequest,
    db: AsyncPGSession = Depends(get_db),
):
    """
    Initiate controlled account access reset.
    Accurately reports the lack of automated email/SMS dispatch without inventing notifications.
    """
    user = await db.fetchrow(
        "SELECT id, name FROM users WHERE id = $1 AND tenant_id = $2",
        user_id,
        tenant_id,
    )
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found for this shop",
        )

    async with db.transaction():
        await audit_log(
            db=db,
            tenant_id=tenant_id,
            user_id=None,
            action="CLOUD_USER_ACCESS_RESET_REQUESTED",
            entity_type="user",
            entity_id=user["id"],
            description=(
                f"CRYVEX Cloud requested access reset for user {user['name']}. "
                f"Reason: {payload.reason or 'Not specified'}"
            ),
            old_values=None,
            new_values={
                "target_user_id": str(user["id"]),
                "reason": payload.reason,
                "actor": "CRYVEX_CLOUD_SERVICE",
            },
        )

    return CloudUserAccessResetResponse(
        success=True,
        user_id=user["id"],
        tenant_id=tenant_id,
        status="pending_integration",
        message="Access reset request has been logged by CRYVEX Cloud.",
        notification_delivery_supported=False,
        details=(
            "ShopFlow does not currently configure an automated email or SMS delivery channel. "
            "The administrative reset action was audited. An administrator or owner must coordinate credentials securely."
        ),
    )


@router.get("/{user_id}/activity", response_model=CloudShopActivityResponse)
async def get_user_activity(
    tenant_id: UUID,
    user_id: UUID,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: AsyncPGSession = Depends(get_db),
):
    """
    Get paginated, chronological activity timeline for a specific shop user.
    """
    exists = await db.fetchval(
        "SELECT id FROM users WHERE id = $1 AND tenant_id = $2",
        user_id,
        tenant_id,
    )
    if not exists:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found for this shop",
        )

    total = int(
        await db.fetchval(
            "SELECT COUNT(id) FROM audit_logs WHERE tenant_id = $1 AND user_id = $2",
            tenant_id,
            user_id,
        )
        or 0
    )

    logs = await db.fetch(
        """
        SELECT id, action, entity_type, entity_id, description, user_id,
               created_at, old_values, new_values
        FROM audit_logs
        WHERE tenant_id = $1 AND user_id = $2
        ORDER BY created_at DESC, id DESC
        LIMIT $3 OFFSET $4
        """,
        tenant_id,
        user_id,
        limit,
        offset,
    )

    activity_items = [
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

    return CloudShopActivityResponse(
        meta=PaginatedMeta(total=total, limit=limit, offset=offset),
        activity=activity_items,
    )
