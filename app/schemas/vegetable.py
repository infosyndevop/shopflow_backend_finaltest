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


class VegetableCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    sku: Optional[str] = Field(default=None, max_length=100)

    price_per_kg: Decimal = Field(
        gt=0, max_digits=12, decimal_places=2
    )

    offer_price_per_kg: Optional[Decimal] = Field(
        default=None, gt=0, max_digits=12, decimal_places=2
    )

    tax_rate: Decimal = Field(
        default=Decimal("0.00"),
        ge=0,
        le=100,
        max_digits=5,
        decimal_places=2,
    )

    stock_kg: Decimal = Field(
        default=Decimal("0.000"),
        ge=0,
        max_digits=12,
        decimal_places=3,
    )

    low_stock_threshold_kg: Decimal = Field(
        default=Decimal("5.000"),
        ge=0,
        max_digits=12,
        decimal_places=3,
    )

    unit: str = Field(default="kg", min_length=1, max_length=20)

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Vegetable name cannot be empty")
        return value

    @field_validator("sku")
    @classmethod
    def clean_sku(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = value.strip()
        return value if value else None

    @field_validator("unit")
    @classmethod
    def clean_unit(cls, value: str) -> str:
        value = value.strip().lower()
        if value not in {"kg", "g"}:
            raise ValueError("unit must be kg or g")
        return value

    @model_validator(mode="after")
    def validate_offer(self):
        if (
            self.offer_price_per_kg is not None
            and self.offer_price_per_kg > self.price_per_kg
        ):
            raise ValueError(
                "Offer price cannot exceed regular price"
            )
        return self


class VegetableEdit(BaseModel):
    """Complete edit schema for PUT /api/v1/vegetables/{vegetable_id}."""

    name: str = Field(min_length=1, max_length=200)
    sku: Optional[str] = Field(default=None, max_length=100)
    price_per_kg: Decimal = Field(
        gt=0, max_digits=12, decimal_places=2
    )
    offer_price_per_kg: Optional[Decimal] = Field(
        default=None, ge=0, max_digits=12, decimal_places=2
    )
    tax_rate: Decimal = Field(
        default=Decimal("0.00"),
        ge=0,
        le=100,
        max_digits=5,
        decimal_places=2,
    )
    stock_kg: Decimal = Field(
        ge=0, max_digits=12, decimal_places=3
    )
    low_stock_threshold_kg: Decimal = Field(
        default=Decimal("5.000"),
        ge=0,
        max_digits=12,
        decimal_places=3,
    )
    unit: str = Field(default="kg", min_length=1, max_length=20)
    status: str = Field(
        default="ACTIVE", pattern="^(ACTIVE|INACTIVE)$"
    )

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Vegetable name cannot be empty")
        return value

    @field_validator("sku")
    @classmethod
    def clean_sku(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = value.strip()
        return value if value else None

    @field_validator("unit")
    @classmethod
    def clean_unit(cls, value: str) -> str:
        value = value.strip().lower()
        if value not in {"kg", "g"}:
            raise ValueError("unit must be kg or g")
        return value

    @model_validator(mode="after")
    def validate_offer(self):
        if (
            self.offer_price_per_kg is not None
            and self.offer_price_per_kg > self.price_per_kg
        ):
            raise ValueError(
                "Offer price cannot exceed regular price"
            )
        return self


class VegetableUpdate(BaseModel):
    """Full-detail patch update. Omitted fields retain their current values."""

    name: Optional[str] = Field(default=None, min_length=1, max_length=200)
    sku: Optional[str] = Field(default=None, max_length=100)
    price_per_kg: Optional[Decimal] = Field(
        default=None, gt=0, max_digits=12, decimal_places=2
    )
    offer_price_per_kg: Optional[Decimal] = Field(
        default=None, ge=0, max_digits=12, decimal_places=2
    )
    tax_rate: Optional[Decimal] = Field(
        default=None, ge=0, le=100, max_digits=5, decimal_places=2
    )
    stock_kg: Optional[Decimal] = Field(
        default=None, ge=0, max_digits=12, decimal_places=3
    )
    low_stock_threshold_kg: Optional[Decimal] = Field(
        default=None, ge=0, max_digits=12, decimal_places=3
    )
    unit: Optional[str] = Field(default=None, min_length=1, max_length=20)
    status: Optional[str] = Field(
        default=None, pattern="^(ACTIVE|INACTIVE)$"
    )

    @field_validator("name")
    @classmethod
    def clean_name(cls, value):
        if value is None:
            return value
        value = value.strip()
        if not value:
            raise ValueError("Vegetable name cannot be empty")
        return value

    @field_validator("sku")
    @classmethod
    def clean_sku(cls, value):
        if value is None:
            return None
        value = value.strip()
        return value if value else None

    @field_validator("unit")
    @classmethod
    def clean_unit(cls, value):
        if value is None:
            return value
        value = value.strip().lower()
        if value not in {"kg", "g"}:
            raise ValueError("unit must be kg or g")
        return value


class VegetableQuickUpdate(BaseModel):
    """Only the supplied price and stock fields are updated."""

    price_per_kg: Optional[Decimal] = Field(
        default=None, gt=0, max_digits=12, decimal_places=2
    )
    offer_price_per_kg: Optional[Decimal] = Field(
        default=None, ge=0, max_digits=12, decimal_places=2
    )
    stock_kg: Optional[Decimal] = Field(
        default=None, ge=0, max_digits=12, decimal_places=3
    )
    low_stock_threshold_kg: Optional[Decimal] = Field(
        default=None, ge=0, max_digits=12, decimal_places=3
    )


class VegetableResponse(BaseModel):
    id: UUID
    product_id: UUID
    name: str
    sku: Optional[str] = None
    unit: str
    price_per_kg: Decimal
    offer_price_per_kg: Optional[Decimal] = None
    effective_price_per_kg: Decimal
    tax_rate: Decimal
    stock_kg: Decimal
    low_stock_threshold_kg: Decimal
    is_low_stock: bool
    status: str
    created_at: datetime

    model_config = {"from_attributes": True}


# Keep these schemas if your existing vegetable billing endpoint uses them.

class VegetableBillLine(BaseModel):
    # ----------------------------------------------------------------
    # Registered-vegetable fields
    # ----------------------------------------------------------------
    vegetable_id: Optional[UUID] = Field(
        default=None,
        description=(
            "UUID of an existing VegetableItem. "
            "Required for registered-vegetable lines. "
            "Must be omitted for custom-vegetable lines."
        ),
    )

    weight_kg: Decimal = Field(
        gt=0, max_digits=12, decimal_places=3,
        description="Weight sold in kg. Required for all lines.",
    )

    custom_unit_price: Optional[Decimal] = Field(
        default=None,
        gt=0,
        description=(
            "Optional custom selling rate per kg for a REGISTERED vegetable. "
            "When provided, used as-is with no GST. "
            "When null/omitted, normal pricing applies. "
            "Must NOT be used together with custom_product_name / custom_mrp."
        ),
    )

    # ----------------------------------------------------------------
    # Custom-vegetable fields
    # ----------------------------------------------------------------
    custom_product_name: Optional[str] = Field(
        default=None,
        max_length=200,
        description=(
            "Name of a manually entered vegetable that does not exist in the "
            "vegetable catalogue. Required when billing a custom vegetable."
        ),
    )

    custom_mrp: Optional[Decimal] = Field(
        default=None,
        gt=0,
        max_digits=12,
        decimal_places=2,
        description=(
            "Final selling price per kg for a custom vegetable. "
            "No GST will be added. Required when billing a custom vegetable."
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
    def _validate_line_type(self) -> "VegetableBillLine":
        has_vegetable = self.vegetable_id is not None
        has_name = self.custom_product_name is not None
        has_mrp = self.custom_mrp is not None
        has_custom_price = self.custom_unit_price is not None

        # Exactly one line type must be supplied.
        if has_vegetable and (has_name or has_mrp):
            raise ValueError(
                "A vegetable line cannot mix a registered vegetable (vegetable_id) "
                "with custom vegetable fields (custom_product_name / custom_mrp)."
            )

        if not has_vegetable and not has_name and not has_mrp:
            raise ValueError(
                "Each vegetable line must supply either a vegetable_id (registered "
                "vegetable) or custom_product_name + custom_mrp (custom vegetable)."
            )

        # Custom-vegetable specific rules.
        if not has_vegetable:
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
                    "custom_unit_price cannot be used together with a custom vegetable. "
                    "Use custom_mrp instead."
                )

        return self


class VegetableBillCreate(BaseModel):
    items: list[VegetableBillLine] = Field(min_length=1)
    discount_amount: Decimal = Field(default=Decimal("0.00"), ge=0)
    paid_amount: Decimal = Field(ge=0)
    payment_method: str = Field(min_length=1, max_length=20)
    customer_name: Optional[str] = Field(default=None, max_length=150)
    customer_phone: Optional[str] = Field(default=None, max_length=20)

    @field_validator("payment_method")
    @classmethod
    def normalize_payment_method(cls, value: str) -> str:
        value = value.strip().upper()
        if value not in {"CASH", "UPI", "KADAN"}:
            raise ValueError(
                "payment_method must be CASH, UPI, or KADAN"
            )
        return value
