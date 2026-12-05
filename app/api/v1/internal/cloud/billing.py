from datetime import datetime
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.core.database import AsyncPGSession, get_db
from app.api.v1.internal.cloud.auth import verify_cloud_service_token
from app.api.v1.internal.cloud.schemas import (
    CloudBillItemResponse,
    CloudBillListResponse,
    CloudShopBillingSummary,
    PaginatedMeta,
)

router = APIRouter(
    tags=["Cloud Internal - Billing & Bills"],
    dependencies=[Depends(verify_cloud_service_token)],
)


# ============================================================
# SHOP-SPECIFIC BILLING ENDPOINTS
# ============================================================


@router.get("/shops/{tenant_id}/billing/summary", response_model=CloudShopBillingSummary)
async def get_shop_billing_summary(
    tenant_id: UUID,
    db: AsyncPGSession = Depends(get_db),
):
    """
    Get aggregated financial summary for a specific shop.
    Revenue is calculated strictly from completed payments.
    """
    exists = await db.fetchval("SELECT id FROM tenants WHERE id = $1", tenant_id)
    if not exists:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )

    b_stat = await db.fetchrow(
        """
        SELECT
            COUNT(id) AS total_bills,
            COUNT(id) FILTER (WHERE status = 'COMPLETED') AS completed_bills,
            COUNT(id) FILTER (WHERE status = 'CANCELLED') AS cancelled_bills,
            COALESCE(SUM(total_amount) FILTER (WHERE status != 'CANCELLED'), 0.00) AS billed_amount,
            COALESCE(SUM(discount_amount) FILTER (WHERE status != 'CANCELLED'), 0.00) AS discount_amount,
            COALESCE(SUM(tax_amount) FILTER (WHERE status != 'CANCELLED'), 0.00) AS tax_amount
        FROM bills
        WHERE tenant_id = $1
        """,
        tenant_id,
    )

    collected_amount = (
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

    outstanding_credit = (
        await db.fetchval(
            """
            SELECT COALESCE(SUM(outstanding_amount), 0.00)
            FROM kadan_accounts
            WHERE tenant_id = $1 AND status = 'ACTIVE'
            """,
            tenant_id,
        )
        or Decimal("0.00")
    )

    return CloudShopBillingSummary(
        tenant_id=tenant_id,
        total_bills_count=int(b_stat["total_bills"]) if b_stat else 0,
        completed_bills_count=int(b_stat["completed_bills"]) if b_stat else 0,
        cancelled_bills_count=int(b_stat["cancelled_bills"]) if b_stat else 0,
        total_billed_amount=b_stat["billed_amount"] if b_stat else Decimal("0.00"),
        total_collected_amount=collected_amount,
        total_discount_given=b_stat["discount_amount"] if b_stat else Decimal("0.00"),
        total_tax_collected=b_stat["tax_amount"] if b_stat else Decimal("0.00"),
        total_outstanding_credit=outstanding_credit,
    )


@router.get("/shops/{tenant_id}/billing/bills", response_model=CloudBillListResponse)
async def list_shop_bills(
    tenant_id: UUID,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    status_filter: str | None = Query(None, alias="status"),
    start_date: datetime | None = Query(None),
    end_date: datetime | None = Query(None),
    db: AsyncPGSession = Depends(get_db),
):
    """
    List bills scoped strictly to a specific shop with filtering and pagination.
    """
    exists = await db.fetchval("SELECT id FROM tenants WHERE id = $1", tenant_id)
    if not exists:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shop not found",
        )

    where_clauses = ["b.tenant_id = $1"]
    params: list = [tenant_id]

    if status_filter:
        params.append(status_filter.upper())
        where_clauses.append(f"b.status = ${len(params)}")
    if start_date:
        params.append(start_date)
        where_clauses.append(f"b.created_at >= ${len(params)}")
    if end_date:
        params.append(end_date)
        where_clauses.append(f"b.created_at <= ${len(params)}")

    where_sql = " AND ".join(where_clauses)

    total = int(
        await db.fetchval(
            f"SELECT COUNT(b.id) FROM bills b WHERE {where_sql}",
            *params,
        )
        or 0
    )

    limit_idx = len(params) + 1
    offset_idx = len(params) + 2
    rows = await db.fetch(
        f"""
        WITH paid_sub AS (
            SELECT bill_id, COALESCE(SUM(amount), 0.00) AS paid_amt
            FROM payments
            WHERE tenant_id = $1 AND status = 'COMPLETED'
            GROUP BY bill_id
        )
        SELECT b.id, b.tenant_id, b.bill_number, b.customer_id, b.subtotal,
               b.discount_amount, b.tax_amount, b.total_amount,
               COALESCE(p.paid_amt, 0.00) AS paid_amount,
               b.status, b.created_by, b.created_at
        FROM bills b
        LEFT JOIN paid_sub p ON p.bill_id = b.id
        WHERE {where_sql}
        ORDER BY b.created_at DESC, b.id DESC
        LIMIT ${limit_idx} OFFSET ${offset_idx}
        """,
        *params,
        limit,
        offset,
    )

    bill_items = [
        CloudBillItemResponse(
            id=row["id"],
            tenant_id=row["tenant_id"],
            bill_number=row["bill_number"],
            customer_id=row["customer_id"],
            subtotal=row["subtotal"],
            discount_amount=row["discount_amount"],
            tax_amount=row["tax_amount"],
            total_amount=row["total_amount"],
            paid_amount=row["paid_amount"],
            status=row["status"],
            created_by=row["created_by"],
            created_at=row["created_at"],
        )
        for row in rows
    ]

    return CloudBillListResponse(
        meta=PaginatedMeta(total=total, limit=limit, offset=offset),
        bills=bill_items,
    )


