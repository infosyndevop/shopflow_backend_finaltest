import calendar
import hashlib
import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

import asyncpg
from fastapi import HTTPException, status

from app.core.cache import cache_service
from app.core.config import settings
from app.core.database import AsyncPGSession, RowModel, to_row_model
from app.core.profiler import BillingStageProfiler
from app.repositories.bill_repository import bill_repository
from app.schemas.bill import BillCreate


# ============================================================
# DETERMINISTIC REQUEST NORMALIZATION & HASHING
# ============================================================

def compute_bill_request_hash(data: BillCreate) -> str:
    """
    Generate a deterministic SHA-256 hash from the validated and normalized bill request.
    - Excludes transport-only headers (idempotency keys).
    - Normalizes customer fields, payment method, amounts, and item lines.
    - Sorts item lines deterministically so line permutations of identical items yield identical hash.
    - Uses exact fixed-point string representation for Decimals.
    """
    normalized_items = []
    for item in data.items:
        item_dict = {
            "variant_id": str(item.variant_id) if item.variant_id else None,
            "quantity": f"{Decimal(str(item.quantity)).quantize(Decimal('0.001'), rounding=ROUND_HALF_UP):.3f}",
            "custom_unit_price": (
                f"{Decimal(str(item.custom_unit_price)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}"
                if item.custom_unit_price is not None
                else None
            ),
            "custom_product_name": (item.custom_product_name or "").strip() if item.custom_product_name else None,
            "custom_mrp": (
                f"{Decimal(str(item.custom_mrp)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}"
                if item.custom_mrp is not None
                else None
            ),
        }
        normalized_items.append(item_dict)

    # Sort items deterministically
    normalized_items.sort(
        key=lambda x: (
            x["variant_id"] or "",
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
        "discount_amount": f"{Decimal(str(data.discount_amount or Decimal('0.00'))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}",
        "paid_amount": f"{Decimal(str(data.paid_amount)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}",
        "payment_method": data.payment_method.strip().upper(),
        "items": normalized_items,
    }

    serialized = json.dumps(normalized_payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


# ============================================================
# CONSTANTS
# ============================================================

MONEY_ZERO = Decimal("0.00")
MONEY_QUANT = Decimal("0.01")

logger = logging.getLogger(__name__)


# ============================================================
# BILLING SERVICE
# ============================================================

class BillingService:

    # ========================================================
    # CREATE BILL
    # ========================================================

    async def create_bill(
        self,
        db: AsyncPGSession,
        tenant_id,
        user_id,
        data: BillCreate,
        idempotency_key: str | None = None,
    ):
        profiler = BillingStageProfiler("legacy_billing.create_bill", tenant_id)
        try:
            await db.begin()

            # ====================================================
            # 0. POSTGRESQL-BACKED IDEMPOTENCY RESERVATION
            # ====================================================
            profiler.start_stage("idempotency_handling")
            idempotency_record = None
            if idempotency_key and idempotency_key.strip():
                clean_idemp_key = idempotency_key.strip()
                request_hash = compute_bill_request_hash(data)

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
                                f"Idempotent bill replay for tenant {tenant_id}, user {user_id}, key {clean_idemp_key}"
                            )
                            cached_dict = json.loads(existing_idemp.response_json)
                            await db.rollback()
                            return {
                                "bill": None,
                                "kadan": None,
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
                        if existing_idemp.status == "COMPLETED":
                            logger.info(
                                f"Reusing expired COMPLETED idempotency key '{clean_idemp_key}' for tenant {tenant_id}, user {user_id}"
                            )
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
                        elif existing_idemp.status == "PENDING":
                            associated_bill = None
                            if existing_idemp.bill_id is not None:
                                bill_row = await db.fetchrow(
                                    "SELECT * FROM bills WHERE id = $1 AND tenant_id = $2 LIMIT 1",
                                    existing_idemp.bill_id,
                                    tenant_id,
                                )
                                associated_bill = to_row_model(bill_row)

                            if associated_bill is not None:
                                logger.info(
                                    f"Recovering unfinalized bill {associated_bill.bill_number} for key '{clean_idemp_key}'"
                                )
                                pay_rows = await db.fetch(
                                    """
                                    SELECT * FROM payments
                                    WHERE tenant_id = $1 AND bill_id = $2 AND status = 'COMPLETED'
                                    ORDER BY created_at ASC
                                    """,
                                    tenant_id,
                                    associated_bill.id,
                                )
                                ktx_rows = await db.fetch(
                                    """
                                    SELECT * FROM kadan_transactions
                                    WHERE tenant_id = $1 AND bill_id = $2 AND transaction_type = 'CREDIT'
                                    ORDER BY created_at ASC
                                    """,
                                    tenant_id,
                                    associated_bill.id,
                                )
                                actual_paid_amount = sum(
                                    (Decimal(str(p["amount"])) for p in pay_rows),
                                    Decimal("0.00"),
                                ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                                actual_kadan_amount = sum(
                                    (Decimal(str(k["amount"])) for k in ktx_rows),
                                    Decimal("0.00"),
                                ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                                bill_total = Decimal(str(associated_bill.total_amount)).quantize(
                                    Decimal("0.01"), rounding=ROUND_HALF_UP
                                )

                                if bill_total > Decimal("0.00") and (actual_paid_amount + actual_kadan_amount) == Decimal("0.00"):
                                    raise HTTPException(
                                        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                                        detail="Financial reconciliation error: payment allocation records missing for existing bill",
                                    )
                                if (actual_paid_amount + actual_kadan_amount) > bill_total:
                                    raise HTTPException(
                                        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                                        detail="Financial reconciliation error: payment allocations exceed bill total",
                                    )

                                methods: list[str] = []
                                for p in pay_rows:
                                    m = (p["payment_method"] or "").strip()
                                    if m and m not in methods:
                                        methods.append(m)
                                if actual_kadan_amount > Decimal("0.00") and not any(m.upper() == "KADAN" for m in methods):
                                    methods.append("KADAN")
                                if methods:
                                    actual_payment_method = ", ".join(methods) if len(methods) > 1 else methods[0]
                                else:
                                    actual_payment_method = "KADAN" if actual_kadan_amount > Decimal("0.00") else (data.payment_method or "CASH")

                                kadan_summary = None
                                if associated_bill.customer_id is not None:
                                    kadan_account = await bill_repository.get_kadan_account(
                                        db=db,
                                        tenant_id=tenant_id,
                                        customer_id=associated_bill.customer_id,
                                        for_update=False,
                                    )
                                    kadan_summary = {
                                        "paid_amount": actual_paid_amount,
                                        "kadan_amount": actual_kadan_amount,
                                        "outstanding_amount": kadan_account.outstanding_amount if kadan_account else actual_kadan_amount,
                                    }

                                cached_resp = {
                                    "bill_id": str(associated_bill.id),
                                    "bill_number": associated_bill.bill_number,
                                    "subtotal": str(associated_bill.subtotal),
                                    "discount_amount": str(associated_bill.discount_amount),
                                    "tax_amount": str(associated_bill.tax_amount),
                                    "total_amount": str(associated_bill.total_amount),
                                    "paid_amount": str(actual_paid_amount),
                                    "kadan_amount": str(actual_kadan_amount),
                                    "payment_method": actual_payment_method,
                                    "created_at": associated_bill.created_at.isoformat() if hasattr(associated_bill.created_at, "isoformat") else str(associated_bill.created_at),
                                }
                                await db.execute(
                                    "UPDATE idempotency_records SET status = 'COMPLETED', response_json = $1 WHERE id = $2",
                                    json.dumps(cached_resp),
                                    existing_idemp.id,
                                )
                                await db.commit()

                                await cache_service.set_idempotency_result(
                                    tenant_id=tenant_id,
                                    user_id=user_id,
                                    idempotency_key=clean_idemp_key,
                                    result_data=cached_resp,
                                )
                                return {
                                    "bill": associated_bill,
                                    "kadan": kadan_summary,
                                    "idempotent_replay": True,
                                    "response_data": cached_resp,
                                }
                            else:
                                logger.warning(
                                    f"Safely recovering expired uncommitted PENDING record '{clean_idemp_key}' for tenant {tenant_id}"
                                )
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
            # 1. NORMALIZE PAYMENT DATA
            # ====================================================
            profiler.start_stage("request_validation")

            payment_method = (
                data.payment_method
                .strip()
                .upper()
            )

            paid_amount = Decimal(
                str(data.paid_amount)
            ).quantize(
                MONEY_QUANT,
                rounding=ROUND_HALF_UP,
            )

            discount_amount = Decimal(
                str(data.discount_amount)
            ).quantize(
                MONEY_QUANT,
                rounding=ROUND_HALF_UP,
            )

            # ====================================================
            # 2. VALIDATE PAYMENT METHOD
            # ====================================================

            allowed_methods = {
                "CASH",
                "UPI",
                "KADAN",
            }

            if payment_method not in allowed_methods:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        "Invalid payment method. "
                        "Use CASH, UPI, or KADAN."
                    ),
                )

            if paid_amount < MONEY_ZERO:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Paid amount cannot be negative.",
                )

            if discount_amount < MONEY_ZERO:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Discount amount cannot be negative.",
                )

            # ====================================================
            # 3. CHECK DUPLICATE VARIANTS
            # ====================================================

            variant_ids = [
                item.variant_id
                for item in data.items
                if item.variant_id is not None
            ]

            if len(variant_ids) != len(set(variant_ids)):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        "Duplicate product variants are not allowed. "
                        "Increase the quantity instead."
                    ),
                )

            # ====================================================
            # 4. LOAD PRODUCT VARIANTS
            # (only for registered-product lines)
            # ====================================================
            profiler.start_stage("product_variant_lookup")
            profiler.start_stage("stock_locking")

            variants = await bill_repository.get_variants_for_billing(
                db=db,
                tenant_id=tenant_id,
                variant_ids=variant_ids,
            )

            if len(variants) != len(variant_ids):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        "One or more products were not found, "
                        "inactive, or do not belong to this shop."
                    ),
                )

            variant_map = {
                variant.id: variant
                for variant in variants
            }

            # ====================================================
            # 5. CUSTOMER VALIDATION
            # ====================================================

            customer_name = data.customer_name
            customer_phone = data.customer_phone

            if customer_name:
                customer_name = customer_name.strip()

            if customer_phone:
                customer_phone = (
                    customer_phone
                    .strip()
                    .replace(" ", "")
                    .replace("-", "")
                )

                if customer_phone.startswith("+91"):
                    customer_phone = customer_phone[3:]

            # Name and phone must be provided together.
            if (
                customer_name
                and not customer_phone
            ) or (
                customer_phone
                and not customer_name
            ):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        "Customer name and phone number "
                        "must be provided together."
                    ),
                )

            customer = None

            # ====================================================
            # 6. FIND EXISTING CUSTOMER
            # ====================================================
            profiler.start_stage("customer_lookup")

            if customer_name and customer_phone:

                customer = (
                    await bill_repository.get_customer_by_phone(
                        db=db,
                        tenant_id=tenant_id,
                        phone=customer_phone,
                    )
                )

            # ====================================================
            # 7. CALCULATE BILL
            # ====================================================

            subtotal = MONEY_ZERO
            total_tax = MONEY_ZERO

            bill_items = []

            for item in data.items:

                # =================================================
                # CUSTOM PRODUCT LINE (no product master record)
                # =================================================
                #
                # Rules:
                # - product_id = NULL, product_variant_id = NULL
                # - MRP is the final price; no GST is calculated.
                # - No stock is deducted.
                # - is_custom_product = True, is_vegetable = False
                #
                # =================================================

                if item.variant_id is None:

                    custom_name = (item.custom_product_name or "").strip()
                    if not custom_name:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail="custom_product_name is required for custom product lines.",
                        )

                    custom_mrp = Decimal(
                        str(item.custom_mrp)
                    ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

                    if custom_mrp <= MONEY_ZERO:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail="custom_mrp must be greater than zero.",
                        )

                    quantity = Decimal(str(item.quantity)).quantize(
                        Decimal("0.001"), rounding=ROUND_HALF_UP,
                    )

                    if quantity <= MONEY_ZERO:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Product quantity must be greater than zero.",
                        )

                    gross_amount = (custom_mrp * quantity).quantize(
                        MONEY_QUANT, rounding=ROUND_HALF_UP,
                    )

                    subtotal += gross_amount
                    # total_tax unchanged — no GST on custom products

                    bill_item = RowModel({
                        "product_id": None,
                        "product_variant_id": None,
                        "item_name": custom_name,
                        "quantity": quantity,
                        "unit_price": custom_mrp,
                        "offer_price": None,
                        "discount_amount": MONEY_ZERO,
                        "tax_rate": MONEY_ZERO,
                        "tax_amount": MONEY_ZERO,
                        "line_total": gross_amount,
                        "is_custom_price": False,
                        "is_custom_product": True,
                        "is_vegetable": False,
                    })

                    # Custom products have no variant; pass None so the
                    # stock-update loop skips them safely.
                    bill_items.append(
                        {
                            "model": bill_item,
                            "variant": None,
                            "quantity": quantity,
                            "is_custom_product": True,
                        }
                    )

                    logger.info(
                        "SHOPFLOW_BILL_PRICE | PATH=CUSTOM_PRODUCT | "
                        "tenant_id=%s name=%s custom_mrp=%s "
                        "quantity=%s line_total=%s",
                        tenant_id,
                        custom_name,
                        custom_mrp,
                        quantity,
                        gross_amount,
                    )

                    continue

                # =================================================
                # REGISTERED PRODUCT LINE
                # =================================================

                # GET VARIANT

                variant = variant_map.get(
                    item.variant_id
                )

                if variant is None:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=(
                            f"Product variant "
                            f"{item.variant_id} was not found."
                        ),
                    )

                # =================================================
                # QUANTITY
                # =================================================

                quantity = Decimal(
                    str(item.quantity)
                )

                if quantity <= MONEY_ZERO:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=(
                            "Product quantity must be "
                            "greater than zero."
                        ),
                    )

                # =================================================
                # STOCK VALIDATION
                # =================================================

                stock_quantity = Decimal(
                    str(
                        variant.stock_quantity
                        if variant.stock_quantity is not None
                        else MONEY_ZERO
                    )
                )

                if stock_quantity < quantity:

                    product_name = (
                        variant.product.name
                        if variant.product
                        else "Unknown product"
                    )

                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=(
                            f"Insufficient stock for "
                            f"'{product_name}'. "
                            f"Available: {stock_quantity}, "
                            f"Requested: {quantity}."
                        ),
                    )

                # =================================================
                # PRICE SELECTION
                # =================================================
                #
                # PATH A: custom_unit_price provided by frontend
                #   -> use custom price as-is, no GST, tax = 0
                #
                # PATH B: no custom price (null / omitted)
                #   -> existing offer_price / selling_price logic
                #   -> existing GST calculation
                #
                # =================================================

                selling_price = Decimal(
                    str(
                        variant.selling_price
                        if variant.selling_price is not None
                        else MONEY_ZERO
                    )
                ).quantize(
                    MONEY_QUANT,
                    rounding=ROUND_HALF_UP,
                )

                # Always use the offer price loaded from the saved
                # ProductVariant row, not a client-supplied price.
                # A valid offer must be positive and strictly below
                # the original selling price.
                offer_price = None
                if variant.offer_price is not None:
                    offer_price = Decimal(
                        str(variant.offer_price)
                    ).quantize(
                        MONEY_QUANT,
                        rounding=ROUND_HALF_UP,
                    )

                offer_applied = (
                    offer_price is not None
                    and offer_price > MONEY_ZERO
                    and offer_price < selling_price
                )

                # --------------------------------------------------
                # PATH A: CUSTOM UNIT PRICE
                # --------------------------------------------------

                if item.custom_unit_price is not None:

                    custom_price = Decimal(
                        str(item.custom_unit_price)
                    ).quantize(
                        MONEY_QUANT,
                        rounding=ROUND_HALF_UP,
                    )

                    if custom_price <= MONEY_ZERO:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=(
                                "Custom unit price must be "
                                "greater than zero."
                            ),
                        )

                    unit_price = custom_price
                    tax_rate = MONEY_ZERO
                    tax_amount = MONEY_ZERO
                    gross_amount = (
                        custom_price * quantity
                    ).quantize(
                        MONEY_QUANT,
                        rounding=ROUND_HALF_UP,
                    )
                    line_total = gross_amount
                    is_custom_price_flag = True

                    logger.info(
                        "SHOPFLOW_BILL_PRICE | PATH=CUSTOM | "
                        "tenant_id=%s variant_id=%s "
                        "product_id=%s quantity=%s "
                        "db_selling_price=%s custom_price=%s "
                        "tax=0 line_total=%s",
                        tenant_id,
                        variant.id,
                        variant.product_id,
                        quantity,
                        selling_price,
                        custom_price,
                        line_total,
                    )

                # --------------------------------------------------
                # PATH B: NORMAL DATABASE PRICE + EXISTING GST LOGIC
                # --------------------------------------------------

                else:

                    unit_price = (
                        offer_price if offer_applied else selling_price
                    )

                    unit_price = unit_price.quantize(
                        MONEY_QUANT,
                        rounding=ROUND_HALF_UP,
                    )

                    tax_rate = Decimal(
                        str(
                            variant.tax_rate
                            if variant.tax_rate is not None
                            else MONEY_ZERO
                        )
                    )

                    if tax_rate < MONEY_ZERO:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Tax rate cannot be negative.",
                        )

                    gross_amount = (
                        unit_price * quantity
                    ).quantize(
                        MONEY_QUANT,
                        rounding=ROUND_HALF_UP,
                    )

                    tax_amount = (
                        gross_amount
                        * tax_rate
                        / Decimal("100")
                    ).quantize(
                        MONEY_QUANT,
                        rounding=ROUND_HALF_UP,
                    )

                    line_total = (
                        gross_amount + tax_amount
                    ).quantize(
                        MONEY_QUANT,
                        rounding=ROUND_HALF_UP,
                    )

                    is_custom_price_flag = False

                    logger.info(
                        "SHOPFLOW_BILL_PRICE | PATH=NORMAL | "
                        "tenant_id=%s variant_id=%s "
                        "product_id=%s quantity=%s selling_price=%s "
                        "db_offer_price=%s offer_applied=%s "
                        "selected_unit_price=%s tax_rate=%s tax_amount=%s",
                        tenant_id,
                        variant.id,
                        variant.product_id,
                        quantity,
                        selling_price,
                        offer_price,
                        offer_applied,
                        unit_price,
                        tax_rate,
                        tax_amount,
                    )

                # =================================================
                # UPDATE BILL TOTALS
                # =================================================

                subtotal += gross_amount
                total_tax += tax_amount

                # =================================================
                # CREATE BILL ITEM
                # =================================================

                bill_item = RowModel({
                    "product_id": variant.product_id,
                    "product_variant_id": variant.id,
                    "item_name": (
                        variant.product.name
                        if variant.product
                        else "Unknown product"
                    ),
                    "quantity": quantity,
                    "unit_price": unit_price,
                    "offer_price": (
                        unit_price
                        if (not is_custom_price_flag and offer_applied)
                        else None
                    ),
                    "discount_amount": MONEY_ZERO,
                    "tax_rate": tax_rate,
                    "tax_amount": tax_amount,
                    "line_total": line_total,
                    "is_custom_price": is_custom_price_flag,
                    "is_custom_product": False,
                    "is_vegetable": False,
                })

                bill_items.append(
                    {
                        "model": bill_item,
                        "variant": variant,
                        "quantity": quantity,
                        "is_custom_product": False,
                    }
                )

            # ====================================================
            # 8. VALIDATE DISCOUNT
            # ====================================================
            #
            # Discount cannot exceed subtotal.
            #
            # Example:
            # subtotal = 300
            # discount = 30 -> valid
            #
            # subtotal = 300
            # discount = 350 -> invalid
            #
            # ====================================================

            if discount_amount > subtotal:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"Discount amount ₹{discount_amount:.2f} "
                        f"cannot be greater than subtotal "
                        f"₹{subtotal:.2f}."
                    ),
                )

            # ====================================================
            # 9. FINAL BILL TOTAL
            # ====================================================
            #
            # IMPORTANT:
            #
            # final total =
            # subtotal
            # + tax
            # - discount
            #
            # Discount is NOT a payment.
            # Discount is NOT Kadan.
            #
            # ====================================================

            total_amount = (
                subtotal
                + total_tax
                - discount_amount
            ).quantize(
                MONEY_QUANT,
                rounding=ROUND_HALF_UP,
            )

            if total_amount < MONEY_ZERO:
                total_amount = MONEY_ZERO

            outstanding_amount = (
                total_amount - paid_amount
            ).quantize(
                MONEY_QUANT,
                rounding=ROUND_HALF_UP,
            )

            logger.info(
                "Billing payment audit | tenant_id=%s subtotal=%s "
                "tax=%s discount=%s final_total=%s paid_amount=%s "
                "outstanding=%s payment_method=%s",
                tenant_id,
                subtotal,
                total_tax,
                discount_amount,
                total_amount,
                paid_amount,
                max(outstanding_amount, MONEY_ZERO),
                payment_method,
            )

            # ====================================================
            # 10. PAYMENT VALIDATION
            # ====================================================

            if paid_amount > total_amount:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"Paid amount ₹{paid_amount:.2f} "
                        f"cannot be greater than bill total "
                        f"₹{total_amount:.2f}."
                    ),
                )

            # ====================================================
            # 11. KADAN PAYMENT METHOD
            # ====================================================

            if payment_method == "KADAN":

                if paid_amount != MONEY_ZERO:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=(
                            "Payment method KADAN requires "
                            "paid amount to be ₹0.00."
                        ),
                    )

            # ====================================================
            # 12. CASH / UPI VALIDATION
            # ====================================================
            #
            # If the final bill is greater than zero,
            # CASH / UPI must have a positive payment.
            #
            # Zero-value bills created by a 100% discount
            # are allowed.
            #
            # ====================================================

            if (
                payment_method in {"CASH", "UPI"}
                and total_amount > MONEY_ZERO
                and paid_amount <= MONEY_ZERO
            ):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"{payment_method} payment requires "
                        "paid amount greater than ₹0.00."
                    ),
                )

            # ====================================================
            # 13. CALCULATE KADAN
            # ====================================================
            #
            # THIS IS THE MOST IMPORTANT RULE:
            #
            # Kadan =
            #
            # FINAL DISCOUNTED TOTAL - ACTUAL PAYMENT
            #
            # NOT:
            #
            # subtotal - payment
            #
            # NOT:
            #
            # discount amount
            #
            # ====================================================

            kadan_amount = (
                total_amount - paid_amount
            ).quantize(
                MONEY_QUANT,
                rounding=ROUND_HALF_UP,
            )

            if kadan_amount < MONEY_ZERO:
                kadan_amount = MONEY_ZERO

            # Diagnostic: capture the exact server-side amounts used to
            # determine whether this bill has an unpaid Kadan balance.
            # This does not change payment or Kadan calculations.
            logger.warning(
                "BILLING_DIAGNOSTIC | tenant_id=%s | subtotal=%s | "
                "tax=%s | discount=%s | total=%s | paid=%s | "
                "kadan=%s | method=%s",
                tenant_id,
                subtotal,
                total_tax,
                discount_amount,
                total_amount,
                paid_amount,
                kadan_amount,
                payment_method,
            )

            # ====================================================
            # 14. CUSTOMER REQUIRED FOR KADAN
            # ====================================================

            if kadan_amount > MONEY_ZERO:

                if (
                    not customer_name
                    or not customer_phone
                ):
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=(
                            "The payment is below the backend-calculated "
                            f"final bill total. Final total: ₹{total_amount:.2f}; "
                            f"received: ₹{paid_amount:.2f}; "
                            f"unpaid balance: ₹{kadan_amount:.2f}. "
                            "If the customer paid in full, compare the "
                            "Billing price audit and Billing payment audit "
                            "entries in Render logs. Customer name and phone "
                            "are required only when recording a genuine "
                            "outstanding Kadan balance."
                        ),
                    )

                if not re.match(
                    r"^[6-9][0-9]{9}$",
                    customer_phone,
                ):
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=(
                            "A valid customer phone number "
                            "is required for Kadan bills."
                        ),
                    )

            elif customer_phone:

                if not re.match(
                    r"^[6-9][0-9]{9}$",
                    customer_phone,
                ):
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=(
                            "A valid customer phone number "
                            "is required."
                        ),
                    )

            # ====================================================
            # 15. FULL PAYMENT CANNOT USE KADAN
            # ====================================================

            if (
                paid_amount == total_amount
                and payment_method == "KADAN"
                and total_amount > MONEY_ZERO
            ):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        "A fully paid bill cannot use "
                        "KADAN payment method."
                    ),
                )

            # ====================================================
            # 16. CREATE CUSTOMER IF NEW
            # ====================================================

            if (
                customer is None
                and customer_name
                and customer_phone
            ):
                customer = (
                    await bill_repository.get_or_create_customer(
                        db=db,
                        tenant_id=tenant_id,
                        name=customer_name,
                        phone=customer_phone,
                    )
                )

            # ====================================================
            # 17. GENERATE BILL NUMBER
            # ====================================================
            profiler.start_stage("bill_number_generation")

            bill_number = (
                await bill_repository.generate_next_bill_number(
                    db=db,
                    tenant_id=tenant_id,
                )
            )

            # ====================================================
            # 18. CREATE BILL
            # ====================================================
            profiler.start_stage("bill_insertion")

            bill = await bill_repository.create_bill(
                db=db,
                bill={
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

            profiler.start_stage("bill_item_insertion")

            items_to_persist = []
            stock_updates = []
            now_ts = datetime.now(timezone.utc)
            for item_data in bill_items:
                bill_item = item_data["model"]
                variant = item_data["variant"]
                quantity = item_data["quantity"]

                bill_item.bill_id = bill.id
                items_to_persist.append(bill_item)

                if item_data.get("is_custom_product"):
                    continue

                await bill_repository.update_stock(
                    variant=variant,
                    quantity=quantity,
                )
                stock_updates.append((variant.stock_quantity, now_ts, variant.id, tenant_id))

            await bill_repository.create_bill_items(
                db=db,
                bill_items=items_to_persist,
                flush=False,
            )
            if stock_updates:
                await db.executemany(
                    "UPDATE product_variants SET stock_quantity = $1, updated_at = $2 WHERE id = $3 AND tenant_id = $4",
                    stock_updates,
                )

            profiler.start_stage("payment_insertion")

            if paid_amount > MONEY_ZERO:
                await bill_repository.create_payment(
                    db=db,
                    payment={
                        "tenant_id": tenant_id,
                        "bill_id": bill.id,
                        "amount": paid_amount,
                        "payment_method": payment_method,
                        "status": "COMPLETED",
                        "created_by": user_id,
                    },
                    flush=False,
                )

            profiler.start_stage("kadan_processing")

            kadan_summary = None
            kadan_account = None

            if kadan_amount > MONEY_ZERO:
                if customer is None:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Customer is required for Kadan.",
                    )

                kadan_account = await bill_repository.get_kadan_account(
                    db=db,
                    tenant_id=tenant_id,
                    customer_id=customer.id,
                    for_update=True,
                )

                if kadan_account is None:
                    try:
                        async with db.transaction():
                            kadan_account = await bill_repository.create_kadan_account(
                                db=db,
                                kadan_account={
                                    "tenant_id": tenant_id,
                                    "customer_id": customer.id,
                                    "outstanding_amount": MONEY_ZERO,
                                    "status": "ACTIVE",
                                },
                            )
                    except asyncpg.UniqueViolationError:
                        kadan_account = await bill_repository.get_kadan_account(
                            db=db,
                            tenant_id=tenant_id,
                            customer_id=customer.id,
                            for_update=True,
                        )
                        if kadan_account is None:
                            raise

                current_outstanding = Decimal(
                    str(
                        kadan_account.outstanding_amount
                        if kadan_account.outstanding_amount is not None
                        else MONEY_ZERO
                    )
                )
                new_outstanding = (current_outstanding + kadan_amount).quantize(
                    MONEY_QUANT, rounding=ROUND_HALF_UP
                )
                await db.execute(
                    "UPDATE kadan_accounts SET outstanding_amount = $1, status = 'ACTIVE', updated_at = $2 WHERE id = $3",
                    new_outstanding,
                    now_ts,
                    kadan_account.id,
                )

                await bill_repository.create_kadan_transaction(
                    db=db,
                    transaction={
                        "tenant_id": tenant_id,
                        "kadan_account_id": kadan_account.id,
                        "bill_id": bill.id,
                        "transaction_type": "CREDIT",
                        "amount": kadan_amount,
                        "balance_after": new_outstanding,
                        "created_by": user_id,
                    },
                )

                kadan_summary = {
                    "paid_amount": paid_amount,
                    "kadan_amount": kadan_amount,
                    "outstanding_amount": new_outstanding,
                }
            else:
                kadan_summary = {
                    "paid_amount": paid_amount,
                    "kadan_amount": MONEY_ZERO,
                    "outstanding_amount": MONEY_ZERO,
                }

            # ====================================================
            # 22. AUDIT LOGS
            # ====================================================

            from app.services.audit_service import log as audit_log

            await audit_log(
                db=db,
                tenant_id=tenant_id,
                user_id=user_id,
                action="BILL_CREATED",
                entity_type="bill",
                entity_id=bill.id,
                description=(
                    f"Bill {bill.bill_number} created"
                ),
                new_values={
                    "bill_number": bill.bill_number,
                    "subtotal": str(subtotal),
                    "discount_amount": str(
                        discount_amount
                    ),
                    "tax_amount": str(total_tax),
                    "total_amount": str(
                        total_amount
                    ),
                    "paid_amount": str(
                        paid_amount
                    ),
                    "kadan_amount": str(
                        kadan_amount
                    ),
                },
                flush=False,
            )

            # ----------------------------------------------------
            # STOCK AUDIT
            # ----------------------------------------------------

            for item_data in bill_items:

                variant = item_data["variant"]

                # No stock was deducted for custom products.
                if item_data.get("is_custom_product"):
                    continue

                await audit_log(
                    db=db,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    action="STOCK_DECREASED_BY_BILL",
                    entity_type="product_variant",
                    entity_id=variant.id,
                    description=(
                        f"Stock decreased by "
                        f"{item_data['quantity']} "
                        f"for bill {bill.bill_number}"
                    ),
                    new_values={
                        "quantity_decreased": str(
                            item_data["quantity"]
                        ),
                    },
                    flush=False,
                )

            # ----------------------------------------------------
            # PAYMENT AUDIT
            # ----------------------------------------------------

            if paid_amount > MONEY_ZERO:

                await audit_log(
                    db=db,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    action="PAYMENT_CREATED",
                    entity_type="bill",
                    entity_id=bill.id,
                    description=(
                        f"Payment of ₹{paid_amount:.2f} "
                        f"via {payment_method} received"
                    ),
                    new_values={
                        "amount": str(paid_amount),
                        "method": payment_method,
                    },
                    flush=False,
                )

            # ----------------------------------------------------
            # KADAN AUDIT
            # ----------------------------------------------------

            if kadan_amount > MONEY_ZERO:

                await audit_log(
                    db=db,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    action="KADAN_TRANSACTION_CREATED",
                    entity_type="kadan_account",
                    entity_id=kadan_account.id,
                    description=(
                        f"Kadan of ₹{kadan_amount:.2f} "
                        f"added from bill "
                        f"{bill.bill_number}"
                    ),
                    new_values={
                        "kadan_amount": str(
                            kadan_amount
                        ),
                    },
                    flush=False,
                )

            # ====================================================
            # 23. COMMIT (WITH IDEMPOTENCY RECORD ATOMICTY)
            # ====================================================
            profiler.start_stage("database_commit")

            response_dict = None
            if idempotency_record is not None:
                response_dict = {
                    "bill_id": str(bill.id),
                    "bill_number": bill.bill_number,
                    "subtotal": str(bill.subtotal),
                    "discount_amount": str(bill.discount_amount),
                    "tax_amount": str(bill.tax_amount),
                    "total_amount": str(bill.total_amount),
                    "paid_amount": str(paid_amount),
                    "kadan_amount": str(kadan_amount),
                    "payment_method": payment_method,
                    "created_at": bill.created_at.isoformat() if hasattr(bill.created_at, "isoformat") else str(bill.created_at),
                }
                await db.execute(
                    """
                    UPDATE idempotency_records
                    SET status = 'COMPLETED', bill_id = $1, response_json = $2
                    WHERE id = $3
                    """,
                    bill.id,
                    json.dumps(response_dict),
                    idempotency_record.id,
                )

            await db.commit()

            # ====================================================
            # 24. RESPONSE PREPARATION
            # ====================================================
            # Use committed in-memory bill object directly to eliminate
            # redundant 4-query reload via get_bill_by_id.
            if bill.created_at is None:
                bill.created_at = datetime.now(timezone.utc)
            created_bill = bill

            profiler.end_stage()
            perf_metrics = profiler.finish()

            # ====================================================
            # 25. RETURN
            # ====================================================

            return {
                "bill": created_bill,
                "kadan": kadan_summary,
                "idempotent_replay": False,
                "response_data": response_dict,
                "perf_metrics": perf_metrics,
            }

        # ========================================================
        # EXPECTED BUSINESS ERROR
        # ========================================================

        except HTTPException:
            await db.rollback()
            raise

        # ========================================================
        # UNEXPECTED ERROR
        # ========================================================

        except Exception as exc:

            await db.rollback()

            logger.exception(
                "Failed to create bill"
            )

            raise HTTPException(
                status_code=(
                    status.HTTP_500_INTERNAL_SERVER_ERROR
                ),
                detail=(
                    "Failed to create bill. "
                    "Please try again."
                ),
            ) from exc

    # ========================================================
    # DATE SUMMARY
    # ========================================================

    async def get_date_summary(
        self,
        db: AsyncPGSession,
        tenant_id,
        target_date_str: str,
    ):
        try:
            dt = datetime.strptime(
                target_date_str,
                "%Y-%m-%d",
            ).date()

        except ValueError:

            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Invalid date format. "
                    "Use YYYY-MM-DD"
                ),
            )

        # ====================================================
        # ASIA / KOLKATA
        # ====================================================

        ist = timezone(
            timedelta(hours=5, minutes=30),
            name="Asia/Kolkata",
        )

        date_start = datetime(
            dt.year,
            dt.month,
            dt.day,
            tzinfo=ist,
        )

        date_end = (
            date_start
            + timedelta(days=1)
        )

        # ====================================================
        # MONTH RANGE
        # ====================================================

        _, last_day = calendar.monthrange(
            dt.year,
            dt.month,
        )

        month_start = datetime(
            dt.year,
            dt.month,
            1,
            tzinfo=ist,
        )

        month_end = month_start + timedelta(
            days=last_day
        )

        # ====================================================
        # MONTH STATS
        # ====================================================

        month_stats = (
            await bill_repository.get_date_summary_stats(
                db=db,
                tenant_id=tenant_id,
                start_date=month_start,
                end_date=month_end,
            )
        )

        # ====================================================
        # DATE STATS
        # ====================================================

        date_stats = (
            await bill_repository.get_date_summary_stats(
                db=db,
                tenant_id=tenant_id,
                start_date=date_start,
                end_date=date_end,
            )
        )

        # ====================================================
        # BILLS
        # ====================================================

        bills = (
            await bill_repository.get_bills_by_date_range(
                db=db,
                tenant_id=tenant_id,
                start_date=date_start,
                end_date=date_end,
            )
        )

        return {
            "date": target_date_str,

            "month": (
                f"{dt.year}-{dt.month:02d}"
            ),

            "month_summary": month_stats,

            "date_summary": date_stats,

            "bills": [
                {
                    "id": bill.id,
                    "bill_number": bill.bill_number,
                    "total_amount": bill.total_amount,
                    "status": bill.status,
                    "created_at": bill.created_at,
                }
                for bill in bills
            ],
        }

    # ========================================================
    # DELETE BILL (SAFE CANCELLATION + STOCK RESTORATION)
    # ========================================================

    async def _cancel_locked_bill(
        self,
        db: AsyncPGSession,
        tenant_id,
        user_id,
        bill: RowModel,
        *,
        is_number_lookup: bool = False,
    ) -> dict:
        from app.services.audit_service import log as audit_log

        now_ts = datetime.now(timezone.utc)
        restored_items = []

        variant_ids = [
            item.product_variant_id
            for item in bill.items
            if item.product_variant_id is not None
        ]
        veg_product_ids = [
            item.product_id
            for item in bill.items
            if item.product_variant_id is None and item.product_id is not None
        ]

        variant_map = await bill_repository.get_variants_for_cancellation(
            db=db,
            tenant_id=tenant_id,
            variant_ids=variant_ids,
        )
        veg_map = await bill_repository.get_vegetables_for_cancellation(
            db=db,
            tenant_id=tenant_id,
            product_ids=veg_product_ids,
        )

        pv_updates = []
        veg_updates = []
        action_stock = (
            "STOCK_RESTORED_BY_BILL_CANCELLATION"
            if is_number_lookup
            else "STOCK_RESTORED_BY_BILL_DELETION"
        )
        verb = "cancellation" if is_number_lookup else "deletion"

        for item in bill.items:
            if item.product_variant_id is not None:
                variant = variant_map.get(item.product_variant_id)
                if variant is not None:
                    new_qty = Decimal(str(variant.stock_quantity)) + Decimal(str(item.quantity))
                    variant.stock_quantity = new_qty
                    pv_updates.append((new_qty, now_ts, variant.id, tenant_id))
                    restored_items.append({
                        "type": "variant",
                        "name": item.item_name,
                        "variant_id": str(variant.id),
                        "quantity_restored": str(item.quantity),
                        "stock_after": str(new_qty),
                    })
                    await audit_log(
                        db=db,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        action=action_stock,
                        entity_type="product_variant",
                        entity_id=variant.id,
                        description=f"Restored {item.quantity} units to variant {variant.id} from bill {bill.bill_number} {verb}",
                        new_values={
                            "bill_id": str(bill.id),
                            "bill_number": bill.bill_number,
                            "quantity_restored": str(item.quantity),
                            "stock_quantity": str(new_qty),
                        },
                        flush=False,
                    )
            elif item.product_id is not None:
                veg_item = veg_map.get(item.product_id)
                if veg_item is not None:
                    new_kg = Decimal(str(veg_item.stock_kg)) + Decimal(str(item.quantity))
                    veg_item.stock_kg = new_kg
                    veg_updates.append((new_kg, now_ts, veg_item.id, tenant_id))
                    restored_items.append({
                        "type": "vegetable",
                        "name": item.item_name,
                        "product_id": str(item.product_id),
                        "weight_restored": str(item.quantity),
                        "stock_kg_after": str(new_kg),
                    })
                    await audit_log(
                        db=db,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        action=action_stock,
                        entity_type="vegetable_item",
                        entity_id=veg_item.id,
                        description=f"Restored {item.quantity} kg to '{item.item_name}' from bill {bill.bill_number} {verb}",
                        new_values={
                            "bill_id": str(bill.id),
                            "bill_number": bill.bill_number,
                            "weight_restored": str(item.quantity),
                            "stock_kg": str(new_kg),
                        },
                        flush=False,
                    )

        if pv_updates:
            await db.executemany(
                "UPDATE product_variants SET stock_quantity = $1, updated_at = $2 WHERE id = $3 AND tenant_id = $4",
                pv_updates,
            )
        if veg_updates:
            await db.executemany(
                "UPDATE vegetable_items SET stock_kg = $1, updated_at = $2 WHERE id = $3 AND tenant_id = $4",
                veg_updates,
            )

        kadan_tx_row = await db.fetchrow(
            """
            SELECT * FROM kadan_transactions
            WHERE tenant_id = $1 AND bill_id = $2 AND transaction_type = 'CREDIT'
            LIMIT 1
            FOR UPDATE
            """,
            tenant_id,
            bill.id,
        )
        kadan_reversal_summary = None
        if kadan_tx_row is not None:
            account_row = await db.fetchrow(
                """
                SELECT * FROM kadan_accounts
                WHERE id = $1 AND tenant_id = $2
                LIMIT 1
                FOR UPDATE
                """,
                kadan_tx_row["kadan_account_id"],
                tenant_id,
            )
            if account_row is None:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Associated Kadan account could not be found.",
                )

            current_outstanding = Decimal(str(account_row["outstanding_amount"] or MONEY_ZERO))
            credit_amount = Decimal(str(kadan_tx_row["amount"]))

            if current_outstanding < credit_amount:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"Cannot {'cancel' if is_number_lookup else 'delete'} bill {bill.bill_number}: "
                        f"customer has already paid towards this Kadan balance, making reversal unsafe "
                        f"(current outstanding ₹{current_outstanding:.2f} is less than bill Kadan credit of ₹{credit_amount:.2f})."
                    ),
                )

            new_outstanding = (current_outstanding - credit_amount).quantize(
                MONEY_QUANT, rounding=ROUND_HALF_UP
            )
            new_acc_status = "SETTLED" if new_outstanding == MONEY_ZERO else "ACTIVE"
            await db.execute(
                "UPDATE kadan_accounts SET outstanding_amount = $1, status = $2, updated_at = $3 WHERE id = $4",
                new_outstanding,
                new_acc_status,
                now_ts,
                account_row["id"],
            )

            await bill_repository.create_kadan_transaction(
                db=db,
                transaction={
                    "tenant_id": tenant_id,
                    "kadan_account_id": account_row["id"],
                    "bill_id": bill.id,
                    "transaction_type": "REVERSAL",
                    "amount": credit_amount,
                    "balance_after": new_outstanding,
                    "notes": f"Reversal for {'cancelled' if is_number_lookup else 'deleted'} bill {bill.bill_number}",
                    "created_by": user_id,
                },
            )

            await audit_log(
                db=db,
                tenant_id=tenant_id,
                user_id=user_id,
                action="KADAN_REVERSED_BY_BILL_CANCELLATION" if is_number_lookup else "KADAN_REVERSED_BY_BILL_DELETION",
                entity_type="kadan_account",
                entity_id=account_row["id"],
                description=f"Kadan credit of ₹{credit_amount:.2f} reversed due to {verb} of bill {bill.bill_number}",
                new_values={
                    "bill_id": str(bill.id),
                    "bill_number": bill.bill_number,
                    "reversed_amount": str(credit_amount),
                    "outstanding_amount": str(new_outstanding),
                },
            )
            kadan_reversal_summary = {
                "account_id": str(account_row["id"]),
                "reversed_amount": str(credit_amount),
                "outstanding_amount": str(new_outstanding),
            }

        pay_rows = await db.fetch(
            "SELECT id, amount FROM payments WHERE bill_id = $1 AND tenant_id = $2 FOR UPDATE",
            bill.id,
            tenant_id,
        )
        if pay_rows:
            await db.execute(
                "UPDATE payments SET status = 'CANCELLED' WHERE bill_id = $1 AND tenant_id = $2",
                bill.id,
                tenant_id,
            )
            for pr in pay_rows:
                await audit_log(
                    db=db,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    action="PAYMENT_CANCELLED",
                    entity_type="payment",
                    entity_id=pr["id"],
                    description=f"Payment of ₹{Decimal(str(pr['amount'])):.2f} cancelled due to {verb} of bill {bill.bill_number}",
                    new_values={
                        "bill_id": str(bill.id),
                        "bill_number": bill.bill_number,
                        "status": "CANCELLED",
                    },
                )

        if is_number_lookup:
            await db.execute(
                "UPDATE bills SET status = 'CANCELLED', cancelled_by = $1, cancelled_at = $2, updated_at = $2 WHERE id = $3 AND tenant_id = $4",
                user_id,
                now_ts,
                bill.id,
                tenant_id,
            )
            await audit_log(
                db=db,
                tenant_id=tenant_id,
                user_id=user_id,
                action="BILL_CANCELLED",
                entity_type="bill",
                entity_id=bill.id,
                description=f"Bill {bill.bill_number} cancelled by user {user_id}",
                new_values={
                    "bill_number": bill.bill_number,
                    "status": "CANCELLED",
                    "cancelled_by": str(user_id),
                },
            )
        else:
            await db.execute(
                "UPDATE bills SET status = 'CANCELLED', updated_at = $1 WHERE id = $2 AND tenant_id = $3",
                now_ts,
                bill.id,
                tenant_id,
            )
            await audit_log(
                db=db,
                tenant_id=tenant_id,
                user_id=user_id,
                action="BILL_DELETED",
                entity_type="bill",
                entity_id=bill.id,
                description=f"Bill {bill.bill_number} deleted/cancelled and stock restored",
                new_values={
                    "bill_id": str(bill.id),
                    "bill_number": bill.bill_number,
                    "status": "CANCELLED",
                    "cancelled_by": str(user_id),
                },
            )

        return {
            "restored_items": restored_items,
            "kadan_reversal": kadan_reversal_summary,
            "cancelled_payments_count": len(pay_rows),
        }

    async def delete_bill(
        self,
        db: AsyncPGSession,
        tenant_id,
        user_id,
        bill_id,
    ):
        try:
            await db.begin()
            row = await db.fetchrow(
                "SELECT * FROM bills WHERE id = $1 AND tenant_id = $2 LIMIT 1 FOR UPDATE",
                bill_id,
                tenant_id,
            )
            if row is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Bill not found",
                )
            bill = to_row_model(row)
            if bill.status == "CANCELLED":
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Bill {bill.bill_number} is already cancelled or deleted.",
                )
            if bill.status != "COMPLETED":
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Cannot delete bill with status '{bill.status}'.",
                )

            item_rows = await db.fetch(
                "SELECT * FROM bill_items WHERE bill_id = $1 ORDER BY created_at ASC",
                bill.id,
            )
            bill.items = [RowModel(ir) for ir in item_rows]

            res = await self._cancel_locked_bill(
                db=db,
                tenant_id=tenant_id,
                user_id=user_id,
                bill=bill,
                is_number_lookup=False,
            )
            await db.commit()

            bill_date = (
                bill.created_at.strftime("%Y-%m-%d")
                if hasattr(bill.created_at, "strftime")
                else str(bill.created_at)[:10]
            )
            bill_month = (
                bill.created_at.strftime("%Y-%m")
                if hasattr(bill.created_at, "strftime")
                else str(bill.created_at)[:7]
            )
            return {
                "type": "success",
                "message": f"Bill {bill.bill_number} deleted successfully and stock restored",
                "data": {
                    "bill_id": bill.id,
                    "bill_number": bill.bill_number,
                    "status": "CANCELLED",
                    "restored_items": res["restored_items"],
                    "kadan_reversal": res["kadan_reversal"],
                    "cancelled_payments_count": res["cancelled_payments_count"],
                    "customer_id": str(bill.customer_id) if bill.customer_id else None,
                    "bill_date": bill_date,
                    "bill_month": bill_month,
                },
            }
        except HTTPException:
            await db.rollback()
            raise
        except Exception as exc:
            await db.rollback()
            logger.exception("Failed to delete bill %s: %s", bill_id, exc)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to delete bill and restore stock.",
            )

    async def cancel_bill_by_number(
        self,
        db: AsyncPGSession,
        tenant_id,
        user_id,
        bill_number: str,
    ):
        try:
            await db.begin()
            row = await db.fetchrow(
                "SELECT * FROM bills WHERE bill_number = $1 AND tenant_id = $2 LIMIT 1 FOR UPDATE",
                bill_number,
                tenant_id,
            )
            if row is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Bill '{bill_number}' not found in this shop.",
                )
            bill = to_row_model(row)
            if bill.status == "CANCELLED":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Bill {bill.bill_number} is already cancelled.",
                )
            if bill.status != "COMPLETED":
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Cannot cancel bill with status '{bill.status}'.",
                )

            item_rows = await db.fetch(
                "SELECT * FROM bill_items WHERE bill_id = $1 ORDER BY created_at ASC",
                bill.id,
            )
            bill.items = [RowModel(ir) for ir in item_rows]

            await self._cancel_locked_bill(
                db=db,
                tenant_id=tenant_id,
                user_id=user_id,
                bill=bill,
                is_number_lookup=True,
            )
            await db.commit()

            bill_date = (
                bill.created_at.strftime("%Y-%m-%d")
                if hasattr(bill.created_at, "strftime")
                else str(bill.created_at)[:10]
            )
            bill_month = (
                bill.created_at.strftime("%Y-%m")
                if hasattr(bill.created_at, "strftime")
                else str(bill.created_at)[:7]
            )
            return {
                "success": True,
                "message": f"Bill {bill.bill_number} cancelled successfully",
                "bill_number": bill.bill_number,
                "status": "cancelled",
                "stock_restored": True,
                "customer_id": str(bill.customer_id) if bill.customer_id else None,
                "bill_date": bill_date,
                "bill_month": bill_month,
            }
        except HTTPException:
            await db.rollback()
            raise
        except Exception as exc:
            await db.rollback()
            logger.exception("Failed to cancel bill by number '%s': %s", bill_number, exc)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to cancel bill. Please try again.",
            ) from exc

    async def cleanup_expired_idempotency_records(
        self,
        db: AsyncPGSession,
        batch_size: int = 100,
    ) -> int:
        """
        Bounded, concurrency-safe cleanup of expired, completed idempotency records.
        """
        try:
            async with db.transaction():
                rows = await db.fetch(
                    """
                    WITH target AS (
                        SELECT id
                        FROM idempotency_records
                        WHERE status = 'COMPLETED' AND expires_at <= NOW()
                        LIMIT $1
                        FOR UPDATE SKIP LOCKED
                    )
                    DELETE FROM idempotency_records
                    WHERE id IN (SELECT id FROM target)
                    RETURNING id
                    """,
                    batch_size,
                )
                deleted_count = len(rows)
            if deleted_count > 0:
                logger.info(f"Cleaned up {deleted_count} expired idempotency records")
            return deleted_count
        except Exception as exc:
            logger.warning(f"Error during expired idempotency cleanup (non-fatal): {exc}")
            return 0


# ============================================================
# SERVICE INSTANCE
# ============================================================

billing_service = BillingService()
