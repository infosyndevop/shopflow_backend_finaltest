from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from uuid import UUID

from fastapi import HTTPException, status

from app.core.database import AsyncPGSession
from app.repositories.kadan_repository import kadan_repository
from app.schemas.kadan import KadanPaymentCreate


class KadanService:

    @staticmethod
    def money(value: Decimal) -> Decimal:
        return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    async def get_summary(self, db: AsyncPGSession, tenant_id: UUID):
        return await kadan_repository.get_kadan_summary(db=db, tenant_id=tenant_id)

    async def get_accounts(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        limit: int,
        offset: int,
    ):
        accounts = await kadan_repository.get_accounts(
            db=db,
            tenant_id=tenant_id,
            limit=limit,
            offset=offset,
        )
        return [
            {
                "account_id": account.id,
                "customer_id": account.customer_id,
                "customer_name": account.customer.name,
                "customer_phone": account.customer.phone,
                "outstanding_amount": account.outstanding_amount or Decimal("0.00"),
                "status": account.status,
                "created_at": account.created_at,
            }
            for account in accounts
        ]

    async def get_customer_account(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        customer_id: UUID,
    ):
        account = await kadan_repository.get_customer_account(
            db=db,
            tenant_id=tenant_id,
            customer_id=customer_id,
        )
        if account is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Kadan account not found for this customer",
            )
        outstanding = account.outstanding_amount or Decimal("0.00")
        return {
            "account_id": account.id,
            "customer_id": account.customer_id,
            "customer_name": account.customer.name,
            "customer_phone": account.customer.phone,
            "total_kadan_amount": outstanding,
            "outstanding_amount": outstanding,
            "status": account.status,
            "created_at": account.created_at,
        }

    async def get_customer_transactions(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        customer_id: UUID,
        limit: int,
        offset: int,
    ):
        account = await kadan_repository.get_customer_account(
            db=db,
            tenant_id=tenant_id,
            customer_id=customer_id,
        )
        if account is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Kadan account not found for this customer",
            )

        transactions = await kadan_repository.get_customer_transactions(
            db=db,
            tenant_id=tenant_id,
            customer_id=customer_id,
            limit=limit,
            offset=offset,
        )

        response = []
        for transaction in transactions:
            acc = transaction.kadan_account
            customer = acc.customer
            bill_number = transaction.bill.bill_number if transaction.bill is not None else None
            response.append(
                {
                    "transaction_id": transaction.id,
                    "account_id": acc.id,
                    "customer_id": customer.id,
                    "customer_name": customer.name,
                    "customer_phone": customer.phone,
                    "transaction_type": transaction.transaction_type,
                    "amount": transaction.amount,
                    "balance_after": transaction.balance_after,
                    "bill_id": transaction.bill_id,
                    "bill_number": bill_number,
                    "notes": transaction.notes,
                    "created_by": transaction.created_by,
                    "created_at": transaction.created_at,
                }
            )
        return response

    async def get_transaction(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        transaction_id: UUID,
    ):
        transaction = await kadan_repository.get_transaction_by_id(
            db=db,
            tenant_id=tenant_id,
            transaction_id=transaction_id,
        )
        if transaction is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Kadan transaction not found",
            )

        acc = transaction.kadan_account
        customer = acc.customer
        bill_number = transaction.bill.bill_number if transaction.bill is not None else None

        return {
            "transaction_id": transaction.id,
            "account_id": acc.id,
            "customer_id": customer.id,
            "customer_name": customer.name,
            "customer_phone": customer.phone,
            "transaction_type": transaction.transaction_type,
            "amount": transaction.amount,
            "balance_after": transaction.balance_after,
            "bill_id": transaction.bill_id,
            "bill_number": bill_number,
            "notes": transaction.notes,
            "created_by": transaction.created_by,
            "created_at": transaction.created_at,
        }

    async def receive_payment(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        customer_id: UUID,
        user_id: UUID,
        data: KadanPaymentCreate,
    ):
        async with db.transaction():
            account = await kadan_repository.get_customer_account(
                db=db,
                tenant_id=tenant_id,
                customer_id=customer_id,
                for_update=True,
            )
            if account is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Kadan account not found for this customer",
                )

            current_balance = self.money(account.outstanding_amount or Decimal("0.00"))
            payment_amount = self.money(data.amount)

            if current_balance <= Decimal("0.00"):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Customer has no outstanding Kadan",
                )

            if payment_amount > current_balance:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Payment amount cannot be greater than outstanding Kadan of {current_balance}",
                )

            new_balance = self.money(current_balance - payment_amount)
            new_status = "SETTLED" if new_balance == Decimal("0.00") else "ACTIVE"

            await db.execute(
                """
                UPDATE kadan_accounts
                SET outstanding_amount = $1, status = $2, updated_at = $3
                WHERE id = $4 AND tenant_id = $5
                """,
                new_balance,
                new_status,
                datetime.now(timezone.utc),
                account.id,
                tenant_id,
            )

            notes = data.notes or "Kadan payment received"
            transaction = await kadan_repository.create_transaction(
                db=db,
                transaction={
                    "tenant_id": tenant_id,
                    "kadan_account_id": account.id,
                    "bill_id": None,
                    "transaction_type": "DEBIT",
                    "amount": payment_amount,
                    "balance_after": new_balance,
                    "notes": notes,
                    "created_by": user_id,
                },
            )

            from app.services.audit_service import log as audit_log
            await audit_log(
                db=db,
                tenant_id=tenant_id,
                user_id=user_id,
                action="KADAN_PAYMENT",
                entity_type="kadan_transaction",
                entity_id=transaction.id,
                description=f"Received Kadan payment of {payment_amount}",
                new_values={"amount": str(payment_amount), "method": data.payment_method},
            )

        return {
            "transaction_id": transaction.id,
            "customer_id": customer_id,
            "account_id": account.id,
            "previous_outstanding": current_balance,
            "paid_amount": payment_amount,
            "remaining_outstanding": new_balance,
            "payment_method": data.payment_method,
            "notes": notes,
            "created_at": transaction.created_at,
        }


kadan_service = KadanService()
