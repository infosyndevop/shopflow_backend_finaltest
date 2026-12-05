from datetime import datetime
from uuid import UUID

from app.core.database import AsyncPGSession, RowModel, to_row_models


class DailyTransactionsRepository:
    """
    High-performance data repository for Daily Transaction Reporting using direct asyncpg.
    Uses strict batch loading with ANY($1::uuid[]) queries to eliminate all N+1 query patterns.
    """

    async def get_bills_in_period(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        start_utc: datetime,
        end_utc: datetime,
    ) -> list[RowModel]:
        rows = await db.fetch(
            """
            SELECT * FROM bills
            WHERE tenant_id = $1 AND created_at >= $2 AND created_at < $3
            ORDER BY created_at DESC
            """,
            tenant_id,
            start_utc,
            end_utc,
        )
        return to_row_models(rows)

    async def get_bill_items_for_bills(
        self,
        db: AsyncPGSession,
        bill_ids: list[UUID],
    ) -> list[RowModel]:
        if not bill_ids:
            return []
        rows = await db.fetch(
            "SELECT * FROM bill_items WHERE bill_id = ANY($1::uuid[]) ORDER BY created_at ASC",
            bill_ids,
        )
        return to_row_models(rows)

    async def get_payments_in_period(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        start_utc: datetime,
        end_utc: datetime,
    ) -> list[RowModel]:
        rows = await db.fetch(
            """
            SELECT * FROM payments
            WHERE tenant_id = $1 AND created_at >= $2 AND created_at < $3
            ORDER BY created_at ASC
            """,
            tenant_id,
            start_utc,
            end_utc,
        )
        return to_row_models(rows)

    async def get_payments_for_bills(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        bill_ids: list[UUID],
    ) -> list[RowModel]:
        if not bill_ids:
            return []
        rows = await db.fetch(
            """
            SELECT * FROM payments
            WHERE tenant_id = $1 AND bill_id = ANY($2::uuid[])
            ORDER BY created_at ASC
            """,
            tenant_id,
            bill_ids,
        )
        return to_row_models(rows)

    async def get_kadan_transactions_in_period(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        start_utc: datetime,
        end_utc: datetime,
    ) -> list[RowModel]:
        rows = await db.fetch(
            """
            SELECT * FROM kadan_transactions
            WHERE tenant_id = $1 AND created_at >= $2 AND created_at < $3
            ORDER BY created_at DESC
            """,
            tenant_id,
            start_utc,
            end_utc,
        )
        return to_row_models(rows)

    async def get_kadan_accounts_by_ids(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        account_ids: list[UUID],
    ) -> list[RowModel]:
        if not account_ids:
            return []
        rows = await db.fetch(
            "SELECT * FROM kadan_accounts WHERE tenant_id = $1 AND id = ANY($2::uuid[])",
            tenant_id,
            account_ids,
        )
        return to_row_models(rows)

    async def get_customers_by_ids(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        customer_ids: list[UUID],
    ) -> list[RowModel]:
        if not customer_ids:
            return []
        rows = await db.fetch(
            "SELECT * FROM customers WHERE tenant_id = $1 AND id = ANY($2::uuid[])",
            tenant_id,
            customer_ids,
        )
        return to_row_models(rows)

    async def get_users_by_ids(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        user_ids: list[UUID],
    ) -> list[RowModel]:
        if not user_ids:
            return []
        rows = await db.fetch(
            "SELECT * FROM users WHERE tenant_id = $1 AND id = ANY($2::uuid[])",
            tenant_id,
            user_ids,
        )
        return to_row_models(rows)

    async def get_bill_numbers_by_ids(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        bill_ids: list[UUID],
    ) -> dict[UUID, str]:
        if not bill_ids:
            return {}
        rows = await db.fetch(
            "SELECT id, bill_number FROM bills WHERE tenant_id = $1 AND id = ANY($2::uuid[])",
            tenant_id,
            bill_ids,
        )
        return {r["id"]: r["bill_number"] for r in rows}


daily_transactions_repository = DailyTransactionsRepository()