# ============================================================
# CROSS-SHOP GLOBAL BILLS ENDPOINT
# ============================================================


@router.get("/billing/bills", response_model=CloudBillListResponse)
async def list_global_bills(
    tenant_id: UUID | None = Query(None),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    status_filter: str | None = Query(None, alias="status"),
    start_date: datetime | None = Query(None),
    end_date: datetime | None = Query(None),
    db: AsyncPGSession = Depends(get_db),
):
    """
    List bills across all shops for CRYVEX Cloud administration.
    Protected by dedicated service authentication.
    """
    where_clauses = []
    params: list = []

    if tenant_id:
        params.append(tenant_id)
        where_clauses.append(f"b.tenant_id = ${len(params)}")
    if status_filter:
        params.append(status_filter.upper())
        where_clauses.append(f"b.status = ${len(params)}")
    if start_date:
        params.append(start_date)
        where_clauses.append(f"b.created_at >= ${len(params)}")
    if end_date:
        params.append(end_date)
        where_clauses.append(f"b.created_at <= ${len(params)}")

    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

    total = int(
        await db.fetchval(
            f"SELECT COUNT(b.id) FROM bills b {where_sql}",
            *params,
        )
        or 0
    )

    limit_idx = len(params) + 1
    offset_idx = len(params) + 2
    rows = await db.fetch(
        f"""
        WITH paid_sub AS (
            SELECT bill_id, COALESCE(SUM(amount), 0.00) AS paid_amt
            FROM payments
            WHERE status = 'COMPLETED'
            GROUP BY bill_id
        )
        SELECT b.id, b.tenant_id, b.bill_number, b.customer_id, b.subtotal,
               b.discount_amount, b.tax_amount, b.total_amount,
               COALESCE(p.paid_amt, 0.00) AS paid_amount,
               b.status, b.created_by, b.created_at
        FROM bills b
        LEFT JOIN paid_sub p ON p.bill_id = b.id
        {where_sql}
        ORDER BY b.created_at DESC, b.id DESC
        LIMIT ${limit_idx} OFFSET ${offset_idx}
        """,
        *params,
        limit,
        offset,
    )

    bill_items = [
        CloudBillItemResponse(
            id=row["id"],
            tenant_id=row["tenant_id"],
            bill_number=row["bill_number"],
            customer_id=row["customer_id"],
            subtotal=row["subtotal"],
            discount_amount=row["discount_amount"],
            tax_amount=row["tax_amount"],
            total_amount=row["total_amount"],
            paid_amount=row["paid_amount"],
            status=row["status"],
            created_by=row["created_by"],
            created_at=row["created_at"],
        )
        for row in rows
    ]

    return CloudBillListResponse(
        meta=PaginatedMeta(total=total, limit=limit, offset=offset),
        bills=bill_items,
    )
