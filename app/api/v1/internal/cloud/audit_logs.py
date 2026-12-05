from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.core.database import AsyncPGSession, get_db
from app.api.v1.internal.cloud.auth import verify_cloud_service_token
from app.api.v1.internal.cloud.schemas import (
    CloudAuditLogItem,
    CloudAuditLogListResponse,
    PaginatedMeta,
)

router = APIRouter(
    prefix="/shops/{tenant_id}/audit-logs",
    tags=["Cloud Internal - Audit Logs"],
    dependencies=[Depends(verify_cloud_service_token)],
)

# Sensitive keys that must never be exposed in audit snapshots
SENSITIVE_KEYS = {
    "password",
    "password_hash",
    "token",
    "access_token",
    "refresh_token",
    "secret",
    "jwt",
}


def _sanitize_snapshot(data: dict | None) -> dict | None:
    if not isinstance(data, dict):
        return data
    sanitized = {}
    for k, v in data.items():
        if k.lower() in SENSITIVE_KEYS or any(s in k.lower() for s in ["password", "secret", "token"]):
            sanitized[k] = "[REDACTED]"
        elif isinstance(v, dict):
            sanitized[k] = _sanitize_snapshot(v)
        else:
            sanitized[k] = v
    return sanitized


@router.get("", response_model=CloudAuditLogListResponse)
async def list_shop_audit_logs(
    tenant_id: UUID,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    action: str | None = Query(None),
    entity_type: str | None = Query(None),
    entity_id: UUID | None = Query(None),
    user_id: UUID | None = Query(None),
    start_date: datetime | None = Query(None),
    end_date: datetime | None = Query(None),
    db: AsyncPGSession = Depends(get_db),
):
    """
    List audit logs for a shop with filtering, pagination, and sensitive data sanitization.
    Strictly tenant-scoped.
    """
    exists = await db.fetchval("SELECT id FROM tenants WHERE id = $1", tenant_id)
    if not exists:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )

    where_clauses = ["tenant_id = $1"]
    params: list = [tenant_id]

    if action:
        params.append(action)
        where_clauses.append(f"action = ${len(params)}")
    if entity_type:
        params.append(entity_type)
        where_clauses.append(f"entity_type = ${len(params)}")
    if entity_id:
        params.append(entity_id)
        where_clauses.append(f"entity_id = ${len(params)}")
    if user_id:
        params.append(user_id)
        where_clauses.append(f"user_id = ${len(params)}")
    if start_date:
        params.append(start_date)
        where_clauses.append(f"created_at >= ${len(params)}")
    if end_date:
        params.append(end_date)
        where_clauses.append(f"created_at <= ${len(params)}")

    where_sql = " AND ".join(where_clauses)

    total = int(
        await db.fetchval(
            f"SELECT COUNT(id) FROM audit_logs WHERE {where_sql}",
            *params,
        )
        or 0
    )

    limit_idx = len(params) + 1
    offset_idx = len(params) + 2
    rows = await db.fetch(
        f"""
        SELECT id, tenant_id, user_id, action, entity_type, entity_id,
               description, old_values, new_values, ip_address, created_at
        FROM audit_logs
        WHERE {where_sql}
        ORDER BY created_at DESC, id DESC
        LIMIT ${limit_idx} OFFSET ${offset_idx}
        """,
        *params,
        limit,
        offset,
    )

    audit_items = [
        CloudAuditLogItem(
            id=row["id"],
            tenant_id=row["tenant_id"],
            user_id=row["user_id"],
            action=row["action"],
            entity_type=row["entity_type"],
            entity_id=row["entity_id"],
            description=row["description"],
            old_values=_sanitize_snapshot(row["old_values"]),
            new_values=_sanitize_snapshot(row["new_values"]),
            ip_address=row["ip_address"],
            created_at=row["created_at"],
        )
        for row in rows
    ]

    return CloudAuditLogListResponse(
        meta=PaginatedMeta(total=total, limit=limit, offset=offset),
        audit_logs=audit_items,
    )
