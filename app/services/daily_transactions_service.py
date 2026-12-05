import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import HTTPException, status

from app.core.database import AsyncPGSession, RowModel
from app.repositories.daily_transactions_repository import daily_transactions_repository
from app.schemas.daily_transactions import (
    DailyBillDetailResponse,
    DailyBillItemResponse,
    DailyEmployeeSummaryResponse,
    DailyFinancialSummary,
    DailyKadanTransactionResponse,
    DailyPaymentDetailResponse,
    DailyPaymentSummaryResponse,
    DailyTransactionsReportResponse,
)

MONEY_ZERO = Decimal("0.00")
MONEY_QUANT = Decimal("0.01")
KOLKATA_TZ = ZoneInfo("Asia/Kolkata")
DATE_REGEX = re.compile(r"^\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])$")


def derive_bill_payment_method(
    payments: list[RowModel],
    outstanding: Decimal,
    total: Decimal,
) -> str:
    """
    Deterministically derive the payment method string from recorded payments and credit.
    Handles CASH, UPI, KADAN, split payments, and edge zero-total discount bills.
    """
    completed_payments = [
        p for p in payments if (p.status or "").strip().upper() in ("COMPLETED", "SUCCESS")
    ]
    methods: list[str] = []
    for p in completed_payments:
        m = (p.payment_method or "").strip().upper()
        if m and m not in methods:
            methods.append(m)

    if outstanding > MONEY_ZERO and "KADAN" not in methods:
        methods.append("KADAN")

    if not methods:
        return "CASH" if total == MONEY_ZERO else "UNPAID"

    return ", ".join(methods) if len(methods) > 1 else methods[0]


