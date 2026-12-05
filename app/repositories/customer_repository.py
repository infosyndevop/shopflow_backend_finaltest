from decimal import Decimal
from uuid import UUID

from app.core.database import AsyncPGSession, RowModel, to_row_model, to_row_models


class CustomerRepository:

    async def get_customers(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        limit: int = 50,
        offset: int = 0,
    ) -> list[RowModel]:
        rows = await db.fetch(
            """
            SELECT * FROM customers
            WHERE tenant_id = $1 AND status = 'ACTIVE'
            ORDER BY created_at DESC
            LIMIT $2 OFFSET $3
            """,
            tenant_id,
            limit,
            offset,
        )
        return to_row_models(rows)

    async def get_customer_by_id(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        customer_id: UUID,
    ) -> RowModel | None:
        row = await db.fetchrow(
            """
            SELECT * FROM customers
            WHERE id = $1 AND tenant_id = $2 AND status = 'ACTIVE'
            LIMIT 1
            """,
            customer_id,
            tenant_id,
        )
        return to_row_model(row)

    async def get_customer_bill_count(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        customer_id: UUID,
    ) -> int:
        count = await db.fetchval(
            "SELECT COUNT(id) FROM bills WHERE tenant_id = $1 AND customer_id = $2",
            tenant_id,
            customer_id,
        )
        return int(count or 0)

    async def get_customer_total_purchase(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        customer_id: UUID,
    ) -> Decimal:
        total = await db.fetchval(
            """
            SELECT COALESCE(SUM(total_amount), 0.00)
            FROM bills
            WHERE tenant_id = $1 AND customer_id = $2 AND status != 'CANCELLED'
            """,
            tenant_id,
            customer_id,
        )
        return Decimal(str(total or "0.00"))

    async def get_customer_kadan_account(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        customer_id: UUID,
    ) -> RowModel | None:
        row = await db.fetchrow(
            """
            SELECT * FROM kadan_accounts
            WHERE tenant_id = $1 AND customer_id = $2
            LIMIT 1
            """,
            tenant_id,
            customer_id,
        )
        return to_row_model(row)

    async def get_customer_bills(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        customer_id: UUID,
        limit: int = 50,
        offset: int = 0,
    ) -> list[RowModel]:
        rows = await db.fetch(
            """
            SELECT * FROM bills
            WHERE tenant_id = $1 AND customer_id = $2
            ORDER BY created_at DESC
            LIMIT $3 OFFSET $4
            """,
            tenant_id,
            customer_id,
            limit,
            offset,
        )
        return to_row_models(rows)

    async def get_bill_paid_amount(
        self,
        db: AsyncPGSession,
        bill_id: UUID,
    ) -> Decimal:
        total = await db.fetchval(
            """
            SELECT COALESCE(SUM(amount), 0.00)
            FROM payments
            WHERE bill_id = $1 AND status = 'COMPLETED'
            """,
            bill_id,
        )
        return Decimal(str(total or "0.00"))

    async def get_customer_credit_bills(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        customer_id: UUID,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict]:
        rows = await db.fetch(
            """
            SELECT * FROM bills
            WHERE tenant_id = $1 AND customer_id = $2 AND status != 'CANCELLED'
            ORDER BY created_at DESC
            LIMIT $3 OFFSET $4
            """,
            tenant_id,
            customer_id,
            limit,
            offset,
        )
        bills = to_row_models(rows)
        if not bills:
            return []

        bill_ids = [b.id for b in bills]
        pay_rows = await db.fetch(
            """
            SELECT bill_id, COALESCE(SUM(amount), 0.00) AS paid
            FROM payments
            WHERE bill_id = ANY($1::uuid[]) AND status = 'COMPLETED'
            GROUP BY bill_id
            """,
            bill_ids,
        )
        paid_map = {r["bill_id"]: Decimal(str(r["paid"])) for r in pay_rows}

        credit_bills = []
        for bill in bills:
            paid_amount = paid_map.get(bill.id, Decimal("0.00"))
            credit_amount = Decimal(str(bill.total_amount)) - paid_amount
            if credit_amount > Decimal("0.00"):
                credit_bills.append(
                    {
                        "bill": bill,
                        "paid_amount": paid_amount,
                        "credit_amount": credit_amount,
                    }
                )
        return credit_bills


customer_repository = CustomerRepository()
