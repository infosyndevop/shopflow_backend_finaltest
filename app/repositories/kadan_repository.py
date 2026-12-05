from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

from app.core.database import AsyncPGSession, RowModel, to_row_model


class KadanRepository:

    async def get_kadan_summary(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
    ) -> dict:
        row = await db.fetchrow(
            """
            SELECT
                COALESCE(SUM(CASE WHEN status = 'ACTIVE' THEN outstanding_amount ELSE 0.00 END), 0.00) AS total_kadan_amount,
                COUNT(id) AS total_kadan_accounts,
                COUNT(CASE WHEN status = 'ACTIVE' AND outstanding_amount > 0 THEN id END) AS active_kadan_accounts,
                COUNT(CASE WHEN outstanding_amount <= 0 THEN id END) AS settled_kadan_accounts
            FROM kadan_accounts
            WHERE tenant_id = $1
            """,
            tenant_id,
        )
        total_kadan_amount = Decimal(str(row["total_kadan_amount"] or "0.00"))
        total_kadan_accounts = int(row["total_kadan_accounts"] or 0)
        active_kadan_accounts = int(row["active_kadan_accounts"] or 0)
        settled_kadan_accounts = int(row["settled_kadan_accounts"] or 0)

        return {
            "total_kadan_amount": total_kadan_amount,
            "total_customers_with_kadan": active_kadan_accounts,
            "total_kadan_accounts": total_kadan_accounts,
            "active_kadan_accounts": active_kadan_accounts,
            "settled_kadan_accounts": settled_kadan_accounts,
        }

    def _hydrate_account(self, row) -> RowModel:
        data = dict(row)
        cust = {}
        acc = {}
        for k, v in data.items():
            if k.startswith("c_"):
                cust[k[2:]] = v
            else:
                acc[k] = v
        account = RowModel(acc)
        account.customer = RowModel(cust) if cust.get("id") is not None else None
        return account

    async def get_accounts(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        limit: int = 50,
        offset: int = 0,
    ) -> list[RowModel]:
        rows = await db.fetch(
            """
            SELECT
                ka.*,
                c.id AS c_id,
                c.name AS c_name,
                c.phone AS c_phone
            FROM kadan_accounts ka
            JOIN customers c ON c.id = ka.customer_id
            WHERE ka.tenant_id = $1
            ORDER BY ka.outstanding_amount DESC
            LIMIT $2 OFFSET $3
            """,
            tenant_id,
            limit,
            offset,
        )
        return [self._hydrate_account(r) for r in rows]

    async def get_customer_account(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        customer_id: UUID,
        for_update: bool = False,
    ) -> RowModel | None:
        lock_clause = "FOR UPDATE OF ka" if for_update else ""
        row = await db.fetchrow(
            f"""
            SELECT
                ka.*,
                c.id AS c_id,
                c.name AS c_name,
                c.phone AS c_phone
            FROM kadan_accounts ka
            JOIN customers c ON c.id = ka.customer_id
            WHERE ka.tenant_id = $1 AND ka.customer_id = $2
            LIMIT 1
            {lock_clause}
            """,
            tenant_id,
            customer_id,
        )
        return self._hydrate_account(row) if row is not None else None

    def _hydrate_transaction(self, row) -> RowModel:
        data = dict(row)
        tx = {}
        acc = {}
        cust = {}
        bill = {}
        for k, v in data.items():
            if k.startswith("ka_"):
                acc[k[3:]] = v
            elif k.startswith("c_"):
                cust[k[2:]] = v
            elif k.startswith("b_"):
                bill[k[2:]] = v
            else:
                tx[k] = v
        tx_model = RowModel(tx)
        acc_model = RowModel(acc)
        acc_model.customer = RowModel(cust) if cust.get("id") is not None else None
        tx_model.kadan_account = acc_model
        tx_model.bill = RowModel(bill) if bill.get("id") is not None else None
        return tx_model

    async def get_customer_transactions(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        customer_id: UUID,
        limit: int = 50,
        offset: int = 0,
    ) -> list[RowModel]:
        rows = await db.fetch(
            """
            SELECT
                kt.*,
                ka.id AS ka_id,
                c.id AS c_id,
                c.name AS c_name,
                c.phone AS c_phone,
                b.id AS b_id,
                b.bill_number AS b_bill_number
            FROM kadan_transactions kt
            JOIN kadan_accounts ka ON kt.kadan_account_id = ka.id
            JOIN customers c ON ka.customer_id = c.id
            LEFT JOIN bills b ON kt.bill_id = b.id
            WHERE kt.tenant_id = $1
              AND ka.tenant_id = $1
              AND ka.customer_id = $2
            ORDER BY kt.created_at DESC
            LIMIT $3 OFFSET $4
            """,
            tenant_id,
            customer_id,
            limit,
            offset,
        )
        return [self._hydrate_transaction(r) for r in rows]

    async def get_transaction_by_id(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        transaction_id: UUID,
    ) -> RowModel | None:
        row = await db.fetchrow(
            """
            SELECT
                kt.*,
                ka.id AS ka_id,
                c.id AS c_id,
                c.name AS c_name,
                c.phone AS c_phone,
                b.id AS b_id,
                b.bill_number AS b_bill_number
            FROM kadan_transactions kt
            JOIN kadan_accounts ka ON kt.kadan_account_id = ka.id
            JOIN customers c ON ka.customer_id = c.id
            LEFT JOIN bills b ON kt.bill_id = b.id
            WHERE kt.id = $1
              AND kt.tenant_id = $2
              AND ka.tenant_id = $2
            LIMIT 1
            """,
            transaction_id,
            tenant_id,
        )
        return self._hydrate_transaction(row) if row is not None else None

    async def create_transaction(
        self,
        db: AsyncPGSession,
        transaction: dict | RowModel,
    ) -> RowModel:
        data = transaction.to_dict() if isinstance(transaction, RowModel) else dict(transaction)
        tx_id = data.get("id") or uuid4()
        now = data.get("created_at") or datetime.now(timezone.utc)
        row = await db.fetchrow(
            """
            INSERT INTO kadan_transactions (
                id, tenant_id, kadan_account_id, bill_id,
                transaction_type, amount, balance_after, notes, created_by, created_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
            RETURNING *
            """,
            tx_id,
            data["tenant_id"],
            data["kadan_account_id"],
            data.get("bill_id"),
            data["transaction_type"],
            data["amount"],
            data["balance_after"],
            data.get("notes"),
            data.get("created_by"),
            now,
        )
        return to_row_model(row)


kadan_repository = KadanRepository()
