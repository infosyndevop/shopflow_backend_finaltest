import uuid

from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Numeric,
    String,
    func,
)

from sqlalchemy.dialects.postgresql import UUID

from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base


if TYPE_CHECKING:
    from app.models.bill import Bill
    from app.models.product import Product
    from app.models.product_variant import ProductVariant


class BillItem(Base):
    __tablename__ = "bill_items"

    # ---------------------------------------------------------
    # Primary Key
    # ---------------------------------------------------------

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    # ---------------------------------------------------------
    # Bill
    # ---------------------------------------------------------

    bill_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "bills.id",
            ondelete="CASCADE",
        ),
        nullable=False,
        index=True,
    )

    # ---------------------------------------------------------
    # Product
    # ---------------------------------------------------------

    product_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "products.id",
            ondelete="SET NULL",
        ),
        nullable=True,
        index=True,
    )

    # ---------------------------------------------------------
    # Product Variant
    # ---------------------------------------------------------

    product_variant_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "product_variants.id",
            ondelete="SET NULL",
        ),
        nullable=True,
        index=True,
    )

    # ---------------------------------------------------------
    # Historical Product Information
    # ---------------------------------------------------------

    item_name: Mapped[str] = mapped_column(
        String(200),
        nullable=False,
    )

    # ---------------------------------------------------------
    # Quantity
    # ---------------------------------------------------------

    quantity: Mapped[Decimal] = mapped_column(
        Numeric(12, 3),
        nullable=False,
    )

    # ---------------------------------------------------------
    # Historical Unit Price
    # ---------------------------------------------------------

    unit_price: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
    )

    # Offer price actually applied when this bill was created.
    # NULL means no offer price was applied to this historical item.
    offer_price: Mapped[Decimal | None] = mapped_column(
        Numeric(12, 2),
        nullable=True,
        default=None,
    )

    # ---------------------------------------------------------
    # Discount
    # ---------------------------------------------------------

    discount_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
        default=Decimal("0.00"),
    )

    # ---------------------------------------------------------
    # Historical Tax Rate
    # ---------------------------------------------------------

    tax_rate: Mapped[Decimal] = mapped_column(
        Numeric(5, 2),
        nullable=False,
        default=Decimal("0.00"),
    )

    # ---------------------------------------------------------
    # Tax Amount
    # ---------------------------------------------------------

    tax_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
        default=Decimal("0.00"),
    )

    # ---------------------------------------------------------
    # Final Line Total
    # ---------------------------------------------------------

    line_total: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
    )

    # ---------------------------------------------------------
    # Custom Price Flag
    # ---------------------------------------------------------
    #
    # True when this item was billed using a frontend-supplied
    # custom_unit_price instead of the database selling price.
    # When True: tax_amount is always 0.00 for this item.
    #
    # ---------------------------------------------------------

    is_custom_price: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
    )

    # ---------------------------------------------------------
    # Custom Product Flag
    # ---------------------------------------------------------
    #
    # True when this item has no product master record.
    # The cashier manually entered the name and MRP at the POS.
    # product_id and product_variant_id are always NULL when True.
    # No stock was deducted; stock must NOT be restored on cancel.
    #
    # ---------------------------------------------------------

    is_custom_product: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
    )

    # ---------------------------------------------------------
    # Vegetable Flag
    # ---------------------------------------------------------
    #
    # True when this item is a vegetable / loose-weight product.
    # Combined with is_custom_product=True it identifies a custom
    # vegetable line that should appear in vegetable bill history.
    #
    # ---------------------------------------------------------

    is_vegetable: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
    )

    # ---------------------------------------------------------
    # Timestamp
    # ---------------------------------------------------------

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    # ---------------------------------------------------------
    # Relationships
    # ---------------------------------------------------------

    bill: Mapped["Bill"] = relationship(
        "Bill",
        back_populates="items",
    )

    product: Mapped["Product | None"] = relationship(
        "Product",
    )

    product_variant: Mapped["ProductVariant | None"] = relationship(
        "ProductVariant",
    )
