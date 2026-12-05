from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from app.core.database import AsyncPGSession, RowModel


class ReportRepository:

    async def get_bills_for_period(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        start_date: datetime,
        end_date: datetime,
    ) -> list[RowModel]:
        rows = await db.fetch(
            """
            SELECT * FROM bills
            WHERE tenant_id = $1 AND created_at >= $2 AND created_at < $3
            ORDER BY created_at DESC
            """,
            tenant_id,
            start_date,
            end_date,
        )
        if not rows:
            return []

        bills = []
        bill_ids = []
        customer_ids = set()
        for r in rows:
            bm = RowModel(r)
            bm.payments = []
            bm.customer = None
            bills.append(bm)
            bill_ids.append(bm.id)
            if bm.customer_id is not None:
                customer_ids.add(bm.customer_id)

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
            b.payments = pays_by_bill.get(b.id, [])
            if b.customer_id is not None:
                b.customer = cust_map.get(b.customer_id)

        return bills

    async def get_kadan_transactions_for_period(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        start_date: datetime,
        end_date: datetime,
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
            JOIN kadan_accounts ka ON ka.id = kt.kadan_account_id
            JOIN customers c ON c.id = ka.customer_id
            LEFT JOIN bills b ON b.id = kt.bill_id
            WHERE kt.tenant_id = $1 AND kt.created_at >= $2 AND kt.created_at < $3
            ORDER BY kt.created_at DESC
            """,
            tenant_id,
            start_date,
            end_date,
        )
        results = []
        for r in rows:
            data = dict(r)
            ka_id = data.pop("ka_id")
            c_id = data.pop("c_id")
            c_name = data.pop("c_name")
            c_phone = data.pop("c_phone")
            b_id = data.pop("b_id")
            b_bill_number = data.pop("b_bill_number")

            tx = RowModel(data)
            acc = RowModel({"id": ka_id, "customer_id": c_id})
            acc.customer = RowModel({"id": c_id, "name": c_name, "phone": c_phone})
            tx.kadan_account = acc
            tx.bill = RowModel({"id": b_id, "bill_number": b_bill_number}) if b_id is not None else None
            results.append(tx)
        return results

    async def get_current_kadan_accounts(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        customer_ids: list[UUID],
    ) -> list[RowModel]:
        if not customer_ids:
            return []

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
              AND ka.customer_id = ANY($2::uuid[])
              AND ka.status = 'ACTIVE'
            """,
            tenant_id,
            customer_ids,
        )
        results = []
        for r in rows:
            data = dict(r)
            c_id = data.pop("c_id")
            c_name = data.pop("c_name")
            c_phone = data.pop("c_phone")
            acc = RowModel(data)
            acc.customer = RowModel({"id": c_id, "name": c_name, "phone": c_phone})
            results.append(acc)
        return results

    async def get_most_sold_variant_for_period(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        start_date: datetime,
        end_date: datetime,
    ) -> dict | None:
        row = await db.fetchrow(
            """
            SELECT
                bi.product_variant_id AS variant_id,
                bi.product_id AS product_id,
                p.name AS product_name,
                pv.package_quantity AS package_quantity,
                pv.unit AS unit,
                pv.barcode AS barcode,
                pv.sku AS sku,
                SUM(bi.quantity) AS total_quantity_sold,
                SUM(bi.line_total) AS total_sales_value
            FROM bill_items bi
            JOIN bills b ON bi.bill_id = b.id
            JOIN products p ON bi.product_id = p.id
            JOIN product_variants pv ON bi.product_variant_id = pv.id
            WHERE b.tenant_id = $1
              AND b.status = 'COMPLETED'
              AND b.created_at >= $2
              AND b.created_at < $3
              AND bi.product_variant_id IS NOT NULL
              AND bi.product_id IS NOT NULL
            GROUP BY
                bi.product_variant_id,
                bi.product_id,
                p.name,
                pv.package_quantity,
                pv.unit,
                pv.barcode,
                pv.sku
            ORDER BY
                total_quantity_sold DESC,
                total_sales_value DESC,
                p.name ASC,
                bi.product_variant_id ASC
            LIMIT 1
            """,
            tenant_id,
            start_date,
            end_date,
        )
        if row is None:
            return None

        total_qty = Decimal(str(row["total_quantity_sold"]))
        total_sales = Decimal(str(row["total_sales_value"]))
        avg_price = (total_sales / total_qty).quantize(Decimal("0.01")) if total_qty else Decimal("0.00")

        return {
            "variant_id": row["variant_id"],
            "product_id": row["product_id"],
            "product_name": row["product_name"],
            "package_quantity": Decimal(str(row["package_quantity"])),
            "unit": row["unit"],
            "barcode": row["barcode"],
            "sku": row["sku"],
            "quantity_sold": total_qty,
            "total_sales_value": total_sales,
            "average_selling_price": avg_price,
        }

    async def get_most_sold_variant_overall(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        start_date: datetime,
        end_date: datetime,
    ) -> dict | None:
        return await self.get_most_sold_variant_for_period(
            db=db,
            tenant_id=tenant_id,
            start_date=start_date,
            end_date=end_date,
        )


report_repository = ReportRepository()
