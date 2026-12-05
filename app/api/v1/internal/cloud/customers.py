from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.core.database import AsyncPGSession, get_db
from app.api.v1.internal.cloud.auth import verify_cloud_service_token
from app.api.v1.internal.cloud.schemas import (
    CloudCustomerListItem,
    CloudCustomerListResponse,
    PaginatedMeta,
)

router = APIRouter(
    prefix="/shops/{tenant_id}/customers",
    tags=["Cloud Internal - Customer Management"],
    dependencies=[Depends(verify_cloud_service_token)],
)


@router.get("", response_model=CloudCustomerListResponse)
async def list_shop_customers(
    tenant_id: UUID,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    search: str | None = Query(None),
    db: AsyncPGSession = Depends(get_db),
):
    """
    List customers scoped to the shop with bounded pagination and optional search.
    """
    exists = await db.fetchval("SELECT id FROM tenants WHERE id = $1", tenant_id)
    if not exists:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )

    where_clauses = ["c.tenant_id = $1"]
    params: list = [tenant_id]
    if search:
        params.append(f"%{search.strip()}%")
        p_idx = len(params)
        where_clauses.append(f"(c.name ILIKE ${p_idx} OR c.phone ILIKE ${p_idx})")

    where_sql = " AND ".join(where_clauses)

    total = int(
        await db.fetchval(
            f"SELECT COUNT(c.id) FROM customers c WHERE {where_sql}",
            *params,
        )
        or 0
    )

    limit_idx = len(params) + 1
    offset_idx = len(params) + 2
    rows = await db.fetch(
        f"""
        SELECT c.id, c.tenant_id, c.name, c.phone, c.status, c.created_at, c.updated_at,
               k.outstanding_amount AS kadan_balance
        FROM customers c
        LEFT JOIN kadan_accounts k
          ON k.customer_id = c.id AND k.tenant_id = $1
        WHERE {where_sql}
        ORDER BY c.created_at DESC, c.id DESC
        LIMIT ${limit_idx} OFFSET ${offset_idx}
        """,
        *params,
        limit,
        offset,
    )

    customer_items = [
        CloudCustomerListItem(
            id=row["id"],
            tenant_id=row["tenant_id"],
            name=row["name"],
            phone=row["phone"],
            status=row["status"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            kadan_balance=row["kadan_balance"],
        )
        for row in rows
    ]

    return CloudCustomerListResponse(
        meta=PaginatedMeta(total=total, limit=limit, offset=offset),
        customers=customer_items,
    )
