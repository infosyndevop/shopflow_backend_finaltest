from datetime import datetime
from decimal import Decimal
from typing import Optional
from uuid import UUID

from pydantic import (
    BaseModel,
    Field,
    field_validator,
    model_validator,
)


class BillItemCreate(BaseModel):
    # ----------------------------------------------------------------
    # Registered-product fields
    # ----------------------------------------------------------------
    variant_id: Optional[UUID] = Field(
        default=None,
        description=(
            "UUID of an existing ProductVariant. "
            "Required for registered-product lines. "
            "Must be omitted (or null) for custom-product lines."
        ),
    )

    quantity: Decimal = Field(..., gt=0)

    custom_unit_price: Optional[Decimal] = Field(
        default=None,
        gt=0,
        description=(
            "Optional custom selling price for a REGISTERED product. "
            "When provided, this price is used as-is with no GST added. "
            "When null/omitted, the database price and normal GST logic apply. "
            "Must NOT be used together with custom_product_name / custom_mrp."
        ),
    )

    # ----------------------------------------------------------------
    # Custom-product fields
    # ----------------------------------------------------------------
    custom_product_name: Optional[str] = Field(
        default=None,
        max_length=200,
        description=(
            "Name of a manually entered product that does not exist in the "
            "product catalogue. Required when billing a custom product."
        ),
    )

    custom_mrp: Optional[Decimal] = Field(
        default=None,
        gt=0,
        max_digits=12,
        decimal_places=2,
        description=(
            "Final selling price per unit for a custom product. "
            "Treated as the total unit price (no GST will be added). "
            "Required when billing a custom product."
        ),
    )

    # ----------------------------------------------------------------
    # Validation
    # ----------------------------------------------------------------

    @field_validator("custom_product_name")
    @classmethod
    def _clean_custom_product_name(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("custom_product_name cannot be empty or whitespace.")
        return value

    @model_validator(mode="after")
    def _validate_line_type(self) -> "BillItemCreate":
        has_variant = self.variant_id is not None
        has_name = self.custom_product_name is not None
        has_mrp = self.custom_mrp is not None
        has_custom_price = self.custom_unit_price is not None

        # Exactly one line type must be supplied.
        if has_variant and (has_name or has_mrp):
            raise ValueError(
                "A bill line cannot mix a registered product (variant_id) "
                "with custom product fields (custom_product_name / custom_mrp)."
            )

        if not has_variant and not has_name and not has_mrp:
            raise ValueError(
                "Each bill line must supply either a variant_id (registered product) "
                "or custom_product_name + custom_mrp (custom product)."
            )

        # Custom-product specific rules.
        if not has_variant:
            if has_name and not has_mrp:
                raise ValueError(
                    "custom_mrp is required when custom_product_name is supplied."
                )
            if has_mrp and not has_name:
                raise ValueError(
                    "custom_product_name is required when custom_mrp is supplied."
                )
            if has_custom_price:
                raise ValueError(
                    "custom_unit_price cannot be used together with a custom product. "
                    "Use custom_mrp instead."
                )

        return self


class BillCreate(BaseModel):
    customer_name: str | None = Field(
        default=None, min_length=1, max_length=150
    )
    customer_phone: str | None = Field(
        default=None, min_length=1, max_length=20
    )
    items: list[BillItemCreate] = Field(..., min_length=1)
    discount_amount: Decimal = Field(
        default=Decimal("0.00"), ge=0
    )
    paid_amount: Decimal = Field(..., ge=0)
    payment_method: str = Field(
        ..., min_length=1, max_length=20
    )

    @field_validator("customer_name")
    @classmethod
    def validate_customer_name(cls, value):
        if value is None:
            return None
        value = value.strip()
        return value or None

    @field_validator("customer_phone")
    @classmethod
    def validate_customer_phone(cls, value):
        if value is None:
            return None

        value = (
            value.strip()
            .replace(" ", "")
            .replace("-", "")
        )

        if value.startswith("+91"):
            value = value[3:]

        return value or None

    @field_validator("discount_amount")
    @classmethod
    def validate_discount_amount(cls, value):
        value = Decimal(str(value))
        if value < Decimal("0.00"):
            raise ValueError(
                "Discount amount cannot be negative."
            )
        return value.quantize(Decimal("0.01"))

    @field_validator("payment_method")
    @classmethod
    def validate_payment_method(cls, value):
        value = value.strip().upper()
        allowed_methods = {"CASH", "UPI", "KADAN"}

        if value not in allowed_methods:
            raise ValueError(
                "Payment method must be CASH, UPI, or KADAN"
            )

        return value

    @model_validator(mode="after")
    def validate_payment_combination(self):
        if (
            self.payment_method == "KADAN"
            and self.paid_amount != Decimal("0")
        ):
            raise ValueError(
                "KADAN payment method requires paid_amount to be 0"
            )

        return self


class BillCreateResponseData(BaseModel):
    bill_id: UUID
    bill_number: str
    subtotal: Decimal
    discount_amount: Decimal
    tax_amount: Decimal
    total_amount: Decimal
    paid_amount: Decimal
    kadan_amount: Decimal
    payment_method: str
    created_at: datetime


class BillCreateResponse(BaseModel):
    type: str
    message: str
    data: BillCreateResponseData


class BillItemResponse(BaseModel):
    id: UUID
    bill_id: UUID
    product_id: UUID | None
    product_variant_id: UUID | None
    item_name: str
    quantity: Decimal
    unit_price: Decimal
    offer_price: Decimal | None = None
    discount_amount: Decimal
    tax_rate: Decimal
    tax_amount: Decimal
    line_total: Decimal
    is_custom_price: bool = False
    is_custom_product: bool = False
    is_vegetable: bool = False
    created_at: datetime

    model_config = {"from_attributes": True}


class PaymentResponse(BaseModel):
    id: UUID
    bill_id: UUID
    amount: Decimal
    payment_method: str
    status: str
    created_by: UUID
    created_at: datetime
    updated_at: datetime | None

    model_config = {"from_attributes": True}


class KadanSummary(BaseModel):
    # Keep the existing fields for frontend compatibility.
    paid_amount: Decimal
    kadan_amount: Decimal
    outstanding_amount: Decimal

    # Details of the CREDIT transaction linked to this bill.
    transaction_id: UUID | None = None
    account_id: UUID | None = None
    transaction_type: str | None = None
    balance_after_transaction: Decimal | None = None
    notes: str | None = None
    created_at: datetime | None = None


class BillCustomerResponse(BaseModel):
    id: UUID
    name: str
    phone: str

    model_config = {"from_attributes": True}


class BillResponse(BaseModel):
    id: UUID
    tenant_id: UUID
    customer_id: UUID | None
    bill_number: str
    subtotal: Decimal
    discount_amount: Decimal
    tax_amount: Decimal
    total_amount: Decimal
    status: str
    created_by: UUID
    created_at: datetime
    updated_at: datetime
    cancelled_by: UUID | None = None
    cancelled_at: datetime | None = None

    items: list[BillItemResponse]
    payments: list[PaymentResponse]
    customer: BillCustomerResponse | None = None
    kadan: KadanSummary | None = None

    model_config = {"from_attributes": True}


class MonthSummary(BaseModel):
    total_bills: int
    total_sales: Decimal


class DateSummary(BaseModel):
    total_bills: int
    total_sales: Decimal


class DateSummaryBillResponse(BaseModel):
    id: UUID
    bill_number: str
    total_amount: Decimal
    status: str
    created_at: datetime

    model_config = {"from_attributes": True}


class DateSummaryResponse(BaseModel):
    date: str
    month: str
    month_summary: MonthSummary
    date_summary: DateSummary
    bills: list[DateSummaryBillResponse]


class BillDeleteRestoredItem(BaseModel):
    type: str
    name: str
    variant_id: str | None = None
    product_id: str | None = None
    quantity_restored: str | None = None
    weight_restored: str | None = None
    stock_after: str | None = None
    stock_kg_after: str | None = None


class BillDeleteKadanReversal(BaseModel):
    account_id: str
    reversed_amount: str
    outstanding_amount: str


class BillDeleteResponseData(BaseModel):
    bill_id: UUID
    bill_number: str
    status: str
    restored_items: list[BillDeleteRestoredItem] = []
    kadan_reversal: BillDeleteKadanReversal | None = None
    cancelled_payments_count: int = 0


class BillDeleteResponse(BaseModel):
    type: str
    message: str
    data: BillDeleteResponseData


class BillCancelByNumberResponse(BaseModel):
    success: bool
    message: str
    bill_number: str
    status: str
    stock_restored: bool

