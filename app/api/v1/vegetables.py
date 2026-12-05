from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import re
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, status

from app.core.database import AsyncPGSession, RowModel, get_db, to_row_model
from app.core.dependencies import get_current_user, require_roles
from app.repositories.bill_repository import bill_repository
from app.schemas.vegetable import (
    VegetableBillCreate,
    VegetableCreate,
    VegetableEdit,
    VegetableQuickUpdate,
    VegetableResponse,
    VegetableUpdate,
)
from app.services.sku_service import sku_service

router = APIRouter(prefix="/vegetables", tags=["Vegetables"])

CENT = Decimal("0.01")
ZERO = Decimal("0.00")
KG_QUANT = Decimal("0.001")


def money(value):
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


def effective_price(row):
    return Decimal(str(
        row.offer_price_per_kg
        if row.offer_price_per_kg is not None
        else row.price_per_kg
    ))


def _format_vegetable_response(row, product_name: str | None) -> dict:
    return {
        "id": row.id,
        "product_id": row.product_id,
        "name": product_name or "Unknown product",
        "sku": row.sku,
        "unit": row.unit,
        "price_per_kg": row.price_per_kg,
        "offer_price_per_kg": row.offer_price_per_kg,
        "effective_price_per_kg": effective_price(row),
        "tax_rate": row.tax_rate,
        "stock_kg": row.stock_kg,
        "low_stock_threshold_kg": row.low_stock_threshold_kg,
        "is_low_stock": (
            Decimal(str(row.stock_kg)) <= Decimal(str(row.low_stock_threshold_kg))
        ),
        "status": row.status,
        "created_at": row.created_at,
    }


async def vegetable_response(db: AsyncPGSession, row) -> dict:
    product_name = getattr(row, "product_name", None)
    if product_name is None:
        product_name = await db.fetchval(
            "SELECT name FROM products WHERE id = $1 LIMIT 1",
            row.product_id,
        )
    return _format_vegetable_response(row, product_name)


# ---------------------------------------------------------
# CREATE VEGETABLE
# ---------------------------------------------------------

@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=VegetableResponse,
)
async def create_vegetable(
    data: VegetableCreate,
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(require_roles(["OWNER", "MANAGER", "EMPLOYEE"])),
):
    tenant_id = current_user["tenant_id"]
    name = data.name.strip()
    now = datetime.now(timezone.utc)

    async with db.transaction():
        sku = await sku_service.allocate_next_sku(db=db, tenant_id=tenant_id)

        product_row = await db.fetchrow(
            """
            SELECT * FROM products
            WHERE tenant_id = $1 AND LOWER(name) = LOWER($2) AND status = 'ACTIVE'
            LIMIT 1
            """,
            tenant_id,
            name,
        )

        if product_row is not None:
            product_id = product_row["id"]
            product_name = product_row["name"]
            variant_count = await db.fetchval(
                "SELECT COUNT(id) FROM product_variants WHERE tenant_id = $1 AND product_id = $2",
                tenant_id,
                product_id,
            )
            if (variant_count or 0) > 0:
                raise HTTPException(
                    409,
                    "This product already has variants. Use a different vegetable name.",
                )

            existing_veg = await db.fetchval(
                "SELECT 1 FROM vegetable_items WHERE tenant_id = $1 AND product_id = $2 LIMIT 1",
                tenant_id,
                product_id,
            )
            if existing_veg:
                raise HTTPException(409, "This vegetable already exists.")
        else:
            product_id = uuid4()
            product_row = await db.fetchrow(
                """
                INSERT INTO products (id, tenant_id, name, status, created_at, updated_at)
                VALUES ($1, $2, $3, 'ACTIVE', $4, $4)
                RETURNING *
                """,
                product_id,
                tenant_id,
                name,
                now,
            )
            product_name = product_row["name"]

        veg_row = await db.fetchrow(
            """
            INSERT INTO vegetable_items (
                id, tenant_id, product_id, sku, unit, price_per_kg,
                offer_price_per_kg, tax_rate, stock_kg, low_stock_threshold_kg,
                status, created_at, updated_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, 'ACTIVE', $11, $11)
            RETURNING *
            """,
            uuid4(),
            tenant_id,
            product_id,
            sku,
            data.unit,
            data.price_per_kg,
            data.offer_price_per_kg,
            data.tax_rate,
            data.stock_kg,
            data.low_stock_threshold_kg,
            now,
        )

    return _format_vegetable_response(to_row_model(veg_row), product_name)


