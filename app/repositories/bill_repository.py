from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import asyncpg

from app.core.database import AsyncPGSession, RowModel, to_row_model, to_row_models


class BillRepository:

    # ============================================================
    # GET PRODUCT VARIANTS FOR BILLING (DETERMINISTIC LOCK ORDER)
    # ============================================================

    async def get_variants_for_billing(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        variant_ids: list[UUID],
    ) -> list[RowModel]:
        if not variant_ids:
            return []
        sorted_ids = sorted(variant_ids)
        rows = await db.fetch(
            """
            SELECT
                pv.*,
                p.id AS p_id,
                p.tenant_id AS p_tenant_id,
                p.category_id AS p_category_id,
                p.name AS p_name,
                p.description AS p_description,
                p.status AS p_status
            FROM product_variants pv
            JOIN products p ON p.id = pv.product_id
            WHERE pv.id = ANY($1::uuid[])
              AND pv.tenant_id = $2
              AND pv.status = 'ACTIVE'
            ORDER BY pv.id ASC
            FOR UPDATE OF pv
            """,
            sorted_ids,
            tenant_id,
        )
        results = []
        for r in rows:
            data = dict(r)
            prod = {}
            var = {}
            for k, v in data.items():
                if k.startswith("p_"):
                    prod[k[2:]] = v
                else:
                    var[k] = v
            vm = RowModel(var)
            vm.product = RowModel(prod) if prod.get("id") is not None else None
            results.append(vm)
        return results

    # ============================================================
    # BATCH LOAD FOR CANCELLATION (ELIMINATES N+1 LOOPS)
    # ============================================================

    async def get_variants_for_cancellation(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        variant_ids: list[UUID],
    ) -> dict[UUID, RowModel]:
        if not variant_ids:
            return {}
        sorted_ids = sorted(variant_ids)
        rows = await db.fetch(
            """
            SELECT * FROM product_variants
            WHERE id = ANY($1::uuid[]) AND tenant_id = $2
            ORDER BY id ASC
            FOR UPDATE
            """,
            sorted_ids,
            tenant_id,
        )
        return {r["id"]: RowModel(r) for r in rows}

    async def get_vegetables_for_cancellation(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        product_ids: list[UUID],
    ) -> dict[UUID, RowModel]:
        if not product_ids:
            return {}
        sorted_ids = sorted(product_ids)
        rows = await db.fetch(
            """
            SELECT * FROM vegetable_items
            WHERE tenant_id = $1 AND product_id = ANY($2::uuid[])
            ORDER BY product_id ASC
            FOR UPDATE
            """,
            tenant_id,
            sorted_ids,
        )
        return {r["product_id"]: RowModel(r) for r in rows}

    # ============================================================
    # CUSTOMER HELPERS
    # ============================================================

    async def get_customer_by_phone(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        phone: str,
        include_inactive: bool = False,
    ) -> RowModel | None:
        if include_inactive:
            row = await db.fetchrow(
                "SELECT * FROM customers WHERE tenant_id = $1 AND phone = $2 LIMIT 1",
                tenant_id,
                phone,
            )
        else:
            row = await db.fetchrow(
                "SELECT * FROM customers WHERE tenant_id = $1 AND phone = $2 AND status = 'ACTIVE' LIMIT 1",
                tenant_id,
                phone,
            )
        return to_row_model(row)

    async def create_customer(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        name: str,
        phone: str,
    ) -> RowModel:
        now = datetime.now(timezone.utc)
        row = await db.fetchrow(
            """
            INSERT INTO customers (id, tenant_id, name, phone, status, created_at, updated_at)
            VALUES ($1, $2, $3, $4, 'ACTIVE', $5, $5)
            RETURNING *
            """,
            uuid4(),
            tenant_id,
            name,
            phone,
            now,
        )
        return to_row_model(row)

    async def get_or_create_customer(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        name: str,
        phone: str,
    ) -> RowModel:
        customer = await self.get_customer_by_phone(
            db=db, tenant_id=tenant_id, phone=phone, include_inactive=True
        )
        if customer is not None:
            return customer

        try:
            async with db.transaction():
                customer = await self.create_customer(db, tenant_id, name, phone)
            return customer
        except asyncpg.UniqueViolationError:
            customer = await self.get_customer_by_phone(
                db=db, tenant_id=tenant_id, phone=phone, include_inactive=True
            )
            if customer is not None:
                return customer
            raise

    # ============================================================
    # ATOMIC BILL NUMBER GENERATION
    # ============================================================

    async def generate_next_bill_number(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
    ) -> str:
        next_num = None

        try:
            val = await db.fetchval(
                """
                INSERT INTO tenant_bill_counters (tenant_id, last_bill_number)
                VALUES ($1, 1)
                ON CONFLICT (tenant_id)
                DO UPDATE SET last_bill_number = tenant_bill_counters.last_bill_number + 1
                RETURNING last_bill_number
                """,
                tenant_id,
            )
            if isinstance(val, int):
                next_num = val
        except Exception:
            next_num = None

        if next_num is None:
            try:
                val = await db.fetchval(
                    """
                    UPDATE tenants
                    SET last_bill_number = COALESCE(last_bill_number, 0) + 1
                    WHERE id = $1
                    RETURNING last_bill_number
                    """,
                    tenant_id,
                )
                if isinstance(val, int):
                    next_num = val
            except Exception:
                next_num = None

        if next_num is None or not isinstance(next_num, int):
            latest = await self.get_latest_bill_number(db=db, tenant_id=tenant_id)
            if isinstance(latest, str):
                try:
                    next_num = int(latest.split("-")[-1]) + 1
                except Exception:
                    next_num = 1
            else:
                next_num = (latest or 0) + 1

        return f"BILL-{next_num:06d}"

    async def get_latest_bill_number(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
    ):
        val = await db.fetchval(
            "SELECT last_bill_number FROM tenants WHERE id = $1 LIMIT 1",
            tenant_id,
        )
        if val is not None and val > 0:
            return val

        return await db.fetchval(
            """
            SELECT MAX(CAST(SUBSTRING(bill_number FROM 6) AS INTEGER))
            FROM bills
            WHERE tenant_id = $1 AND bill_number LIKE 'BILL-%'
            """,
            tenant_id,
        )

    # ============================================================
    # CREATE BILL / ITEMS / PAYMENTS
    # ============================================================

    async def create_bill(
        self,
        db: AsyncPGSession,
        bill: dict | RowModel,
    ) -> RowModel:
        data = bill.to_dict() if isinstance(bill, RowModel) else dict(bill)
        bill_id = data.get("id") or uuid4()
        now = data.get("created_at") or datetime.now(timezone.utc)
        row = await db.fetchrow(
            """
            INSERT INTO bills (
                id, tenant_id, customer_id, bill_number,
                subtotal, discount_amount, tax_amount, total_amount,
                status, created_by, created_at, updated_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $11)
            RETURNING *
            """,
            bill_id,
            data["tenant_id"],
            data.get("customer_id"),
            data["bill_number"],
            data["subtotal"],
            data.get("discount_amount", Decimal("0.00")),
            data.get("tax_amount", Decimal("0.00")),
            data["total_amount"],
            data.get("status", "COMPLETED"),
            data.get("created_by"),
            now,
        )
        res = to_row_model(row)
        res.items = []
        res.payments = []
        res.customer = None
        return res

    async def create_bill_item(
        self,
        db: AsyncPGSession,
        bill_item: dict | RowModel,
    ) -> RowModel:
        items = await self.create_bill_items(db, [bill_item], flush=True)
        return items[0]

    async def create_bill_items(
        self,
        db: AsyncPGSession,
        bill_items: list[dict | RowModel],
        flush: bool = True,
    ) -> list[RowModel]:
        if not bill_items:
            return []
        now = datetime.now(timezone.utc)
        params = []
        results = []
        for item in bill_items:
            data = item.to_dict() if isinstance(item, RowModel) else dict(item)
            item_id = data.get("id") or uuid4()
            data["id"] = item_id
            data.setdefault("created_at", now)
            params.append((
                item_id,
                data["bill_id"],
                data.get("product_id"),
                data.get("product_variant_id"),
                data["item_name"],
                data["quantity"],
                data["unit_price"],
                data.get("offer_price"),
                data.get("discount_amount", Decimal("0.00")),
                data.get("tax_rate", Decimal("0.00")),
                data.get("tax_amount", Decimal("0.00")),
                data["line_total"],
                bool(data.get("is_custom_price", False)),
                bool(data.get("is_custom_product", False)),
                bool(data.get("is_vegetable", False)),
                now,
                now,
            ))
            results.append(RowModel(data))

        await db.executemany(
            """
            INSERT INTO bill_items (
                id, bill_id, product_id, product_variant_id, item_name,
                quantity, unit_price, offer_price, discount_amount,
                tax_rate, tax_amount, line_total,
                is_custom_price, is_custom_product, is_vegetable,
                created_at, updated_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17)
            """,
            params,
        )
        return results

    async def create_payment(
        self,
        db: AsyncPGSession,
        payment: dict | RowModel,
        flush: bool = True,
    ) -> RowModel:
        data = payment.to_dict() if isinstance(payment, RowModel) else dict(payment)
        pay_id = data.get("id") or uuid4()
        now = data.get("created_at") or datetime.now(timezone.utc)
        row = await db.fetchrow(
            """
            INSERT INTO payments (
                id, tenant_id, bill_id, amount, payment_method, status, created_by, created_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            RETURNING *
            """,
            pay_id,
            data["tenant_id"],
            data["bill_id"],
            data["amount"],
            data["payment_method"],
            data.get("status", "COMPLETED"),
            data.get("created_by"),
            now,
        )
        return to_row_model(row)

    # ============================================================
    # KADAN HELPERS
    # ============================================================

    async def get_kadan_account(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        customer_id: UUID,
        for_update: bool = False,
    ) -> RowModel | None:
        lock_clause = "FOR UPDATE" if for_update else ""
        row = await db.fetchrow(
            f"""
            SELECT * FROM kadan_accounts
            WHERE tenant_id = $1 AND customer_id = $2
            LIMIT 1
            {lock_clause}
            """,
            tenant_id,
            customer_id,
        )
        return to_row_model(row)

    async def get_kadan_details_for_bill(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        bill_id: UUID,
    ) -> RowModel | None:
        row = await db.fetchrow(
            """
            SELECT
                kt.*,
                ka.id AS ka_id,
                ka.outstanding_amount AS ka_outstanding_amount,
                ka.status AS ka_status
            FROM kadan_transactions kt
            JOIN kadan_accounts ka ON ka.id = kt.kadan_account_id
            WHERE kt.tenant_id = $1
              AND kt.bill_id = $2
              AND kt.transaction_type = 'CREDIT'
            ORDER BY kt.created_at DESC
            LIMIT 1
            """,
            tenant_id,
            bill_id,
        )
        if row is None:
            return None
        data = dict(row)
        ka_data = {
            "id": data.pop("ka_id"),
            "outstanding_amount": data.pop("ka_outstanding_amount"),
            "status": data.pop("ka_status"),
        }
        tx = RowModel(data)
        tx.kadan_account = RowModel(ka_data)
        return tx

    async def create_kadan_account(
        self,
        db: AsyncPGSession,
        kadan_account: dict | RowModel,
    ) -> RowModel:
        data = kadan_account.to_dict() if isinstance(kadan_account, RowModel) else dict(kadan_account)
        acc_id = data.get("id") or uuid4()
        now = datetime.now(timezone.utc)
        row = await db.fetchrow(
            """
            INSERT INTO kadan_accounts (id, tenant_id, customer_id, outstanding_amount, status, created_at, updated_at)
            VALUES ($1, $2, $3, $4, $5, $6, $6)
            RETURNING *
            """,
            acc_id,
            data["tenant_id"],
            data["customer_id"],
            data.get("outstanding_amount", Decimal("0.00")),
            data.get("status", "ACTIVE"),
            now,
        )
        return to_row_model(row)

    async def create_kadan_transaction(
        self,
        db: AsyncPGSession,
        transaction: dict | RowModel,
        flush: bool = True,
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

    async def update_stock(
        self,
        variant: RowModel,
        quantity: Decimal,
    ):
        variant.stock_quantity = Decimal(str(variant.stock_quantity)) - Decimal(str(quantity))
        return variant

    # ============================================================
    # HYDRATE BILLS (BATCHED, ZERO N+1)
    # ============================================================

    async def _hydrate_bills(
        self,
        db: AsyncPGSession,
        bill_rows: list,
    ) -> list[RowModel]:
        if not bill_rows:
            return []
        bills = []
        bill_ids = []
        customer_ids = set()
        for r in bill_rows:
            bm = RowModel(r)
            bm.items = []
            bm.payments = []
            bm.customer = None
            bills.append(bm)
            bill_ids.append(bm.id)
            if bm.customer_id is not None:
                customer_ids.add(bm.customer_id)

        item_rows = await db.fetch(
            "SELECT * FROM bill_items WHERE bill_id = ANY($1::uuid[]) ORDER BY created_at ASC",
            bill_ids,
        )
        items_by_bill: dict[UUID, list[RowModel]] = defaultdict(list)
        for ir in item_rows:
            items_by_bill[ir["bill_id"]].append(RowModel(ir))

        pay_rows = await db.fetch(
            "SELECT * FROM payments WHERE bill_id = ANY($1::uuid[]) ORDER BY created_at ASC",
            bill_ids,
        )
        pays_by_bill: dict[UUID, list[RowModel]] = defaultdict(list)
        for pr in pay_rows:
            pays_by_bill[pr["bill_id"]].append(RowModel(pr))

        cust_map: dict[UUID, RowModel] = {}
        if customer_ids:
            cust_rows = await db.fetch(
                "SELECT * FROM customers WHERE id = ANY($1::uuid[])",
                list(customer_ids),
            )
            cust_map = {cr["id"]: RowModel(cr) for cr in cust_rows}

        for b in bills:
            b.items = items_by_bill.get(b.id, [])
            b.payments = pays_by_bill.get(b.id, [])
            if b.customer_id is not None:
                b.customer = cust_map.get(b.customer_id)

        return bills

    async def get_bill_by_id(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        bill_id: UUID,
    ) -> RowModel | None:
        row = await db.fetchrow(
            "SELECT * FROM bills WHERE id = $1 AND tenant_id = $2 LIMIT 1",
            bill_id,
            tenant_id,
        )
        if row is None:
            return None
        hydrated = await self._hydrate_bills(db, [row])
        return hydrated[0]

    async def get_bill_by_number(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        bill_number: str,
    ) -> RowModel | None:
        row = await db.fetchrow(
            "SELECT * FROM bills WHERE tenant_id = $1 AND bill_number = $2 LIMIT 1",
            tenant_id,
            bill_number,
        )
        if row is None:
            return None
        hydrated = await self._hydrate_bills(db, [row])
        return hydrated[0]

    async def get_bills(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        limit: int = 50,
        offset: int = 0,
    ) -> list[RowModel]:
        rows = await db.fetch(
            """
            SELECT * FROM bills
            WHERE tenant_id = $1
            ORDER BY created_at DESC
            LIMIT $2 OFFSET $3
            """,
            tenant_id,
            limit,
            offset,
        )
        return await self._hydrate_bills(db, rows)

    async def get_date_summary_stats(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        start_date: datetime,
        end_date: datetime,
    ) -> dict:
        row = await db.fetchrow(
            """
            SELECT
                COUNT(id) AS total_bills,
                COALESCE(SUM(total_amount), 0.00) AS total_sales
            FROM bills
            WHERE tenant_id = $1
              AND status != 'CANCELLED'
              AND created_at >= $2
              AND created_at < $3
            """,
            tenant_id,
            start_date,
            end_date,
        )
        return {
            "total_bills": int(row["total_bills"] or 0),
            "total_sales": Decimal(str(row["total_sales"] or "0.00")),
        }

    async def get_bills_by_date_range(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        start_date: datetime,
        end_date: datetime,
    ) -> list[RowModel]:
        rows = await db.fetch(
            """
            SELECT * FROM bills
            WHERE tenant_id = $1
              AND created_at >= $2
              AND created_at < $3
            ORDER BY created_at DESC
            """,
            tenant_id,
            start_date,
            end_date,
        )
        return to_row_models(rows)


bill_repository = BillRepository()
