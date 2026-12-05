import hashlib
import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

import asyncpg
from fastapi import HTTPException, status

from app.core.config import settings
from app.core.database import AsyncPGSession, RowModel, to_row_model
from app.core.profiler import BillingStageProfiler
from app.repositories.bill_repository import bill_repository
from app.schemas.unified_billing import (
    UnifiedBillCreate,
    UnifiedBillItemCreate,
    UnifiedBillItemResponse,
    UnifiedBillResponseData,
    UnifiedCustomerSummary,
    UnifiedKadanSummary,
    UnifiedPaymentResponse,
)

logger = logging.getLogger(__name__)

MONEY_ZERO = Decimal("0.00")
MONEY_QUANT = Decimal("0.01")
KG_QUANT = Decimal("0.001")


def compute_unified_bill_request_hash(data: UnifiedBillCreate) -> str:
    """
    Generate a deterministic SHA-256 hash from the validated and normalized unified bill request.
    Permutations of items produce identical hashes.
    """
    normalized_items = []
    for item in data.items:
        eff_qty = item.weight_kg if item.weight_kg is not None else item.quantity
        qty_str = f"{Decimal(str(eff_qty)).quantize(KG_QUANT, rounding=ROUND_HALF_UP):.3f}"
        item_dict = {
            "item_type": item.item_type,
            "variant_id": str(item.variant_id) if item.variant_id else None,
            "vegetable_id": str(item.vegetable_id) if item.vegetable_id else None,
            "quantity": qty_str,
            "custom_unit_price": (
                f"{Decimal(str(item.custom_unit_price)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP):.2f}"
                if item.custom_unit_price is not None
                else None
            ),
            "custom_product_name": (item.custom_product_name or "").strip() if item.custom_product_name else None,
            "custom_mrp": (
                f"{Decimal(str(item.custom_mrp)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP):.2f}"
                if item.custom_mrp is not None
                else None
            ),
        }
        normalized_items.append(item_dict)

    normalized_items.sort(
        key=lambda x: (
            x["item_type"],
            x["variant_id"] or "",
            x["vegetable_id"] or "",
            x["custom_product_name"] or "",
            x["custom_mrp"] or "",
            x["quantity"],
        )
    )

    customer_phone = (data.customer_phone or "").strip().replace(" ", "").replace("-", "")
    if customer_phone.startswith("+91"):
        customer_phone = customer_phone[3:]

    normalized_payload = {
        "customer_name": (data.customer_name or "").strip() if data.customer_name else None,
        "customer_phone": customer_phone if customer_phone else None,
        "discount_amount": f"{Decimal(str(data.discount_amount or MONEY_ZERO)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP):.2f}",
        "paid_amount": f"{Decimal(str(data.paid_amount)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP):.2f}",
        "payment_method": data.payment_method.strip().upper(),
        "items": normalized_items,
    }

    serialized = json.dumps(normalized_payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


class UnifiedBillingService:
    """
    Orchestrates atomic creation and retrieval of unified bills containing
    both packaged and loose-weight (vegetable) products in a single database transaction.
    """

    async def create_unified_bill(
        self,
        db: AsyncPGSession,
        tenant_id: uuid.UUID,
        user_id: uuid.UUID,
        data: UnifiedBillCreate,
        idempotency_key: Optional[str] = None,
    ) -> dict:
        profiler = BillingStageProfiler("unified_billing.create_bill", tenant_id)
        try:
            await db.begin()
            # ====================================================
            # 0. IDEMPOTENCY HANDLING
            # ====================================================
            profiler.start_stage("idempotency_handling")
            idempotency_record = None
            if idempotency_key and idempotency_key.strip():
                clean_idemp_key = idempotency_key.strip()
                request_hash = compute_unified_bill_request_hash(data)

                now_utc = datetime.now(timezone.utc)
                try:
                    val = await db.fetchval("SELECT NOW()")
                    if isinstance(val, datetime):
                        now_utc = val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
                except Exception:
                    pass

                existing_row = await db.fetchrow(
                    """
                    SELECT * FROM idempotency_records
                    WHERE tenant_id = $1 AND user_id = $2 AND idempotency_key = $3
                    FOR UPDATE
                    """,
                    tenant_id,
                    user_id,
                    clean_idemp_key,
                )
                existing_idemp = to_row_model(existing_row)

                if existing_idemp is not None:
                    is_expired = (
                        existing_idemp.expires_at is not None
                        and existing_idemp.expires_at <= now_utc
                    )

                    if not is_expired:
                        if existing_idemp.request_hash != request_hash:
                            raise HTTPException(
                                status_code=status.HTTP_409_CONFLICT,
                                detail="Idempotency key reused with different request payload",
                            )
                        if existing_idemp.status == "COMPLETED" and existing_idemp.response_json:
                            logger.info(
                                f"Idempotent unified bill replay for tenant {tenant_id}, user {user_id}, key {clean_idemp_key}"
                            )
                            cached_dict = json.loads(existing_idemp.response_json)
                            await db.rollback()
                            return {
                                "bill": None,
                                "idempotent_replay": True,
                                "response_data": cached_dict,
                            }
                        if existing_idemp.status == "PENDING":
                            raise HTTPException(
                                status_code=status.HTTP_409_CONFLICT,
                                detail="A bill creation request with this idempotency key is currently in progress",
                            )
                    else:
                        expire_hours = getattr(settings, "IDEMPOTENCY_EXPIRE_HOURS", 24)
                        new_exp = now_utc + timedelta(hours=expire_hours)
                        await db.execute(
                            """
                            UPDATE idempotency_records
                            SET request_hash = $1, status = 'PENDING', response_json = NULL,
                                bill_id = NULL, expires_at = $2
                            WHERE id = $3
                            """,
                            request_hash,
                            new_exp,
                            existing_idemp.id,
                        )
                        existing_idemp.request_hash = request_hash
                        existing_idemp.status = "PENDING"
                        existing_idemp.response_json = None
                        existing_idemp.bill_id = None
                        existing_idemp.expires_at = new_exp
                        idempotency_record = existing_idemp

                if idempotency_record is None:
                    expire_hours = getattr(settings, "IDEMPOTENCY_EXPIRE_HOURS", 24)
                    expires_at = now_utc + timedelta(hours=expire_hours)
                    idemp_id = uuid.uuid4()
                    try:
                        await db.execute(
                            """
                            INSERT INTO idempotency_records (
                                id, tenant_id, user_id, idempotency_key,
                                request_hash, status, expires_at, created_at
                            )
                            VALUES ($1, $2, $3, $4, $5, 'PENDING', $6, $7)
                            """,
                            idemp_id,
                            tenant_id,
                            user_id,
                            clean_idemp_key,
                            request_hash,
                            expires_at,
                            now_utc,
                        )
                        idempotency_record = RowModel({"id": idemp_id})
                    except asyncpg.UniqueViolationError:
                        await db.rollback()
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail="Concurrent duplicate billing request detected",
                        )

            # ====================================================
            # 1. NORMALIZE PAYMENT & CUSTOMER INPUTS
            # ====================================================
            profiler.start_stage("request_validation")
            payment_method = data.payment_method.strip().upper()
            paid_amount = Decimal(str(data.paid_amount)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            discount_amount = Decimal(str(data.discount_amount or MONEY_ZERO)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

            if paid_amount < MONEY_ZERO:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Paid amount cannot be negative.")
            if discount_amount < MONEY_ZERO:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Discount amount cannot be negative.")

            customer_name = (data.customer_name or "").strip() or None
            customer_phone = (
                (data.customer_phone or "").strip().replace(" ", "").replace("-", "") or None
            )
            if customer_phone and customer_phone.startswith("+91"):
                customer_phone = customer_phone[3:]

            if bool(customer_name) != bool(customer_phone):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Customer name and phone number must be provided together.",
                )

            if customer_phone and not re.fullmatch(r"[6-9][0-9]{9}", customer_phone):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="A valid 10-digit Indian phone number is required.",
                )

            # ====================================================
            # 2. SEPARATE & VALIDATE LINE ITEMS
            # ====================================================
            packaged_lines: list[UnifiedBillItemCreate] = []
            vegetable_lines: list[UnifiedBillItemCreate] = []

            for line in data.items:
                if line.item_type == "PACKAGED":
                    packaged_lines.append(line)
                elif line.item_type == "VEGETABLE":
                    vegetable_lines.append(line)
                else:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Unknown item_type '{line.item_type}'. Must be PACKAGED or VEGETABLE.",
                    )

            # Check duplicate variants / vegetables
            variant_ids = [line.variant_id for line in packaged_lines if line.variant_id is not None]
            if len(variant_ids) != len(set(variant_ids)):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Duplicate product variants are not allowed. Increase the quantity instead.",
                )

            veg_ids = [line.vegetable_id for line in vegetable_lines if line.vegetable_id is not None]
            if len(veg_ids) != len(set(veg_ids)):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Duplicate vegetable lines are not allowed; combine their weight.",
                )

            # ====================================================
            # 3. DETERMINISTIC BATCH LOCKING & LOADING
            # ====================================================
            profiler.start_stage("product_variant_lookup")
            profiler.start_stage("stock_locking")
            # Packaged variants lookup
            variant_map: dict[uuid.UUID, RowModel] = {}
            if variant_ids:
                loaded_variants = await bill_repository.get_variants_for_billing(
                    db=db,
                    tenant_id=tenant_id,
                    variant_ids=variant_ids,
                )
                if len(loaded_variants) != len(variant_ids) or any(
                    v.product is None or v.product.status != "ACTIVE" or v.product.tenant_id != tenant_id
                    for v in loaded_variants
                ):
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="One or more products were not found, inactive, or do not belong to this shop.",
                    )
                variant_map = {v.id: v for v in loaded_variants}

            # Vegetable items lookup
            vegetable_map: dict[uuid.UUID, tuple[RowModel, RowModel]] = {}
            if veg_ids:
                sorted_veg_ids = sorted(veg_ids)
                loaded_vegs = await db.fetch(
                    """
                    SELECT
                        v.*,
                        p.id AS p_id,
                        p.name AS p_name,
                        p.tenant_id AS p_tenant_id,
                        p.status AS p_status
                    FROM vegetable_items v
                    JOIN products p ON p.id = v.product_id
                    WHERE v.id = ANY($1::uuid[])
                      AND v.tenant_id = $2
                      AND v.status = 'ACTIVE'
                      AND p.tenant_id = $2
                      AND p.status = 'ACTIVE'
                    ORDER BY v.id ASC
                    FOR UPDATE OF v
                    """,
                    sorted_veg_ids,
                    tenant_id,
                )
                if len(loaded_vegs) != len(veg_ids):
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="One or more vegetables were not found or are inactive.",
                    )
                for r in loaded_vegs:
                    veg = to_row_model(r)
                    prod = RowModel({"id": r["p_id"], "name": r["p_name"], "tenant_id": r["p_tenant_id"], "status": r["p_status"]})
                    vegetable_map[veg.id] = (veg, prod)

            # ====================================================
            # 4. CALCULATE LINE TOTALS, GST, AND DEDUCT STOCK
            # ====================================================
            subtotal = MONEY_ZERO
            total_tax = MONEY_ZERO
            bill_items: list[RowModel] = []
            pv_stock_updates: list[tuple] = []
            veg_stock_updates: list[tuple] = []
            now_ts = datetime.now(timezone.utc)

            # ----------------------------------------------------
            # 4A. PROCESS PACKAGED LINES
            # ----------------------------------------------------
            for line in packaged_lines:
                qty = Decimal(str(line.quantity)).quantize(KG_QUANT, rounding=ROUND_HALF_UP)
                if qty <= MONEY_ZERO:
                    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Product quantity must be greater than zero.")

                if line.variant_id is None:
                    # Custom packaged product
                    custom_name = (line.custom_product_name or "").strip()
                    custom_mrp = Decimal(str(line.custom_mrp)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                    gross = (custom_mrp * qty).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                    subtotal += gross

                    item_model = RowModel({
                        "id": uuid.uuid4(),
                        "product_id": None,
                        "product_variant_id": None,
                        "item_name": custom_name,
                        "quantity": qty,
                        "unit_price": custom_mrp,
                        "offer_price": None,
                        "discount_amount": MONEY_ZERO,
                        "tax_rate": MONEY_ZERO,
                        "tax_amount": MONEY_ZERO,
                        "line_total": gross,
                        "is_custom_price": False,
                        "is_custom_product": True,
                        "is_vegetable": False,
                    })
                    bill_items.append(item_model)
                else:
                    # Registered packaged product
                    variant = variant_map[line.variant_id]
                    stock = Decimal(str(variant.stock_quantity if variant.stock_quantity is not None else MONEY_ZERO))
                    if stock < qty:
                        prod_name = variant.product.name if variant.product else "Unknown product"
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Insufficient stock for '{prod_name}'. Available: {stock}, Requested: {qty}.",
                        )

                    # Deduct stock
                    variant.stock_quantity = stock - qty
                    pv_stock_updates.append((variant.stock_quantity, now_ts, variant.id, tenant_id))

                    selling_price = Decimal(str(variant.selling_price or MONEY_ZERO)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                    offer_price = (
                        Decimal(str(variant.offer_price)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                        if variant.offer_price is not None
                        else None
                    )
                    offer_applied = (
                        offer_price is not None
                        and offer_price > MONEY_ZERO
                        and offer_price < selling_price
                    )

                    if line.custom_unit_price is not None:
                        custom_price = Decimal(str(line.custom_unit_price)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                        if custom_price <= MONEY_ZERO:
                            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Custom unit price must be greater than zero.")
                        unit_price = custom_price
                        tax_rate = MONEY_ZERO
                        tax_amount = MONEY_ZERO
                        gross = (unit_price * qty).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                        line_total = gross
                        is_custom_price = True
                    else:
                        unit_price = offer_price if offer_applied else selling_price
                        tax_rate = Decimal(str(variant.tax_rate if variant.tax_rate is not None else MONEY_ZERO))
                        if tax_rate < MONEY_ZERO:
                            raise HTTPException(
                                status_code=status.HTTP_400_BAD_REQUEST,
                                detail="Tax rate cannot be negative.",
                            )
                        gross = (unit_price * qty).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                        tax_amount = (gross * tax_rate / Decimal("100")).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                        line_total = (gross + tax_amount).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                        is_custom_price = False

                    subtotal += gross
                    total_tax += tax_amount

                    item_model = RowModel({
                        "id": uuid.uuid4(),
                        "product_id": variant.product_id,
                        "product_variant_id": variant.id,
                        "item_name": variant.product.name if variant.product else "Unknown product",
                        "quantity": qty,
                        "unit_price": unit_price,
                        "offer_price": unit_price if (not is_custom_price and offer_applied) else None,
                        "discount_amount": MONEY_ZERO,
                        "tax_rate": tax_rate,
                        "tax_amount": tax_amount,
                        "line_total": line_total,
                        "is_custom_price": is_custom_price,
                        "is_custom_product": False,
                        "is_vegetable": False,
                    })
                    bill_items.append(item_model)

            # ----------------------------------------------------
            # 4B. PROCESS VEGETABLE LINES
            # ----------------------------------------------------
            for line in vegetable_lines:
                weight = (line.weight_kg if line.weight_kg is not None else line.quantity)
                weight = Decimal(str(weight)).quantize(KG_QUANT, rounding=ROUND_HALF_UP)
                if weight <= MONEY_ZERO:
                    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Vegetable weight must be greater than zero.")

                if line.vegetable_id is None:
                    # Custom loose-weight vegetable
                    custom_name = (line.custom_product_name or "").strip()
                    custom_mrp = Decimal(str(line.custom_mrp)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                    gross = (custom_mrp * weight).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                    subtotal += gross

                    item_model = RowModel({
                        "id": uuid.uuid4(),
                        "product_id": None,
                        "product_variant_id": None,
                        "item_name": custom_name,
                        "quantity": weight,
                        "unit_price": custom_mrp,
                        "offer_price": None,
                        "discount_amount": MONEY_ZERO,
                        "tax_rate": MONEY_ZERO,
                        "tax_amount": MONEY_ZERO,
                        "line_total": gross,
                        "is_custom_price": False,
                        "is_custom_product": True,
                        "is_vegetable": True,
                    })
                    bill_items.append(item_model)
                else:
                    # Registered vegetable
                    vegetable, product = vegetable_map[line.vegetable_id]
                    stock_kg = Decimal(str(vegetable.stock_kg if vegetable.stock_kg is not None else MONEY_ZERO))
                    if stock_kg < weight:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Insufficient stock for {product.name}. Available: {stock_kg} kg.",
                        )

                    # Deduct vegetable stock
                    vegetable.stock_kg = stock_kg - weight
                    veg_stock_updates.append((vegetable.stock_kg, now_ts, vegetable.id, tenant_id))

                    # Original database effective price (matching effective_price() in vegetables.py)
                    original_price = Decimal(str(
                        vegetable.offer_price_per_kg
                        if vegetable.offer_price_per_kg is not None
                        else vegetable.price_per_kg
                    ))

                    if line.custom_unit_price is not None:
                        custom_price = Decimal(str(line.custom_unit_price)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                        if custom_price <= MONEY_ZERO:
                            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Custom unit price must be greater than zero.")
                        price = custom_price
                        gross = (price * weight).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                        tax_rate = MONEY_ZERO
                        tax_amount = MONEY_ZERO
                        line_total = gross
                        is_custom = True
                    else:
                        price = original_price.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                        gross = (price * weight).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                        tax_rate = Decimal(str(vegetable.tax_rate if vegetable.tax_rate is not None else MONEY_ZERO))
                        tax_amount = (gross * tax_rate / Decimal("100")).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                        line_total = (gross + tax_amount).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                        is_custom = False

                    subtotal += gross
                    total_tax += tax_amount

                    item_model = RowModel({
                        "id": uuid.uuid4(),
                        "product_id": product.id,
                        "product_variant_id": None,
                        "item_name": product.name,
                        "quantity": weight,
                        "unit_price": price,
                        "offer_price": (
                            Decimal(str(vegetable.offer_price_per_kg)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                            if (not is_custom and vegetable.offer_price_per_kg is not None)
                            else None
                        ),
                        "discount_amount": MONEY_ZERO,
                        "tax_rate": tax_rate,
                        "tax_amount": tax_amount,
                        "line_total": line_total,
                        "is_custom_price": is_custom,
                        "is_custom_product": False,
                        "is_vegetable": True,
                    })
                    bill_items.append(item_model)

            # ====================================================
            # 5. VALIDATE BILL TOTALS, DISCOUNT, AND PAYMENT
            # ====================================================
            subtotal = subtotal.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            total_tax = total_tax.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

            if discount_amount > subtotal:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Discount amount ₹{discount_amount:.2f} cannot be greater than subtotal ₹{subtotal:.2f}.",
                )

            total_amount = max(subtotal + total_tax - discount_amount, MONEY_ZERO).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

            if paid_amount > total_amount:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Paid amount ₹{paid_amount:.2f} cannot be greater than bill total ₹{total_amount:.2f}.",
                )

            if payment_method == "KADAN" and paid_amount != MONEY_ZERO:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Payment method KADAN requires paid amount to be ₹0.00.",
                )

            if payment_method in {"CASH", "UPI"} and total_amount > MONEY_ZERO and paid_amount <= MONEY_ZERO:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"{payment_method} payment requires paid amount greater than ₹0.00.",
                )

            kadan_amount = max(total_amount - paid_amount, MONEY_ZERO).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

            if paid_amount == total_amount and payment_method == "KADAN" and total_amount > MONEY_ZERO:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="A fully paid bill cannot use KADAN payment method.",
                )

            if kadan_amount > MONEY_ZERO:
                if not customer_name or not customer_phone:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Customer name and phone number are required for an unpaid Kadan balance.",
                    )
                if not re.fullmatch(r"[6-9][0-9]{9}", customer_phone):
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="A valid customer phone number is required for Kadan bills.",
                    )

            # ====================================================
            # 6. CUSTOMER CREATION OR LOOKUP
            # ====================================================
            profiler.start_stage("customer_lookup")
            customer = None
            if customer_phone:
                customer = await bill_repository.get_or_create_customer(
                    db=db,
                    tenant_id=tenant_id,
                    name=customer_name or "Walk-in Customer",
                    phone=customer_phone,
                )

            # ====================================================
            # 7. GENERATE BILL NUMBER & PERSIST BILL
            # ====================================================
            profiler.start_stage("bill_number_generation")
            bill_number = await bill_repository.generate_next_bill_number(db=db, tenant_id=tenant_id)

            profiler.start_stage("bill_insertion")
            bill = await bill_repository.create_bill(
                db=db,
                bill={
                    "id": uuid.uuid4(),
                    "tenant_id": tenant_id,
                    "customer_id": customer.id if customer else None,
                    "bill_number": bill_number,
                    "subtotal": subtotal,
                    "discount_amount": discount_amount,
                    "tax_amount": total_tax,
                    "total_amount": total_amount,
                    "status": "COMPLETED",
                    "created_by": user_id,
                },
            )

            # Assign bill_id to all items and insert
            profiler.start_stage("bill_item_insertion")
            for item in bill_items:
                item.bill_id = bill.id

            await bill_repository.create_bill_items(db=db, bill_items=bill_items, flush=False)
            if pv_stock_updates:
                await db.executemany(
                    "UPDATE product_variants SET stock_quantity = $1, updated_at = $2 WHERE id = $3 AND tenant_id = $4",
                    pv_stock_updates,
                )
            if veg_stock_updates:
                await db.executemany(
                    "UPDATE vegetable_items SET stock_kg = $1, updated_at = $2 WHERE id = $3 AND tenant_id = $4",
                    veg_stock_updates,
                )

            # ====================================================
            # 8. CREATE PAYMENT
            # ====================================================
            profiler.start_stage("payment_insertion")
            created_payment = None
            if paid_amount > MONEY_ZERO:
                created_payment = await bill_repository.create_payment(
                    db=db,
                    payment={
                        "id": uuid.uuid4(),
                        "tenant_id": tenant_id,
                        "bill_id": bill.id,
                        "amount": paid_amount,
                        "payment_method": payment_method,
                        "status": "COMPLETED",
                        "created_by": user_id,
                    },
                    flush=False,
                )

            # ====================================================
            # 9. CREATE / UPDATE KADAN ACCOUNT & TRANSACTION
            # ====================================================
            profiler.start_stage("kadan_processing")
            kadan_summary = None
            if kadan_amount > MONEY_ZERO:
                kadan_account = await bill_repository.get_kadan_account(
                    db=db, tenant_id=tenant_id, customer_id=customer.id, for_update=True
                )
                if kadan_account is None:
                    try:
                        async with db.transaction():
                            kadan_account = await bill_repository.create_kadan_account(
                                db=db,
                                kadan_account={
                                    "id": uuid.uuid4(),
                                    "tenant_id": tenant_id,
                                    "customer_id": customer.id,
                                    "outstanding_amount": MONEY_ZERO,
                                    "status": "ACTIVE",
                                },
                            )
                    except asyncpg.UniqueViolationError:
                        kadan_account = await bill_repository.get_kadan_account(
                            db=db, tenant_id=tenant_id, customer_id=customer.id, for_update=True
                        )
                        if kadan_account is None:
                            raise

                current_outstanding = Decimal(str(kadan_account.outstanding_amount or MONEY_ZERO))
                new_outstanding = (current_outstanding + kadan_amount).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                await db.execute(
                    "UPDATE kadan_accounts SET outstanding_amount = $1, status = 'ACTIVE', updated_at = $2 WHERE id = $3",
                    new_outstanding,
                    now_ts,
                    kadan_account.id,
                )

                kadan_tx = await bill_repository.create_kadan_transaction(
                    db=db,
                    transaction={
                        "id": uuid.uuid4(),
                        "tenant_id": tenant_id,
                        "kadan_account_id": kadan_account.id,
                        "bill_id": bill.id,
                        "transaction_type": "CREDIT",
                        "amount": kadan_amount,
                        "balance_after": new_outstanding,
                        "created_by": user_id,
                    },
                )

                kadan_summary = UnifiedKadanSummary(
                    paid_amount=paid_amount,
                    kadan_amount=kadan_amount,
                    outstanding_amount=new_outstanding,
                    transaction_id=kadan_tx.id,
                    account_id=kadan_account.id,
                    transaction_type="CREDIT",
                    balance_after_transaction=new_outstanding,
                    notes=None,
                    created_at=datetime.now(timezone.utc),
                )

            # ====================================================
            # 10. SINGLE ATOMIC COMMIT & IDEMPOTENCY FINALIZATION
            # ====================================================
            # Format response items
            response_items = []
            for item in bill_items:
                response_items.append(
                    UnifiedBillItemResponse(
                        id=item.id,
                        bill_id=item.bill_id,
                        item_type="VEGETABLE" if item.is_vegetable else "PACKAGED",
                        item_name=item.item_name,
                        product_id=item.product_id,
                        product_variant_id=item.product_variant_id,
                        quantity=item.quantity,
                        unit_price=item.unit_price,
                        offer_price=item.offer_price,
                        discount_amount=item.discount_amount,
                        tax_rate=item.tax_rate,
                        tax_amount=item.tax_amount,
                        line_total=item.line_total,
                        is_custom_price=item.is_custom_price,
                        is_custom_product=item.is_custom_product,
                        is_vegetable=item.is_vegetable,
                    )
                )

            response_payments = []
            if created_payment is not None:
                response_payments.append(
                    UnifiedPaymentResponse(
                        id=created_payment.id,
                        amount=created_payment.amount,
                        payment_method=created_payment.payment_method,
                        status=created_payment.status,
                        created_at=datetime.now(timezone.utc),
                    )
                )

            customer_summary = (
                UnifiedCustomerSummary(id=customer.id, name=customer.name, phone=customer.phone)
                if customer
                else None
            )

            response_data = UnifiedBillResponseData(
                bill_id=bill.id,
                bill_number=bill.bill_number,
                customer=customer_summary,
                created_at=datetime.now(timezone.utc),
                subtotal=bill.subtotal,
                discount_amount=bill.discount_amount,
                tax_amount=bill.tax_amount,
                total_amount=bill.total_amount,
                paid_amount=paid_amount,
                kadan_amount=kadan_amount,
                payment_method=payment_method,
                status=bill.status,
                items=response_items,
                payments=response_payments,
                kadan=kadan_summary,
            )

            profiler.start_stage("database_commit")
            if idempotency_record is not None:
                await db.execute(
                    """
                    UPDATE idempotency_records
                    SET status = 'COMPLETED', bill_id = $1, response_json = $2
                    WHERE id = $3
                    """,
                    bill.id,
                    json.dumps(response_data.model_dump(mode="json")),
                    idempotency_record.id,
                )

            await db.commit()

            # Unified Post-Commit Cache Invalidation (Single Batched Round-Trip)
            profiler.start_stage("redis_invalidation")
            try:
                from app.core.cache import cache_service

                bill_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                bill_month = datetime.now(timezone.utc).strftime("%Y-%m")
                await cache_service.invalidate_after_billing(
                    tenant_id=tenant_id,
                    target_date=bill_date,
                    target_month=bill_month,
                    customer_id=customer.id if customer else None,
                )
            except Exception as cache_exc:
                logger.warning(f"Unified billing cache invalidation warning: {cache_exc}")

            profiler.end_stage()
            perf_metrics = profiler.finish()

            return {
                "bill": bill,
                "idempotent_replay": False,
                "response_data": response_data,
                "perf_metrics": perf_metrics,
            }

        except Exception:
            await db.rollback()
            raise

    async def get_unified_bill_by_id(
        self,
        db: AsyncPGSession,
        tenant_id: uuid.UUID,
        bill_id: uuid.UUID,
    ) -> Optional[UnifiedBillResponseData]:
        """
        Fetch a single bill by ID with all items, payments, customer, and Kadan details.
        """
        bill = await bill_repository.get_bill_by_id(db=db, tenant_id=tenant_id, bill_id=bill_id)
        if bill is None:
            return None

        kadan_tx = await bill_repository.get_kadan_details_for_bill(
            db=db,
            tenant_id=tenant_id,
            bill_id=bill_id,
        )
        return self._format_unified_bill(bill, kadan_tx=kadan_tx)

    async def get_unified_bills(
        self,
        db: AsyncPGSession,
        tenant_id: uuid.UUID,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[UnifiedBillResponseData], int]:
        """
        Fetch paginated unified bills for the tenant using batch loading to avoid N+1 queries.
        """
        total_count = int(
            await db.fetchval(
                "SELECT COUNT(id) FROM bills WHERE tenant_id = $1",
                tenant_id,
            )
            or 0
        )

        bills = await bill_repository.get_bills(db=db, tenant_id=tenant_id, limit=limit, offset=offset)
        if not bills:
            return [], total_count

        bill_ids = [b.id for b in bills]
        kt_rows = await db.fetch(
            """
            SELECT
                kt.*,
                ka.id AS ka_id,
                ka.outstanding_amount AS ka_outstanding_amount,
                ka.status AS ka_status
            FROM kadan_transactions kt
            JOIN kadan_accounts ka ON ka.id = kt.kadan_account_id
            WHERE kt.tenant_id = $1
              AND kt.bill_id = ANY($2::uuid[])
              AND kt.transaction_type = 'CREDIT'
            ORDER BY kt.created_at DESC
            """,
            tenant_id,
            bill_ids,
        )

        kadan_map: dict[uuid.UUID, RowModel] = {}
        for r in kt_rows:
            bid = r["bill_id"]
            if bid and bid not in kadan_map:
                data = dict(r)
                ka_data = {
                    "id": data.pop("ka_id"),
                    "outstanding_amount": data.pop("ka_outstanding_amount"),
                    "status": data.pop("ka_status"),
                }
                tx = RowModel(data)
                tx.kadan_account = RowModel(ka_data)
                kadan_map[bid] = tx

        formatted = [
            self._format_unified_bill(b, kadan_tx=kadan_map.get(b.id))
            for b in bills
        ]
        return formatted, total_count

    def _format_unified_bill(
        self,
        bill: RowModel,
        kadan_tx: Optional[RowModel] = None,
    ) -> UnifiedBillResponseData:
        items = []
        for it in (bill.items or []):
            items.append(
                UnifiedBillItemResponse(
                    id=it.id,
                    bill_id=it.bill_id,
                    item_type="VEGETABLE" if it.is_vegetable else "PACKAGED",
                    item_name=it.item_name,
                    product_id=it.product_id,
                    product_variant_id=it.product_variant_id,
                    quantity=it.quantity,
                    unit_price=it.unit_price,
                    offer_price=it.offer_price,
                    discount_amount=it.discount_amount or MONEY_ZERO,
                    tax_rate=it.tax_rate or MONEY_ZERO,
                    tax_amount=it.tax_amount or MONEY_ZERO,
                    line_total=it.line_total,
                    is_custom_price=it.is_custom_price,
                    is_custom_product=it.is_custom_product,
                    is_vegetable=it.is_vegetable,
                )
            )

        payments = []
        paid_total = MONEY_ZERO
        payment_method = "CASH"
        for p in (bill.payments or []):
            payments.append(
                UnifiedPaymentResponse(
                    id=p.id,
                    amount=p.amount,
                    payment_method=p.payment_method,
                    status=p.status,
                    created_at=p.created_at,
                )
            )
            if (p.status or "").upper() == "COMPLETED":
                paid_total += p.amount
                payment_method = p.payment_method

        cust = None
        if bill.customer:
            cust = UnifiedCustomerSummary(
                id=bill.customer.id,
                name=bill.customer.name,
                phone=bill.customer.phone,
            )

        # Historical KADAN credit and current outstanding account balance
        kadan_sum = None
        kadan_amount = MONEY_ZERO
        if kadan_tx is not None:
            kadan_amount = Decimal(str(kadan_tx.amount)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            account = kadan_tx.kadan_account
            current_outstanding = (
                Decimal(str(account.outstanding_amount)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                if account is not None and account.outstanding_amount is not None
                else Decimal(str(kadan_tx.balance_after or kadan_amount)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            )
            kadan_sum = UnifiedKadanSummary(
                paid_amount=paid_total,
                kadan_amount=kadan_amount,
                outstanding_amount=current_outstanding,
                transaction_id=kadan_tx.id,
                account_id=kadan_tx.kadan_account_id,
                transaction_type=kadan_tx.transaction_type,
                balance_after_transaction=kadan_tx.balance_after,
                notes=kadan_tx.notes,
                created_at=kadan_tx.created_at,
            )
        elif bill.total_amount > paid_total and payment_method == "KADAN":
            # Fallback for unlinked historical bills
            fallback_kadan = max(Decimal(str(bill.total_amount)) - paid_total, MONEY_ZERO)
            if fallback_kadan > MONEY_ZERO:
                kadan_amount = fallback_kadan
                kadan_sum = UnifiedKadanSummary(
                    paid_amount=paid_total,
                    kadan_amount=kadan_amount,
                    outstanding_amount=kadan_amount,
                )

        return UnifiedBillResponseData(
            bill_id=bill.id,
            bill_number=bill.bill_number,
            customer=cust,
            created_at=bill.created_at,
            subtotal=bill.subtotal,
            discount_amount=bill.discount_amount,
            tax_amount=bill.tax_amount,
            total_amount=bill.total_amount,
            paid_amount=paid_total,
            kadan_amount=kadan_amount,
            payment_method=payment_method,
            status=bill.status,
            items=items,
            payments=payments,
            kadan=kadan_sum,
        )


unified_billing_service = UnifiedBillingService()
