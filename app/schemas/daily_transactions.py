from datetime import datetime
from decimal import Decimal
from typing import Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class DailyFinancialSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    report_date: str = Field(..., description="Reporting date in YYYY-MM-DD format")
    timezone: str = Field(default="Asia/Kolkata", description="Reporting timezone")
    total_bills: int = Field(..., description="Total count of all bills created on the date")
    completed_bills: int = Field(..., description="Count of completed (non-cancelled) bills")
    cancelled_bills: int = Field(..., description="Count of cancelled bills")
    gross_subtotal: Decimal = Field(..., description="Sum of subtotal for completed bills")
    total_discount: Decimal = Field(..., description="Sum of discount for completed bills")
    total_tax: Decimal = Field(..., description="Sum of GST/tax for completed bills")
    net_sales: Decimal = Field(..., description="Net sales total (subtotal + tax - discount) for completed bills")
    total_collected: Decimal = Field(..., description="Total actual cash/UPI money collected today across all completed payments")
    total_outstanding: Decimal = Field(..., description="Total outstanding customer credit on completed bills")
    total_cash: Decimal = Field(..., description="Total successful cash collected today")
    total_upi: Decimal = Field(..., description="Total successful UPI collected today")
    total_kadan_credit: Decimal = Field(..., description="Total actual Kadan credit created today from Kadan CREDIT transactions")
    total_kadan_repayment: Decimal = Field(default=Decimal("0.00"), description="Total Kadan repayments made today from Kadan DEBIT transactions")
    pending_payments_amount: Decimal = Field(default=Decimal("0.00"), description="Total amount of pending payments created today")
    failed_payments_amount: Decimal = Field(default=Decimal("0.00"), description="Total amount of failed payments created today")
    reversed_payments_amount: Decimal = Field(default=Decimal("0.00"), description="Total amount of reversed or refunded payments created today")
    cancelled_bill_amount: Decimal = Field(..., description="Total amount of cancelled bills")


class DailyBillItemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    item_id: UUID
    product_id: Optional[UUID] = None
    variant_id: Optional[UUID] = None
    item_name: str
    quantity: Decimal
    unit_price: Decimal
    offer_price: Optional[Decimal] = None
    discount: Decimal = Field(default=Decimal("0.00"), description="Historical line item discount")
    tax_rate: Decimal
    tax_amount: Decimal
    line_total: Decimal
    is_custom_price: bool
    is_custom_product: bool
    is_vegetable: bool


class DailyBillDetailResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    bill_id: UUID
    bill_number: str
    created_at: datetime
    status: str
    created_by: UUID
    employee_name: Optional[str] = None
    customer_id: Optional[UUID] = None
    customer_name: Optional[str] = None
    customer_phone: Optional[str] = None
    subtotal: Decimal
    discount: Decimal
    gst: Decimal
    total_amount: Decimal
    paid_amount: Decimal
    outstanding_amount: Decimal
    payment_method: str
    cancelled_at: Optional[datetime] = None
    cancelled_by: Optional[UUID] = None
    canceller_name: Optional[str] = None
    items: list[DailyBillItemResponse] = Field(default_factory=list)


class DailyPaymentDetailResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    payment_id: UUID
    bill_id: UUID
    bill_number: str
    amount: Decimal
    payment_method: str
    status: str
    created_by: UUID
    created_at: datetime
    updated_at: Optional[datetime] = None


class DailyKadanTransactionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    transaction_id: UUID
    kadan_account_id: UUID
    customer_id: UUID
    customer_name: str
    customer_phone: str
    bill_id: Optional[UUID] = None
    bill_number: Optional[str] = None
    transaction_type: str
    amount: Decimal
    balance_after: Decimal
    notes: Optional[str] = None
    created_by: UUID
    created_at: datetime


class DailyEmployeeSummaryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    employee_id: UUID
    employee_name: str
    bills_created: int = Field(..., description="Total bills created by employee on reporting date (including cancelled)")
    completed_bills: int = Field(default=0, description="Completed bills created by employee")
    cancelled_bills: int = Field(default=0, description="Cancelled bills created by employee")
    completed_sales: Decimal
    cash_collected: Decimal
    upi_collected: Decimal
    kadan_credit_created: Decimal


class DailyPaymentSummaryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    payment_method: str
    status: str
    total_amount: Decimal
    count: int


class DailyTransactionsReportResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    type: str = "success"
    summary: DailyFinancialSummary
    bills: list[DailyBillDetailResponse] = Field(default_factory=list)
    payments: list[DailyPaymentDetailResponse] = Field(default_factory=list)
    kadan_transactions: list[DailyKadanTransactionResponse] = Field(default_factory=list)
    employee_summary: list[DailyEmployeeSummaryResponse] = Field(default_factory=list)
    payment_summary: list[DailyPaymentSummaryResponse] = Field(default_factory=list)
