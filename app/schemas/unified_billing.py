from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Literal, Optional
from uuid import UUID

from pydantic import (
    BaseModel,
    Field,
    field_validator,
    model_validator,
)


class UnifiedItemType(str, Enum):
    PACKAGED = "PACKAGED"
    VEGETABLE = "VEGETABLE"


class UnifiedBillItemCreate(BaseModel):
    item_type: Literal["PACKAGED", "VEGETABLE"] = Field(
        ...,
        description="Discriminator for product category: 'PACKAGED' or 'VEGETABLE'",
    )

    # ----------------------------------------------------------------
    # Packaged product fields
    # ----------------------------------------------------------------
    variant_id: Optional[UUID] = Field(
        default=None,
        description="UUID of an existing ProductVariant (required for registered packaged products).",
    )
    quantity: Optional[Decimal] = Field(
        default=None,
        gt=0,
        description="Units purchased (for packaged) or weight in kg (for vegetables if weight_kg omitted).",
    )

    # ----------------------------------------------------------------
    # Loose-weight (vegetable) fields
    # ----------------------------------------------------------------
    vegetable_id: Optional[UUID] = Field(
        default=None,
        description="UUID of an existing VegetableItem (required for registered vegetables).",
    )
    weight_kg: Optional[Decimal] = Field(
        default=None,
        gt=0,
        max_digits=12,
        decimal_places=3,
        description="Weight sold in kg (for loose-weight products).",
    )

    # ----------------------------------------------------------------
    # Custom price for registered items (selling price override)
    # ----------------------------------------------------------------
    custom_unit_price: Optional[Decimal] = Field(
        default=None,
        gt=0,
        description="Optional override selling price per unit/kg (no GST applied).",
    )

    # ----------------------------------------------------------------
    # Custom ad-hoc product / vegetable fields
    # ----------------------------------------------------------------
    custom_product_name: Optional[str] = Field(
        default=None,
        max_length=200,
        description="Name of an uncatalogued item entered manually at POS.",
    )
    custom_mrp: Optional[Decimal] = Field(
        default=None,
        gt=0,
        max_digits=12,
        decimal_places=2,
        description="Total selling price per unit/kg for uncatalogued custom items (no GST applied).",
    )

    @field_validator("custom_product_name")
    @classmethod
    def _clean_custom_name(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("custom_product_name cannot be empty or whitespace.")
        return cleaned

    @model_validator(mode="after")
    def _validate_unified_line(self) -> "UnifiedBillItemCreate":
        # 1. Normalize item_type
        kind = self.item_type

        if kind == "PACKAGED":
            if self.vegetable_id is not None:
                raise ValueError("A PACKAGED item line cannot specify vegetable_id.")
            if self.weight_kg is not None:
                raise ValueError("A PACKAGED item line must specify quantity, not weight_kg.")

            has_variant = self.variant_id is not None
            has_name = self.custom_product_name is not None
            has_mrp = self.custom_mrp is not None

            if has_variant and (has_name or has_mrp):
                raise ValueError(
                    "A registered packaged product (variant_id) cannot mix with custom fields."
                )

            if not has_variant and not has_name and not has_mrp:
                raise ValueError(
                    "Each PACKAGED item must supply either variant_id or custom_product_name + custom_mrp."
                )

            if not has_variant:
                if has_name and not has_mrp:
                    raise ValueError("custom_mrp is required when custom_product_name is supplied.")
                if has_mrp and not has_name:
                    raise ValueError("custom_product_name is required when custom_mrp is supplied.")
                if self.custom_unit_price is not None:
                    raise ValueError("custom_unit_price cannot be used on custom products; use custom_mrp.")

            if self.quantity is None or self.quantity <= 0:
                raise ValueError("Product quantity must be greater than zero.")

        elif kind == "VEGETABLE":
            if self.variant_id is not None:
                raise ValueError("A VEGETABLE item line cannot specify variant_id.")

            # Resolve effective weight
            effective_weight = self.weight_kg if self.weight_kg is not None else self.quantity
            if effective_weight is None or effective_weight <= 0:
                raise ValueError("Vegetable weight must be greater than zero.")

            has_veg = self.vegetable_id is not None
            has_name = self.custom_product_name is not None
            has_mrp = self.custom_mrp is not None

            if has_veg and (has_name or has_mrp):
                raise ValueError(
                    "A registered vegetable (vegetable_id) cannot mix with custom fields."
                )

            if not has_veg and not has_name and not has_mrp:
                raise ValueError(
                    "Each VEGETABLE item must supply either vegetable_id or custom_product_name + custom_mrp."
                )

            if not has_veg:
                if has_name and not has_mrp:
                    raise ValueError("custom_mrp is required when custom_product_name is supplied.")
                if has_mrp and not has_name:
                    raise ValueError("custom_product_name is required when custom_mrp is supplied.")
                if self.custom_unit_price is not None:
                    raise ValueError("custom_unit_price cannot be used on custom vegetables; use custom_mrp.")

        return self


class UnifiedBillCreate(BaseModel):
    items: list[UnifiedBillItemCreate] = Field(
        ...,
        min_length=1,
        description="List of purchased items (packaged and/or loose-weight vegetables).",
    )
    discount_amount: Decimal = Field(
        default=Decimal("0.00"),
        ge=0,
        description="Overall bill-level discount amount in ₹.",
    )
    paid_amount: Decimal = Field(
        ...,
        ge=0,
        description="Amount paid upfront by customer in ₹.",
    )
    payment_method: str = Field(
        ...,
        min_length=1,
        max_length=20,
        description="Payment mode: 'CASH', 'UPI', or 'KADAN'.",
    )
    customer_name: Optional[str] = Field(
        default=None,
        max_length=150,
        description="Customer name (required if outstanding balance exists).",
    )
    customer_phone: Optional[str] = Field(
        default=None,
        max_length=20,
        description="10-digit customer phone number (required if outstanding balance exists).",
    )

    @field_validator("payment_method")
    @classmethod
    def _normalize_payment_method(cls, value: str) -> str:
        norm = value.strip().upper()
        if norm not in {"CASH", "UPI", "KADAN"}:
            raise ValueError("payment_method must be CASH, UPI, or KADAN.")
        return norm


class UnifiedBillItemResponse(BaseModel):
    id: UUID
    bill_id: UUID
    item_type: str = Field(..., description="'PACKAGED' or 'VEGETABLE'")
    item_name: str
    product_id: Optional[UUID] = None
    product_variant_id: Optional[UUID] = None
    quantity: Decimal
    unit_price: Decimal
    offer_price: Optional[Decimal] = None
    discount_amount: Decimal = Decimal("0.00")
    tax_rate: Decimal = Decimal("0.00")
    tax_amount: Decimal = Decimal("0.00")
    line_total: Decimal
    is_custom_price: bool = False
    is_custom_product: bool = False
    is_vegetable: bool = False

    model_config = {"from_attributes": True}


class UnifiedPaymentResponse(BaseModel):
    id: UUID
    amount: Decimal
    payment_method: str
    status: str
    created_at: datetime

    model_config = {"from_attributes": True}


class UnifiedCustomerSummary(BaseModel):
    id: UUID
    name: str
    phone: str

    model_config = {"from_attributes": True}


class UnifiedKadanSummary(BaseModel):
    paid_amount: Decimal = Decimal("0.00")
    kadan_amount: Decimal = Decimal("0.00")
    outstanding_amount: Decimal = Decimal("0.00")
    transaction_id: Optional[UUID] = None
    account_id: Optional[UUID] = None
    transaction_type: Optional[str] = None
    balance_after_transaction: Optional[Decimal] = None
    notes: Optional[str] = None
    created_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class UnifiedBillResponseData(BaseModel):
    bill_id: UUID
    bill_number: str
    customer: Optional[UnifiedCustomerSummary] = None
    created_at: datetime
    subtotal: Decimal
    discount_amount: Decimal
    tax_amount: Decimal
    total_amount: Decimal
    paid_amount: Decimal
    kadan_amount: Decimal
    payment_method: str
    status: str
    items: list[UnifiedBillItemResponse] = []
    payments: list[UnifiedPaymentResponse] = []
    kadan: Optional[UnifiedKadanSummary] = None

    model_config = {"from_attributes": True}


class UnifiedBillResponse(BaseModel):
    type: str = "success"
    message: str = "Unified bill created successfully"
    data: UnifiedBillResponseData


class UnifiedBillListResponse(BaseModel):
    type: str = "success"
    data: list[UnifiedBillResponseData]
    total: int
    page: int
    page_size: int