class DailyTransactionsService:
    """
    Service layer for Daily Transaction Reporting.
    Strictly eliminates N+1 queries by stitching batch-loaded entities in Python memory.
    Ensures strict tenant isolation, exact financial reconciliation, and separation
    of daily sales and daily payment collections.
    """

    async def get_daily_transactions_report(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        date_str: str,
    ) -> DailyTransactionsReportResponse:
        # ============================================================
        # 1. STRICT DATE VALIDATION & TIMEZONE CONVERSION
        # ============================================================
        if not date_str or not DATE_REGEX.match(date_str):
            raise HTTPException(
                status_code=422,
                detail=f"Invalid date format '{date_str}'. Expected zero-padded YYYY-MM-DD.",
            )

        try:
            report_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid calendar date '{date_str}'.",
            )

        # Convert Asia/Kolkata calendar day boundaries into UTC
        start_local = datetime(
            report_date.year, report_date.month, report_date.day, 0, 0, 0, tzinfo=KOLKATA_TZ
        )
        end_local = start_local + timedelta(days=1)

        start_utc = start_local.astimezone(timezone.utc)
        end_utc = end_local.astimezone(timezone.utc)

        # ============================================================
        # 2. BATCH DATA RETRIEVAL (NO N+1 QUERIES)
        # ============================================================
        # Dataset 1: Daily Sales (bills created in reporting window)
        bills = await daily_transactions_repository.get_bills_in_period(
            db=db,
            tenant_id=tenant_id,
            start_utc=start_utc,
            end_utc=end_utc,
        )

        bill_ids = [b.id for b in bills]
        bill_map = {b.id: b for b in bills}

        # Query 2: Batch fetch bill items for today's bills
        items = await daily_transactions_repository.get_bill_items_for_bills(
            db=db,
            bill_ids=bill_ids,
        )
        items_by_bill: dict[UUID, list] = defaultdict(list)
        for item in items:
            items_by_bill[item.bill_id].append(item)

        # Dataset 2: Daily Payment Collections (all payments created today)
        daily_payments = await daily_transactions_repository.get_payments_in_period(
            db=db,
            tenant_id=tenant_id,
            start_utc=start_utc,
            end_utc=end_utc,
        )

        # Also load payments specifically tied to today's bills to compute bill-level paid amounts
        bill_payments = await daily_transactions_repository.get_payments_for_bills(
            db=db,
            tenant_id=tenant_id,
            bill_ids=bill_ids,
        )
        payments_by_bill: dict[UUID, list] = defaultdict(list)
        for payment in bill_payments:
            payments_by_bill[payment.bill_id].append(payment)

        # Query 4: Batch fetch Kadan transactions on the requested date
        kadan_txs = await daily_transactions_repository.get_kadan_transactions_in_period(
            db=db,
            tenant_id=tenant_id,
            start_utc=start_utc,
            end_utc=end_utc,
        )

        # Query 5: Batch fetch Kadan accounts referenced by the transactions
        account_ids = list({tx.kadan_account_id for tx in kadan_txs})
        kadan_accounts = await daily_transactions_repository.get_kadan_accounts_by_ids(
            db=db,
            tenant_id=tenant_id,
            account_ids=account_ids,
        )
        account_map = {acc.id: acc for acc in kadan_accounts}

        # Query 6: Batch fetch all Customers (from bills + kadan accounts)
        customer_ids_set = {b.customer_id for b in bills if b.customer_id is not None}
        for acc in kadan_accounts:
            if acc.customer_id is not None:
                customer_ids_set.add(acc.customer_id)

        customers = await daily_transactions_repository.get_customers_by_ids(
            db=db,
            tenant_id=tenant_id,
            customer_ids=list(customer_ids_set),
        )
        customer_map = {c.id: c for c in customers}

        # Query 7: Batch fetch all Users (employees from bills, kadan txs, and daily payments)
        user_ids_set = {b.created_by for b in bills if b.created_by is not None}
        for b in bills:
            if b.cancelled_by is not None:
                user_ids_set.add(b.cancelled_by)
        for tx in kadan_txs:
            if tx.created_by is not None:
                user_ids_set.add(tx.created_by)
        for p in daily_payments:
            if p.created_by is not None:
                user_ids_set.add(p.created_by)

        users = await daily_transactions_repository.get_users_by_ids(
            db=db,
            tenant_id=tenant_id,
            user_ids=list(user_ids_set),
        )
        user_map = {u.id: u for u in users}

        # Query 8: Fetch bill numbers for older bills referenced by Kadan repayments or daily payments
        older_bill_ids = list({
            tx.bill_id
            for tx in kadan_txs
            if tx.bill_id is not None and tx.bill_id not in bill_map
        } | {
            p.bill_id
            for p in daily_payments
            if p.bill_id is not None and p.bill_id not in bill_map
        })

        older_bill_number_map: dict[UUID, str] = {}
        if older_bill_ids:
            older_bill_number_map = await daily_transactions_repository.get_bill_numbers_by_ids(
                db=db,
                tenant_id=tenant_id,
                bill_ids=older_bill_ids,
            )

        # Combined bill number lookup map
        all_bill_number_map = {b.id: b.bill_number for b in bills}
        all_bill_number_map.update(older_bill_number_map)

        # ============================================================
        # 3. FINANCIAL CALCULATIONS & AGGREGATIONS
        # ============================================================
        total_bills = len(bills)
        completed_bills_count = 0
        cancelled_bills_count = 0

        gross_subtotal = MONEY_ZERO
        total_discount = MONEY_ZERO
        total_tax = MONEY_ZERO
        net_sales = MONEY_ZERO
        total_outstanding = MONEY_ZERO
        cancelled_bill_amount = MONEY_ZERO

        bill_detail_responses: list[DailyBillDetailResponse] = []

        # Employee summary tracking
        emp_stats: dict[UUID, dict] = defaultdict(
            lambda: {
                "bills_created": 0,
                "completed_bills": 0,
                "cancelled_bills": 0,
                "completed_sales": MONEY_ZERO,
                "cash_collected": MONEY_ZERO,
                "upi_collected": MONEY_ZERO,
                "kadan_credit_created": MONEY_ZERO,
            }
        )

        for bill in bills:
            is_cancelled = bill.status == "CANCELLED"
            this_bill_payments = payments_by_bill.get(bill.id, [])
            this_completed_payments = [
                p for p in this_bill_payments if (p.status or "").strip().upper() in ("COMPLETED", "SUCCESS")
            ]

            paid_amount = sum(
                (p.amount for p in this_completed_payments),
                MONEY_ZERO,
            ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

            outstanding_amount = max(
                bill.total_amount - paid_amount,
                MONEY_ZERO,
            ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

            payment_method_str = derive_bill_payment_method(
                payments=this_bill_payments,
                outstanding=outstanding_amount,
                total=bill.total_amount,
            )

            # Customer info
            cust = customer_map.get(bill.customer_id) if bill.customer_id else None
            employee = user_map.get(bill.created_by)
            canceller = user_map.get(bill.cancelled_by) if bill.cancelled_by else None

            # Bill items
            line_item_responses: list[DailyBillItemResponse] = []
            for item in items_by_bill.get(bill.id, []):
                line_item_responses.append(
                    DailyBillItemResponse(
                        item_id=item.id,
                        product_id=item.product_id,
                        variant_id=item.product_variant_id,
                        item_name=item.item_name,
                        quantity=item.quantity,
                        unit_price=item.unit_price,
                        offer_price=item.offer_price,
                        discount=item.discount_amount or MONEY_ZERO,
                        tax_rate=item.tax_rate or MONEY_ZERO,
                        tax_amount=item.tax_amount or MONEY_ZERO,
                        line_total=item.line_total,
                        is_custom_price=item.is_custom_price,
                        is_custom_product=item.is_custom_product,
                        is_vegetable=item.is_vegetable,
                    )
                )

            bill_detail_responses.append(
                DailyBillDetailResponse(
                    bill_id=bill.id,
                    bill_number=bill.bill_number,
                    created_at=bill.created_at,
                    status=bill.status,
                    created_by=bill.created_by,
                    employee_name=employee.name if employee else "Unknown",
                    customer_id=bill.customer_id,
                    customer_name=cust.name if cust else None,
                    customer_phone=cust.phone if cust else None,
                    subtotal=bill.subtotal,
                    discount=bill.discount_amount,
                    gst=bill.tax_amount,
                    total_amount=bill.total_amount,
                    paid_amount=paid_amount,
                    outstanding_amount=outstanding_amount,
                    payment_method=payment_method_str,
                    cancelled_at=bill.cancelled_at,
                    cancelled_by=bill.cancelled_by,
                    canceller_name=canceller.name if canceller else None,
                    items=line_item_responses,
                )
            )

            # Financial summary & employee metrics for bills
            if bill.created_by:
                e_stat = emp_stats[bill.created_by]
                e_stat["bills_created"] += 1
                if is_cancelled:
                    e_stat["cancelled_bills"] += 1
                else:
                    e_stat["completed_bills"] += 1
                    e_stat["completed_sales"] += bill.total_amount

            if is_cancelled:
                cancelled_bills_count += 1
                cancelled_bill_amount += bill.total_amount
            else:
                completed_bills_count += 1
                gross_subtotal += bill.subtotal
                total_discount += bill.discount_amount
                total_tax += bill.tax_amount
                net_sales += bill.total_amount
                total_outstanding += outstanding_amount

        # ============================================================
        # 4. DAILY PAYMENT COLLECTIONS BREAKDOWN (DATASET 2)
        # ============================================================
        total_collected = MONEY_ZERO
        total_cash = MONEY_ZERO
        total_upi = MONEY_ZERO
        pending_payments_amount = MONEY_ZERO
        failed_payments_amount = MONEY_ZERO
        reversed_payments_amount = MONEY_ZERO

        payment_detail_responses: list[DailyPaymentDetailResponse] = []
        payment_summary_map: dict[tuple[str, str], dict] = defaultdict(
            lambda: {"total_amount": MONEY_ZERO, "count": 0}
        )

        for p in daily_payments:
            bill_num = all_bill_number_map.get(p.bill_id, "UNKNOWN")
            st = (p.status or "").strip().upper()
            amt = p.amount or MONEY_ZERO
            method = (p.payment_method or "").strip().upper()

            payment_detail_responses.append(
                DailyPaymentDetailResponse(
                    payment_id=p.id,
                    bill_id=p.bill_id,
                    bill_number=bill_num,
                    amount=amt,
                    payment_method=method,
                    status=st,
                    created_by=p.created_by,
                    created_at=p.created_at,
                    updated_at=p.updated_at or p.created_at,
                )
            )

            # Summarize by (method, status)
            summary_key = (method, st)
            payment_summary_map[summary_key]["total_amount"] += amt
            payment_summary_map[summary_key]["count"] += 1

            # Only completed/successful payments count toward money collected
            if st in ("COMPLETED", "SUCCESS"):
                total_collected += amt
                if method == "CASH":
                    total_cash += amt
                elif method == "UPI":
                    total_upi += amt

                # Attribute collections to employee
                if p.created_by:
                    e_stat = emp_stats[p.created_by]
                    if method == "CASH":
                        e_stat["cash_collected"] += amt
                    elif method == "UPI":
                        e_stat["upi_collected"] += amt
            elif st == "PENDING":
                pending_payments_amount += amt
            elif st == "FAILED":
                failed_payments_amount += amt
            elif st in ("REVERSED", "CANCELLED", "REFUNDED"):
                reversed_payments_amount += amt

        payment_summary_responses = [
            DailyPaymentSummaryResponse(
                payment_method=method,
                status=st,
                total_amount=data["total_amount"],
                count=data["count"],
            )
            for (method, st), data in sorted(payment_summary_map.items())
        ]

        # ============================================================
        # 5. KADAN TRANSACTION DETAILS & INDEPENDENT RECONCILIATION
        # ============================================================
        total_kadan_credit = MONEY_ZERO
        total_kadan_repayment = MONEY_ZERO
        kadan_detail_responses: list[DailyKadanTransactionResponse] = []

        for tx in kadan_txs:
            acc = account_map.get(tx.kadan_account_id)
            cust = customer_map.get(acc.customer_id) if acc else None
            bill_num = all_bill_number_map.get(tx.bill_id) if tx.bill_id else None

            amt = tx.amount or MONEY_ZERO
            tx_type = (tx.transaction_type or "").strip().upper()

            if tx_type == "CREDIT":
                total_kadan_credit += amt
                if tx.created_by:
                    emp_stats[tx.created_by]["kadan_credit_created"] += amt
            elif tx_type == "DEBIT":
                total_kadan_repayment += amt

            kadan_detail_responses.append(
                DailyKadanTransactionResponse(
                    transaction_id=tx.id,
                    kadan_account_id=tx.kadan_account_id,
                    customer_id=cust.id if cust else (acc.customer_id if acc else UUID(int=0)),
                    customer_name=cust.name if cust else "Unknown Customer",
                    customer_phone=cust.phone if cust else "",
                    bill_id=tx.bill_id,
                    bill_number=bill_num,
                    transaction_type=tx.transaction_type,
                    amount=amt,
                    balance_after=tx.balance_after,
                    notes=tx.notes,
                    created_by=tx.created_by,
                    created_at=tx.created_at,
                )
            )

        # ============================================================
        # 6. EMPLOYEE SUMMARY
        # ============================================================
        employee_summary_responses: list[DailyEmployeeSummaryResponse] = []
        for emp_id, stats in sorted(emp_stats.items(), key=lambda x: x[1]["completed_sales"], reverse=True):
            emp_user = user_map.get(emp_id)
            employee_summary_responses.append(
                DailyEmployeeSummaryResponse(
                    employee_id=emp_id,
                    employee_name=emp_user.name if emp_user else "Unknown Employee",
                    bills_created=stats["bills_created"],
                    completed_bills=stats["completed_bills"],
                    cancelled_bills=stats["cancelled_bills"],
                    completed_sales=stats["completed_sales"],
                    cash_collected=stats["cash_collected"],
                    upi_collected=stats["upi_collected"],
                    kadan_credit_created=stats["kadan_credit_created"],
                )
            )

        # ============================================================
        # 7. FINAL RESPONSE ASSEMBLY
        # ============================================================
        financial_summary = DailyFinancialSummary(
            report_date=date_str,
            timezone="Asia/Kolkata",
            total_bills=total_bills,
            completed_bills=completed_bills_count,
            cancelled_bills=cancelled_bills_count,
            gross_subtotal=gross_subtotal,
            total_discount=total_discount,
            total_tax=total_tax,
            net_sales=net_sales,
            total_collected=total_collected,
            total_outstanding=total_outstanding,
            total_cash=total_cash,
            total_upi=total_upi,
            total_kadan_credit=total_kadan_credit,
            total_kadan_repayment=total_kadan_repayment,
            pending_payments_amount=pending_payments_amount,
            failed_payments_amount=failed_payments_amount,
            reversed_payments_amount=reversed_payments_amount,
            cancelled_bill_amount=cancelled_bill_amount,
        )

        return DailyTransactionsReportResponse(
            type="success",
            summary=financial_summary,
            bills=bill_detail_responses,
            payments=payment_detail_responses,
            kadan_transactions=kadan_detail_responses,
            employee_summary=employee_summary_responses,
            payment_summary=payment_summary_responses,
        )


daily_transactions_service = DailyTransactionsService()