# ---------------------------------------------------------
# LIST VEGETABLES
# ---------------------------------------------------------

@router.get("", response_model=list[VegetableResponse])
async def list_vegetables(
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    rows = await db.fetch(
        """
        SELECT v.*, p.name AS product_name
        FROM vegetable_items v
        LEFT JOIN products p ON p.id = v.product_id
        WHERE v.tenant_id = $1
        ORDER BY v.created_at DESC
        """,
        current_user["tenant_id"],
    )
    return [_format_vegetable_response(to_row_model(r), r["product_name"]) for r in rows]


# ---------------------------------------------------------
# LOW STOCK
# ---------------------------------------------------------

@router.get(
    "/low-stock",
    response_model=list[VegetableResponse],
)
async def get_low_stock_vegetables(
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    rows = await db.fetch(
        """
        SELECT v.*, p.name AS product_name
        FROM vegetable_items v
        LEFT JOIN products p ON p.id = v.product_id
        WHERE v.tenant_id = $1
          AND v.status = 'ACTIVE'
          AND v.stock_kg <= v.low_stock_threshold_kg
        ORDER BY v.stock_kg ASC
        """,
        current_user["tenant_id"],
    )
    return [_format_vegetable_response(to_row_model(r), r["product_name"]) for r in rows]


# ---------------------------------------------------------
# QUICK UPDATE
# ---------------------------------------------------------

@router.patch(
    "/{vegetable_id}/quick-update",
    response_model=VegetableResponse,
)
async def quick_update_vegetable(
    vegetable_id: UUID,
    data: VegetableQuickUpdate,
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(require_roles(["OWNER", "MANAGER", "EMPLOYEE"])),
):
    tenant_id = current_user["tenant_id"]
    values = data.model_dump(exclude_unset=True)
    allowed_cols = {"price_per_kg", "offer_price_per_kg", "stock_kg", "low_stock_threshold_kg", "status"}

    async with db.transaction():
        row = await db.fetchrow(
            """
            SELECT * FROM vegetable_items
            WHERE id = $1 AND tenant_id = $2
            FOR UPDATE
            """,
            vegetable_id,
            tenant_id,
        )
        if row is None:
            raise HTTPException(404, "Vegetable not found.")

        regular = Decimal(str(values.get("price_per_kg", row["price_per_kg"])))
        offer = values.get("offer_price_per_kg", row["offer_price_per_kg"])
        if offer is not None and Decimal(str(offer)) > regular:
            raise HTTPException(400, "Offer price cannot exceed regular price.")

        set_clauses = []
        args = []
        for key, value in values.items():
            if key in allowed_cols:
                args.append(value)
                set_clauses.append(f"{key} = ${len(args)}")

        if set_clauses:
            args.append(datetime.now(timezone.utc))
            set_clauses.append(f"updated_at = ${len(args)}")
            args.append(vegetable_id)
            vid_idx = len(args)
            args.append(tenant_id)
            tid_idx = len(args)
            row = await db.fetchrow(
                f"UPDATE vegetable_items SET {', '.join(set_clauses)} WHERE id = ${vid_idx} AND tenant_id = ${tid_idx} RETURNING *",
                *args,
            )

    return await vegetable_response(db, to_row_model(row))


# ---------------------------------------------------------
# FULL DETAIL UPDATE
# ---------------------------------------------------------

@router.patch(
    "/{vegetable_id}",
    response_model=VegetableResponse,
)
async def update_vegetable(
    vegetable_id: UUID,
    data: VegetableUpdate,
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(require_roles(["OWNER", "MANAGER", "EMPLOYEE"])),
):
    tenant_id = current_user["tenant_id"]
    values = data.model_dump(exclude_unset=True)
    allowed_cols = {"sku", "unit", "price_per_kg", "offer_price_per_kg", "tax_rate", "stock_kg", "low_stock_threshold_kg", "status"}

    async with db.transaction():
        row = await db.fetchrow(
            """
            SELECT * FROM vegetable_items
            WHERE id = $1 AND tenant_id = $2
            FOR UPDATE
            """,
            vegetable_id,
            tenant_id,
        )
        if row is None:
            raise HTTPException(404, "Vegetable not found.")

        regular = Decimal(str(values.get("price_per_kg", row["price_per_kg"])))
        offer = values.get("offer_price_per_kg", row["offer_price_per_kg"])
        if offer is not None and Decimal(str(offer)) > regular:
            raise HTTPException(400, "Offer price cannot exceed regular price.")

        product_row = await db.fetchrow(
            "SELECT * FROM products WHERE id = $1 AND tenant_id = $2 LIMIT 1",
            row["product_id"],
            tenant_id,
        )
        if product_row is None:
            raise HTTPException(404, "Vegetable product not found.")

        now = datetime.now(timezone.utc)
        name = values.pop("name", None)
        if name is not None:
            await db.execute(
                "UPDATE products SET name = $1, updated_at = $2 WHERE id = $3 AND tenant_id = $4",
                name.strip(),
                now,
                product_row["id"],
                tenant_id,
            )

        if "sku" in values and values["sku"] is not None:
            sku = values["sku"].strip() if values["sku"].strip() else None
            values["sku"] = sku
            if sku:
                exists, entity_type = await sku_service.check_sku_exists(
                    db=db,
                    tenant_id=tenant_id,
                    sku=sku,
                    exclude_vegetable_id=vegetable_id,
                )
                if exists:
                    entity_label = "product variant" if entity_type == "product_variant" else "loose product"
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"A {entity_label} with SKU '{sku}' already exists in this shop.",
                    )

        set_clauses = []
        args = []
        for key, value in values.items():
            if key in allowed_cols and value is not None:
                args.append(value)
                set_clauses.append(f"{key} = ${len(args)}")

        if set_clauses:
            args.append(now)
            set_clauses.append(f"updated_at = ${len(args)}")
            args.append(vegetable_id)
            vid_idx = len(args)
            args.append(tenant_id)
            tid_idx = len(args)
            row = await db.fetchrow(
                f"UPDATE vegetable_items SET {', '.join(set_clauses)} WHERE id = ${vid_idx} AND tenant_id = ${tid_idx} RETURNING *",
                *args,
            )

    return await vegetable_response(db, to_row_model(row))


# ---------------------------------------------------------
# EDIT ALL LOOSE PRODUCT DETAILS (PUT)
# ---------------------------------------------------------

@router.put(
    "/{vegetable_id}",
    response_model=VegetableResponse,
)
async def edit_vegetable(
    vegetable_id: UUID,
    data: VegetableEdit,
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(require_roles(["OWNER", "MANAGER"])),
):
    tenant_id = current_user["tenant_id"]

    async with db.transaction():
        row = await db.fetchrow(
            """
            SELECT * FROM vegetable_items
            WHERE id = $1 AND tenant_id = $2
            FOR UPDATE
            """,
            vegetable_id,
            tenant_id,
        )
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vegetable not found.")

        product_row = await db.fetchrow(
            "SELECT * FROM products WHERE id = $1 AND tenant_id = $2 LIMIT 1",
            row["product_id"],
            tenant_id,
        )
        if product_row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vegetable product not found.")

        sku = data.sku.strip() if data.sku and data.sku.strip() else None
        if sku:
            exists, entity_type = await sku_service.check_sku_exists(
                db=db,
                tenant_id=tenant_id,
                sku=sku,
                exclude_vegetable_id=vegetable_id,
            )
            if exists:
                entity_label = "product variant" if entity_type == "product_variant" else "loose product"
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"A {entity_label} with SKU '{sku}' already exists in this shop.",
                )

        new_name = data.name.strip()
        if product_row["name"].lower() != new_name.lower():
            conflict = await db.fetchval(
                """
                SELECT 1 FROM products
                WHERE tenant_id = $1 AND LOWER(name) = LOWER($2) AND id != $3 AND status = 'ACTIVE'
                LIMIT 1
                """,
                tenant_id,
                new_name,
                product_row["id"],
            )
            if conflict:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Another active product named '{new_name}' already exists in this shop.",
                )

        now = datetime.now(timezone.utc)
        await db.execute(
            "UPDATE products SET name = $1, updated_at = $2 WHERE id = $3 AND tenant_id = $4",
            new_name,
            now,
            product_row["id"],
            tenant_id,
        )
        updated_row = await db.fetchrow(
            """
            UPDATE vegetable_items
            SET sku = $1,
                price_per_kg = $2,
                offer_price_per_kg = $3,
                tax_rate = $4,
                stock_kg = $5,
                low_stock_threshold_kg = $6,
                unit = $7,
                status = $8,
                updated_at = $9
            WHERE id = $10 AND tenant_id = $11
            RETURNING *
            """,
            sku,
            data.price_per_kg,
            data.offer_price_per_kg,
            data.tax_rate,
            data.stock_kg,
            data.low_stock_threshold_kg,
            data.unit,
            data.status,
            now,
            vegetable_id,
            tenant_id,
        )

    return _format_vegetable_response(to_row_model(updated_row), new_name)


# ---------------------------------------------------------
# CREATE WEIGHT-BASED VEGETABLE BILL
# ---------------------------------------------------------

@router.post(
    "/bills",
    status_code=status.HTTP_201_CREATED,
)
async def create_vegetable_bill(
    data: VegetableBillCreate,
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    tenant_id = current_user["tenant_id"]
    user_id = current_user["user_id"]

    method = data.payment_method.strip().upper()
    paid = money(data.paid_amount)
    discount = money(data.discount_amount)

    customer_name = (data.customer_name or "").strip() or None
    phone = (
        (data.customer_phone or "")
        .strip()
        .replace(" ", "")
        .replace("-", "")
        or None
    )
    if phone and phone.startswith("+91"):
        phone = phone[3:]

    if bool(customer_name) != bool(phone):
        raise HTTPException(400, "Customer name and phone must be provided together.")
    if phone and not re.fullmatch(r"[6-9][0-9]{9}", phone):
        raise HTTPException(400, "A valid 10-digit Indian phone number is required.")

    registered_lines = [line for line in data.items if line.vegetable_id is not None]
    custom_lines = [line for line in data.items if line.vegetable_id is None]
    ids = [line.vegetable_id for line in registered_lines]

    if len(ids) != len(set(ids)):
        raise HTTPException(400, "Duplicate vegetable lines are not allowed; combine their weight.")

    async with db.transaction():
        by_id: dict[UUID, tuple[RowModel, RowModel]] = {}
        if ids:
            records = await db.fetch(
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
                ids,
                tenant_id,
            )
            if len(records) != len(ids):
                raise HTTPException(400, "One or more vegetables were not found or are inactive.")

            for r in records:
                veg = to_row_model(r)
                prod = RowModel({"id": r["p_id"], "name": r["p_name"], "tenant_id": r["p_tenant_id"], "status": r["p_status"]})
                by_id[veg.id] = (veg, prod)

        subtotal = ZERO
        tax_total = ZERO
        prepared = []

        for line in registered_lines:
            vegetable, product = by_id[line.vegetable_id]
            weight = Decimal(str(line.weight_kg)).quantize(KG_QUANT, rounding=ROUND_HALF_UP)
            if weight <= 0:
                raise HTTPException(400, "Vegetable weight must be greater than zero.")

            stock = Decimal(str(vegetable.stock_kg))
            if stock < weight:
                raise HTTPException(
                    400,
                    f"Insufficient stock for {product.name}. Available: {stock} kg.",
                )

            original_price = effective_price(vegetable)
            if line.custom_unit_price is not None:
                custom_price = money(line.custom_unit_price)
                if custom_price <= ZERO:
                    raise HTTPException(400, "Custom unit price must be greater than zero.")
                price = custom_price
                gross = money(custom_price * weight)
                rate = ZERO
                tax = ZERO
                line_total = gross
                is_custom = True
            else:
                price = original_price
                gross = money(price * weight)
                rate = Decimal(str(vegetable.tax_rate or 0))
                tax = money(gross * rate / Decimal("100"))
                line_total = money(gross + tax)
                is_custom = False

            subtotal += gross
            tax_total += tax
            prepared.append((
                "registered",
                vegetable, product, weight, price,
                rate, tax, line_total, is_custom,
                original_price,
            ))

        for line in custom_lines:
            custom_name = (line.custom_product_name or "").strip()
            if not custom_name:
                raise HTTPException(400, "custom_product_name is required for custom vegetable lines.")
            custom_mrp = money(line.custom_mrp)
            if custom_mrp <= ZERO:
                raise HTTPException(400, "custom_mrp must be greater than zero.")
            weight = Decimal(str(line.weight_kg)).quantize(KG_QUANT, rounding=ROUND_HALF_UP)
            if weight <= ZERO:
                raise HTTPException(400, "Vegetable weight must be greater than zero.")

            gross = money(custom_mrp * weight)
            line_total = gross
            subtotal += gross
            prepared.append((
                "custom",
                None, None, weight, custom_mrp,
                ZERO, ZERO, line_total, False,
                custom_mrp,
                custom_name,
            ))

        subtotal = money(subtotal)
        tax_total = money(tax_total)

        if discount > subtotal:
            raise HTTPException(400, "Discount cannot exceed vegetable subtotal.")

        total = money(subtotal + tax_total - discount)
        if paid > total:
            raise HTTPException(400, "Paid amount cannot exceed final bill total.")
        if method == "KADAN" and paid != ZERO:
            raise HTTPException(400, "KADAN payment requires paid_amount to be 0.")
        if method in {"CASH", "UPI"} and total > ZERO and paid <= ZERO:
            raise HTTPException(400, f"{method} payment requires a positive paid amount.")

        outstanding = money(max(total - paid, ZERO))
        if outstanding > ZERO and (not customer_name or not phone):
            raise HTTPException(400, "Customer name and phone are required for an unpaid balance.")

        customer = None
        if phone:
            customer = await bill_repository.get_or_create_customer(
                db, tenant_id, customer_name or "Walk-in Customer", phone
            )

        bill_number = await bill_repository.generate_next_bill_number(db, tenant_id)
        bill = await bill_repository.create_bill(
            db,
            {
                "tenant_id": tenant_id,
                "customer_id": customer.id if customer else None,
                "bill_number": bill_number,
                "subtotal": subtotal,
                "discount_amount": discount,
                "tax_amount": tax_total,
                "total_amount": total,
                "status": "COMPLETED",
                "created_by": user_id,
            },
        )

        now = datetime.now(timezone.utc)
        response_items = []
        bill_item_rows = []
        stock_updates = []

        for entry in prepared:
            if entry[0] == "registered":
                (
                    _kind, vegetable, product, weight, price,
                    rate, tax, line_total, is_custom, original_price,
                ) = entry

                bill_item_rows.append((
                    uuid4(), bill.id, product.id, None, product.name,
                    weight, price,
                    vegetable.offer_price_per_kg if not is_custom else None,
                    ZERO, rate, tax, line_total,
                    is_custom, False, True, now, now,
                ))
                new_stock = Decimal(str(vegetable.stock_kg)) - weight
                stock_updates.append((new_stock, now, vegetable.id, tenant_id))

                response_items.append({
                    "vegetable_id": str(vegetable.id),
                    "product_id": str(product.id),
                    "name": product.name,
                    "is_custom_vegetable": False,
                    "weight_kg": str(weight),
                    "price_per_kg": str(vegetable.price_per_kg),
                    "offer_price_per_kg": (
                        str(vegetable.offer_price_per_kg)
                        if vegetable.offer_price_per_kg is not None
                        else None
                    ),
                    "effective_price_per_kg": str(price),
                    "original_unit_price": str(original_price),
                    "unit_price": str(price),
                    "is_custom_price": is_custom,
                    "tax_rate": str(rate),
                    "tax_amount": str(tax),
                    "line_total": str(line_total),
                    "total_amount": str(line_total),
                })
            else:
                (
                    _kind, _veg, _prod, weight, price,
                    rate, tax, line_total, is_custom, original_price, custom_name,
                ) = entry

                bill_item_rows.append((
                    uuid4(), bill.id, None, None, custom_name,
                    weight, price, None,
                    ZERO, ZERO, ZERO, line_total,
                    False, True, True, now, now,
                ))
                response_items.append({
                    "vegetable_id": None,
                    "product_id": None,
                    "name": custom_name,
                    "is_custom_vegetable": True,
                    "weight_kg": str(weight),
                    "price_per_kg": str(price),
                    "offer_price_per_kg": None,
                    "effective_price_per_kg": str(price),
                    "original_unit_price": str(price),
                    "unit_price": str(price),
                    "is_custom_price": False,
                    "tax_rate": str(ZERO),
                    "tax_amount": str(ZERO),
                    "line_total": str(line_total),
                    "total_amount": str(line_total),
                })

        if bill_item_rows:
            await db.executemany(
                """
                INSERT INTO bill_items (
                    id, bill_id, product_id, product_variant_id, item_name,
                    quantity, unit_price, offer_price, discount_amount,
                    tax_rate, tax_amount, line_total,
                    is_custom_price, is_custom_product, is_vegetable,
                    created_at, updated_at
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17)
                """,
                bill_item_rows,
            )

        if stock_updates:
            await db.executemany(
                "UPDATE vegetable_items SET stock_kg = $1, updated_at = $2 WHERE id = $3 AND tenant_id = $4",
                stock_updates,
            )

        if paid > ZERO:
            await bill_repository.create_payment(
                db,
                {
                    "tenant_id": tenant_id,
                    "bill_id": bill.id,
                    "amount": paid,
                    "payment_method": method,
                    "status": "COMPLETED",
                    "created_by": user_id,
                },
            )

        kadan_summary = None
        if outstanding > ZERO:
            account = await bill_repository.get_kadan_account(
                db, tenant_id, customer.id, for_update=True
            )
            if account is None:
                acc_row = await db.fetchrow(
                    """
                    INSERT INTO kadan_accounts (id, tenant_id, customer_id, outstanding_amount, status, created_at, updated_at)
                    VALUES ($1, $2, $3, $4, 'ACTIVE', $5, $5)
                    RETURNING *
                    """,
                    uuid4(),
                    tenant_id,
                    customer.id,
                    ZERO,
                    now,
                )
                account = to_row_model(acc_row)

            new_balance = money(Decimal(str(account.outstanding_amount or ZERO)) + outstanding)
            await db.execute(
                "UPDATE kadan_accounts SET outstanding_amount = $1, status = 'ACTIVE', updated_at = $2 WHERE id = $3",
                new_balance,
                now,
                account.id,
            )
            await db.execute(
                """
                INSERT INTO kadan_transactions (
                    id, tenant_id, kadan_account_id, bill_id,
                    transaction_type, amount, balance_after, created_by, created_at
                )
                VALUES ($1, $2, $3, $4, 'CREDIT', $5, $6, $7, $8)
                """,
                uuid4(),
                tenant_id,
                account.id,
                bill.id,
                outstanding,
                new_balance,
                user_id,
                now,
            )
            kadan_summary = {
                "kadan_amount": str(outstanding),
                "outstanding_amount": str(new_balance),
            }

    return {
        "type": "success",
        "message": "Vegetable bill created successfully",
        "data": {
            "bill_id": str(bill.id),
            "bill_number": bill.bill_number,
            "subtotal": str(subtotal),
            "tax_amount": str(tax_total),
            "discount_amount": str(discount),
            "total_amount": str(total),
            "paid_amount": str(paid),
            "kadan_amount": str(outstanding),
            "payment_method": method,
            "kadan": kadan_summary,
            "items": response_items,
        },
    }


# ---------------------------------------------------------
# VEGETABLE BILL HISTORY + SUMMARY
# ---------------------------------------------------------

@router.get("/bills/history")
async def vegetable_bill_history(
    start_date: date | None = None,
    end_date: date | None = None,
    page: int = 1,
    page_size: int = 20,
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Return vegetable bills, sales, payments and credit summary."""
    tenant_id = current_user["tenant_id"]

    if page < 1:
        raise HTTPException(400, "page must be at least 1.")
    if page_size < 1 or page_size > 100:
        raise HTTPException(400, "page_size must be between 1 and 100.")
    if start_date and end_date and start_date > end_date:
        raise HTTPException(400, "start_date cannot be after end_date.")

    args: list = [tenant_id]
    date_clauses = []
    if start_date:
        args.append(datetime.combine(start_date, time.min))
        date_clauses.append(f"b.created_at >= ${len(args)}")
    if end_date:
        args.append(datetime.combine(end_date + timedelta(days=1), time.min))
        date_clauses.append(f"b.created_at < ${len(args)}")

    date_sql = (" AND " + " AND ".join(date_clauses)) if date_clauses else ""

    veg_cte = """
        WITH veg_products AS (
            SELECT product_id FROM vegetable_items WHERE tenant_id = $1
        ),
        veg_bills AS (
            SELECT DISTINCT bi.bill_id
            FROM bill_items bi
            WHERE bi.product_id IN (SELECT product_id FROM veg_products)
               OR (bi.is_vegetable = TRUE AND bi.is_custom_product = TRUE)
        ),
        payment_totals AS (
            SELECT bill_id, COALESCE(SUM(amount), 0) AS paid_amount
            FROM payments
            WHERE tenant_id = $1 AND status = 'COMPLETED'
            GROUP BY bill_id
        ),
        credit_totals AS (
            SELECT bill_id, COALESCE(SUM(amount), 0) AS credit_amount
            FROM kadan_transactions
            WHERE tenant_id = $1 AND transaction_type = 'CREDIT' AND bill_id IS NOT NULL
            GROUP BY bill_id
        )
    """

    summary = await db.fetchrow(
        veg_cte + f"""
        SELECT
            COUNT(b.id) AS bill_count,
            COALESCE(SUM(b.total_amount), 0) AS total_sales,
            COALESCE(SUM(pt.paid_amount), 0) AS total_paid,
            COALESCE(SUM(ct.credit_amount), 0) AS total_credit
        FROM bills b
        LEFT JOIN payment_totals pt ON pt.bill_id = b.id
        LEFT JOIN credit_totals ct ON ct.bill_id = b.id
        WHERE b.tenant_id = $1
          AND b.id IN (SELECT bill_id FROM veg_bills)
          AND b.status != 'CANCELLED'
          {date_sql}
        """,
        *args,
    )

    today = date.today()
    today_summary = await db.fetchrow(
        veg_cte + """
        SELECT
            COALESCE(SUM(b.total_amount), 0) AS today_sales,
            COALESCE(SUM(ct.credit_amount), 0) AS today_credit
        FROM bills b
        LEFT JOIN credit_totals ct ON ct.bill_id = b.id
        WHERE b.tenant_id = $1
          AND b.id IN (SELECT bill_id FROM veg_bills)
          AND b.status != 'CANCELLED'
          AND b.created_at::date = $2
        """,
        tenant_id,
        today,
    )

    total_bills = await db.fetchval(
        veg_cte + f"""
        SELECT COUNT(b.id)
        FROM bills b
        WHERE b.tenant_id = $1
          AND b.id IN (SELECT bill_id FROM veg_bills)
          {date_sql}
        """,
        *args,
    )

    page_args = list(args)
    page_args.append(page_size)
    limit_idx = len(page_args)
    page_args.append((page - 1) * page_size)
    offset_idx = len(page_args)

    rows = await db.fetch(
        veg_cte + f"""
        SELECT
            b.*,
            c.name AS customer_name,
            c.phone AS customer_phone,
            COALESCE(pt.paid_amount, 0) AS paid_amount,
            COALESCE(ct.credit_amount, 0) AS credit_amount
        FROM bills b
        LEFT JOIN customers c ON c.id = b.customer_id
        LEFT JOIN payment_totals pt ON pt.bill_id = b.id
        LEFT JOIN credit_totals ct ON ct.bill_id = b.id
        WHERE b.tenant_id = $1
          AND b.id IN (SELECT bill_id FROM veg_bills)
          {date_sql}
        ORDER BY b.created_at DESC
        LIMIT ${limit_idx} OFFSET ${offset_idx}
        """,
        *page_args,
    )

    bill_ids = [r["id"] for r in rows]
    items_by_bill: dict[UUID, list[RowModel]] = defaultdict(list)
    if bill_ids:
        item_rows = await db.fetch(
            """
            SELECT bi.*
            FROM bill_items bi
            WHERE bi.bill_id = ANY($1::uuid[])
              AND (
                  bi.product_id IN (SELECT product_id FROM vegetable_items WHERE tenant_id = $2)
                  OR (bi.is_vegetable = TRUE AND bi.is_custom_product = TRUE)
              )
            ORDER BY bi.created_at ASC
            """,
            bill_ids,
            tenant_id,
        )
        for ir in item_rows:
            items_by_bill[ir["bill_id"]].append(to_row_model(ir))

    bills = []
    for row in rows:
        paid_amount = money(row["paid_amount"] or 0)
        credit_amount = money(row["credit_amount"] or 0)
        if credit_amount > ZERO:
            payment_status = "CREDIT" if paid_amount <= ZERO else "PARTIAL"
        else:
            payment_status = "PAID" if paid_amount >= money(row["total_amount"]) else "UNPAID"

        items = items_by_bill.get(row["id"], [])
        bills.append({
            "bill_id": str(row["id"]),
            "bill_number": row["bill_number"],
            "created_at": row["created_at"].isoformat() if row["created_at"] else None,
            "status": row["status"],
            "customer": (
                {"name": row["customer_name"], "phone": row["customer_phone"]}
                if row["customer_name"]
                else None
            ),
            "subtotal": str(money(row["subtotal"])),
            "discount_amount": str(money(row["discount_amount"])),
            "tax_amount": str(money(row["tax_amount"])),
            "total_amount": str(money(row["total_amount"])),
            "paid_amount": str(paid_amount),
            "credit_amount": str(credit_amount),
            "payment_status": payment_status,
            "items": [
                {
                    "product_id": str(item.product_id) if item.product_id else None,
                    "name": item.item_name,
                    "is_custom_vegetable": bool(item.is_custom_product),
                    "weight_kg": str(item.quantity),
                    "price_per_kg": str(item.unit_price),
                    "offer_price_per_kg": (
                        str(item.offer_price) if item.offer_price is not None else None
                    ),
                    "discount_amount": str(item.discount_amount),
                    "tax_rate": str(item.tax_rate),
                    "tax_amount": str(item.tax_amount),
                    "line_total": str(item.line_total),
                    "is_custom_price": (
                        item.is_custom_price if item.is_custom_price is not None else False
                    ),
                }
                for item in items
            ],
        })

    total_bills_int = int(total_bills or 0)
    return {
        "type": "success",
        "data": {
            "summary": {
                "bill_count": int(summary["bill_count"] or 0),
                "total_sales": str(money(summary["total_sales"] or 0)),
                "total_paid": str(money(summary["total_paid"] or 0)),
                "total_credit": str(money(summary["total_credit"] or 0)),
                "today_sales": str(money(today_summary["today_sales"] or 0)),
                "today_credit": str(money(today_summary["today_credit"] or 0)),
                "currency": "INR",
            },
            "filters": {
                "start_date": start_date.isoformat() if start_date else None,
                "end_date": end_date.isoformat() if end_date else None,
            },
            "pagination": {
                "page": page,
                "page_size": page_size,
                "total_bills": total_bills_int,
                "total_pages": (total_bills_int + page_size - 1) // page_size,
                "returned": len(bills),
            },
            "bills": bills,
        },
    }


# ---------------------------------------------------------
# GET VEGETABLE BY UUID
# ---------------------------------------------------------

@router.get(
    "/{vegetable_id}",
    response_model=VegetableResponse,
)
async def get_vegetable(
    vegetable_id: UUID,
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    row = await db.fetchrow(
        """
        SELECT v.*, p.name AS product_name
        FROM vegetable_items v
        LEFT JOIN products p ON p.id = v.product_id
        WHERE v.id = $1 AND v.tenant_id = $2
        LIMIT 1
        """,
        vegetable_id,
        current_user["tenant_id"],
    )
    if row is None:
        raise HTTPException(404, "Vegetable not found.")
    return _format_vegetable_response(to_row_model(row), row["product_name"])
