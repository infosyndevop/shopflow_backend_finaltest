from datetime import datetime, timezone
from uuid import UUID

from fastapi import HTTPException, status

from app.core.database import AsyncPGSession, to_row_model
from app.repositories.product_repository import ProductRepository
from app.schemas.product import (
    ProductVariantCreate,
    ProductVariantInventoryUpdate,
    ProductVariantUpdate,
    ProductWithVariantsCreate,
)
from app.services.sku_service import sku_service


class ProductService:

    def __init__(self):
        self.repository = ProductRepository()

    # =====================================================
    # CREATE PRODUCT
    # =====================================================

    async def create_product(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        user_id: UUID,
        data: ProductWithVariantsCreate,
    ):
        product_name = data.product.name.strip()
        if not product_name:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Product name cannot be empty",
            )

        description = (
            data.product.description.strip()
            if data.product.description
            else None
        )

        category = await db.fetchrow(
            """
            SELECT id FROM categories
            WHERE id = $1 AND tenant_id = $2 AND status = 'ACTIVE'
            LIMIT 1
            """,
            data.product.category_id,
            tenant_id,
        )
        if category is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid category",
            )

        if not data.variants:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="At least one product variant is required",
            )

        barcodes: set[str] = set()
        for variant_data in data.variants:
            if variant_data.barcode:
                barcode = variant_data.barcode.strip()
                if barcode:
                    if barcode in barcodes:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail=f"Duplicate barcode in request: {barcode}",
                        )
                    barcodes.add(barcode)
                    existing_variant = await self.repository.get_variant_by_barcode(
                        db=db,
                        tenant_id=tenant_id,
                        barcode=barcode,
                    )
                    if existing_variant:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail=f"Barcode already exists: {barcode}",
                        )

        for variant_data in data.variants:
            if (
                variant_data.offer_price is not None
                and variant_data.offer_price > variant_data.selling_price
            ):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Offer price cannot be greater than selling price",
                )

        async with db.transaction():
            product = await self.repository.create_product(
                db=db,
                product={
                    "tenant_id": tenant_id,
                    "category_id": data.product.category_id,
                    "name": product_name,
                    "description": description,
                    "status": "ACTIVE",
                },
            )

            skus = await sku_service.allocate_skus(
                db=db,
                tenant_id=tenant_id,
                count=len(data.variants),
            )

            variants = []
            for idx, variant_data in enumerate(data.variants):
                barcode = (
                    variant_data.barcode.strip()
                    if variant_data.barcode
                    else None
                )
                variant = await self.repository.create_variant(
                    db=db,
                    variant={
                        "tenant_id": tenant_id,
                        "product_id": product.id,
                        "package_quantity": variant_data.package_quantity,
                        "unit": variant_data.unit.strip(),
                        "barcode": barcode,
                        "sku": skus[idx],
                        "selling_price": variant_data.selling_price,
                        "offer_price": variant_data.offer_price,
                        "tax_rate": variant_data.tax_rate,
                        "stock_quantity": variant_data.stock_quantity,
                        "low_stock_threshold": variant_data.low_stock_threshold,
                        "status": "ACTIVE",
                    },
                )
                variants.append(variant)

            from app.services.audit_service import log as audit_log
            await audit_log(
                db=db,
                tenant_id=tenant_id,
                user_id=user_id,
                action="PRODUCT_CREATED",
                entity_type="product",
                entity_id=product.id,
                description=f"Product '{product.name}' created",
                new_values={"name": product.name, "category_id": str(product.category_id)},
            )

        product.variants = variants
        return product

    # =====================================================
    # ADD VARIANT TO AN EXISTING PRODUCT
    # =====================================================

    async def add_variant(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        user_id: UUID,
        product_id: UUID,
        data: ProductVariantCreate,
    ):
        product = await self.repository.get_product_by_id(
            db=db,
            tenant_id=tenant_id,
            product_id=product_id,
        )
        if product is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Product not found",
            )

        if (
            data.offer_price is not None
            and data.offer_price > data.selling_price
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Offer price cannot be greater than selling price",
            )

        unit = data.unit.strip()
        if not unit:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Unit cannot be empty",
            )

        barcode = data.barcode.strip() if data.barcode else None
        if barcode:
            existing_variant = await self.repository.get_variant_by_barcode(
                db=db,
                tenant_id=tenant_id,
                barcode=barcode,
            )
            if existing_variant:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Barcode already exists: {barcode}",
                )

        async with db.transaction():
            sku = await sku_service.allocate_next_sku(
                db=db,
                tenant_id=tenant_id,
            )

            variant = await self.repository.create_variant(
                db=db,
                variant={
                    "tenant_id": tenant_id,
                    "product_id": product.id,
                    "package_quantity": data.package_quantity,
                    "unit": unit,
                    "barcode": barcode,
                    "sku": sku,
                    "selling_price": data.selling_price,
                    "offer_price": data.offer_price,
                    "tax_rate": data.tax_rate,
                    "stock_quantity": data.stock_quantity,
                    "low_stock_threshold": data.low_stock_threshold,
                    "status": "ACTIVE",
                },
            )

            from app.services.audit_service import log as audit_log
            await audit_log(
                db=db,
                tenant_id=tenant_id,
                user_id=user_id,
                action="PRODUCT_VARIANT_CREATED",
                entity_type="product_variant",
                entity_id=variant.id,
                description=f"Variant added to product '{product.name}'",
                new_values={
                    "product_id": str(product.id),
                    "package_quantity": str(variant.package_quantity),
                    "unit": variant.unit,
                    "barcode": variant.barcode,
                    "sku": variant.sku,
                    "selling_price": str(variant.selling_price),
                    "offer_price": (
                        str(variant.offer_price)
                        if variant.offer_price is not None
                        else None
                    ),
                    "tax_rate": str(variant.tax_rate),
                    "stock_quantity": str(variant.stock_quantity),
                    "low_stock_threshold": str(variant.low_stock_threshold),
                },
            )

        return variant

    # =====================================================
    # READ OPERATIONS
    # =====================================================

    async def get_product_by_id(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        product_id: UUID,
    ):
        product = await self.repository.get_product_by_id(
            db=db,
            tenant_id=tenant_id,
            product_id=product_id,
        )
        if product is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Product not found",
            )
        return product

    async def get_all_products(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
    ):
        return await self.repository.get_all_products(
            db=db,
            tenant_id=tenant_id,
        )

    async def search_products(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        search_term: str,
    ):
        search_term = search_term.strip()
        if not search_term:
            return await self.repository.get_all_products(
                db=db,
                tenant_id=tenant_id,
            )
        return await self.repository.search_products(
            db=db,
            tenant_id=tenant_id,
            search_term=search_term,
        )

    async def get_product_by_barcode(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        barcode: str,
    ):
        barcode = barcode.strip()
        if not barcode:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Barcode cannot be empty",
            )

        variant = await self.repository.get_variant_by_barcode(
            db=db,
            tenant_id=tenant_id,
            barcode=barcode,
        )
        if variant is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Product not found for this barcode",
            )
        return variant

    async def get_variant_by_id(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        variant_id: UUID,
    ):
        variant = await self.repository.get_variant_by_id(
            db=db,
            tenant_id=tenant_id,
            variant_id=variant_id,
        )
        if variant is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Product variant not found",
            )
        return variant

    async def get_low_stock_alerts(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
    ):
        variants = await self.repository.get_low_stock_variants(
            db=db,
            tenant_id=tenant_id,
        )
        alerts = []
        for variant in variants:
            alert_type = "OUT_OF_STOCK" if variant.stock_quantity <= 0 else "LOW_STOCK"
            alerts.append(
                {
                    "variant_id": variant.id,
                    "product_id": variant.product_id,
                    "product_name": (
                        variant.product.name
                        if variant.product
                        else "Unknown product"
                    ),
                    "package_quantity": variant.package_quantity,
                    "unit": variant.unit,
                    "barcode": variant.barcode,
                    "sku": variant.sku,
                    "stock_quantity": variant.stock_quantity,
                    "low_stock_threshold": variant.low_stock_threshold,
                    "selling_price": variant.selling_price,
                    "offer_price": variant.offer_price,
                    "alert_type": alert_type,
                }
            )
        return alerts

    async def get_stock_overview(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
    ) -> list[dict]:
        variants = await self.repository.get_variants_ordered_by_stock(
            db=db,
            tenant_id=tenant_id,
        )
        return [
            {
                "variant_id": variant.id,
                "product_id": variant.product_id,
                "product_name": (
                    variant.product.name
                    if variant.product
                    else "Unknown product"
                ),
                "package_quantity": variant.package_quantity,
                "unit": variant.unit,
                "barcode": variant.barcode,
                "sku": variant.sku,
                "stock_quantity": variant.stock_quantity,
                "low_stock_threshold": variant.low_stock_threshold,
                "selling_price": variant.selling_price,
                "offer_price": variant.offer_price,
                "status": variant.status,
            }
            for variant in variants
        ]

    # =====================================================
    # UPDATE PRODUCT / VARIANT
    # =====================================================

    async def update_variant(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        user_id: UUID,
        variant_id: UUID,
        data: ProductVariantUpdate,
    ) -> dict:
        variant = await self.repository.get_variant_by_id(
            db=db,
            tenant_id=tenant_id,
            variant_id=variant_id,
        )
        if variant is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Product variant not found",
            )

        product = variant.product
        saved_variant_id = variant.id
        update_data = data.model_dump(exclude_unset=True)
        if not update_data:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No fields provided for update",
            )

        updated_fields: dict[str, str | None] = {}
        product_sets: list[str] = []
        product_args: list = []
        variant_sets: list[str] = []
        variant_args: list = []

        if "product_name" in update_data:
            product_name = update_data["product_name"]
            if product_name is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Product name cannot be null",
                )
            product_name = product_name.strip()
            if not product_name:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Product name cannot be empty",
                )
            product.name = product_name
            updated_fields["product_name"] = product.name
            product_args.append(product.name)
            product_sets.append(f"name = ${len(product_args)}")

        if "description" in update_data:
            description = update_data["description"]
            product.description = description.strip() if description is not None else None
            updated_fields["description"] = product.description
            product_args.append(product.description)
            product_sets.append(f"description = ${len(product_args)}")

        if "category_id" in update_data:
            category_id = update_data["category_id"]
            if category_id is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Category cannot be null",
                )
            cat_row = await db.fetchrow(
                "SELECT id FROM categories WHERE id = $1 AND tenant_id = $2 AND status = 'ACTIVE' LIMIT 1",
                category_id,
                tenant_id,
            )
            if cat_row is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid category",
                )
            product.category_id = category_id
            updated_fields["category_id"] = str(category_id)
            product_args.append(category_id)
            product_sets.append(f"category_id = ${len(product_args)}")

        if "package_quantity" in update_data:
            variant.package_quantity = update_data["package_quantity"]
            updated_fields["package_quantity"] = str(variant.package_quantity)
            variant_args.append(variant.package_quantity)
            variant_sets.append(f"package_quantity = ${len(variant_args)}")

        if "unit" in update_data:
            unit = update_data["unit"]
            if unit is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Unit cannot be null",
                )
            unit = unit.strip()
            if not unit:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Unit cannot be empty",
                )
            variant.unit = unit
            updated_fields["unit"] = variant.unit
            variant_args.append(variant.unit)
            variant_sets.append(f"unit = ${len(variant_args)}")

        if "barcode" in update_data:
            barcode = update_data["barcode"]
            if barcode is not None:
                barcode = barcode.strip()
                if not barcode:
                    barcode = None
            if barcode is not None:
                existing_variant = await self.repository.get_variant_by_barcode(
                    db=db,
                    tenant_id=tenant_id,
                    barcode=barcode,
                )
                if existing_variant is not None and existing_variant.id != variant.id:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"Barcode already exists: {barcode}",
                    )
            variant.barcode = barcode
            updated_fields["barcode"] = variant.barcode
            variant_args.append(variant.barcode)
            variant_sets.append(f"barcode = ${len(variant_args)}")

        if "sku" in update_data:
            sku = update_data["sku"]
            if sku is not None:
                sku = sku.strip()
                if not sku:
                    sku = None
            if sku is not None and sku != variant.sku:
                exists, entity_type = await sku_service.check_sku_exists(
                    db=db,
                    tenant_id=tenant_id,
                    sku=sku,
                    exclude_variant_id=variant.id,
                )
                if exists:
                    entity_label = (
                        "product variant"
                        if entity_type == "product_variant"
                        else "loose vegetable product"
                    )
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"A {entity_label} with SKU '{sku}' already exists in this shop.",
                    )
            variant.sku = sku
            updated_fields["sku"] = variant.sku
            variant_args.append(variant.sku)
            variant_sets.append(f"sku = ${len(variant_args)}")

        if "selling_price" in update_data:
            variant.selling_price = update_data["selling_price"]
            updated_fields["selling_price"] = str(variant.selling_price)
            variant_args.append(variant.selling_price)
            variant_sets.append(f"selling_price = ${len(variant_args)}")

        if "offer_price" in update_data:
            offer_price = update_data["offer_price"]
            variant.offer_price = offer_price
            updated_fields["offer_price"] = str(offer_price) if offer_price is not None else None
            variant_args.append(offer_price)
            variant_sets.append(f"offer_price = ${len(variant_args)}")

        if "tax_rate" in update_data:
            variant.tax_rate = update_data["tax_rate"]
            updated_fields["tax_rate"] = str(variant.tax_rate)
            variant_args.append(variant.tax_rate)
            variant_sets.append(f"tax_rate = ${len(variant_args)}")

        if "stock_quantity" in update_data:
            variant.stock_quantity = update_data["stock_quantity"]
            updated_fields["stock_quantity"] = str(variant.stock_quantity)
            variant_args.append(variant.stock_quantity)
            variant_sets.append(f"stock_quantity = ${len(variant_args)}")

        if "low_stock_threshold" in update_data:
            variant.low_stock_threshold = update_data["low_stock_threshold"]
            updated_fields["low_stock_threshold"] = str(variant.low_stock_threshold)
            variant_args.append(variant.low_stock_threshold)
            variant_sets.append(f"low_stock_threshold = ${len(variant_args)}")

        if (
            variant.offer_price is not None
            and variant.offer_price > variant.selling_price
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Offer price cannot be greater than selling price",
            )

        now = datetime.now(timezone.utc)
        async with db.transaction():
            if product_sets and product is not None:
                product_args.append(now)
                product_sets.append(f"updated_at = ${len(product_args)}")
                product_args.append(product.id)
                pid_idx = len(product_args)
                product_args.append(tenant_id)
                tid_idx = len(product_args)
                await db.execute(
                    f"UPDATE products SET {', '.join(product_sets)} WHERE id = ${pid_idx} AND tenant_id = ${tid_idx}",
                    *product_args,
                )

            if variant_sets:
                variant_args.append(now)
                variant_sets.append(f"updated_at = ${len(variant_args)}")
                variant_args.append(saved_variant_id)
                vid_idx = len(variant_args)
                variant_args.append(tenant_id)
                tid_idx = len(variant_args)
                await db.execute(
                    f"UPDATE product_variants SET {', '.join(variant_sets)} WHERE id = ${vid_idx} AND tenant_id = ${tid_idx}",
                    *variant_args,
                )

            if updated_fields:
                from app.services.audit_service import log as audit_log
                await audit_log(
                    db=db,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    action="PRODUCT_UPDATED",
                    entity_type="product_variant",
                    entity_id=saved_variant_id,
                    description="Product variant updated",
                    new_values=updated_fields,
                )

        return {
            "variant_id": saved_variant_id,
            "updated_fields": updated_fields,
        }

    # =====================================================
    # UPDATE PRODUCT VARIANT INVENTORY
    # =====================================================

    async def update_variant_inventory(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        user_id: UUID,
        variant_id: UUID,
        data: ProductVariantInventoryUpdate,
    ) -> dict:
        update_data = data.model_dump(exclude_unset=True)
        if not update_data:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="At least one of selling_price, offer_price, or stock_quantity must be provided.",
            )

        variant = await self.repository.get_variant_by_id(
            db=db,
            tenant_id=tenant_id,
            variant_id=variant_id,
        )
        if variant is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Product variant not found",
            )

        if "selling_price" in update_data:
            variant.selling_price = update_data["selling_price"]
        if "offer_price" in update_data:
            variant.offer_price = update_data["offer_price"]
        if "stock_quantity" in update_data:
            variant.stock_quantity = update_data["stock_quantity"]

        if (
            variant.offer_price is not None
            and variant.offer_price > variant.selling_price
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Offer price cannot be greater than selling price",
            )
        if variant.stock_quantity < 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Stock quantity cannot be negative",
            )

        new_vals = {}
        set_clauses = []
        args = []
        for field in ("selling_price", "offer_price", "stock_quantity"):
            if field in update_data:
                new_vals[field] = update_data[field]
                args.append(update_data[field])
                set_clauses.append(f"{field} = ${len(args)}")

        async with db.transaction():
            if set_clauses:
                args.append(datetime.now(timezone.utc))
                set_clauses.append(f"updated_at = ${len(args)}")
                args.append(variant.id)
                vid_idx = len(args)
                args.append(tenant_id)
                tid_idx = len(args)
                updated_row = await db.fetchrow(
                    f"UPDATE product_variants SET {', '.join(set_clauses)} WHERE id = ${vid_idx} AND tenant_id = ${tid_idx} RETURNING *",
                    *args,
                )
                if updated_row is not None:
                    variant = to_row_model(updated_row)

            if new_vals:
                from app.services.audit_service import log as audit_log
                await audit_log(
                    db=db,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    action="INVENTORY_UPDATED",
                    entity_type="product_variant",
                    entity_id=variant.id,
                    description="Inventory/Price updated for variant",
                    new_values=new_vals,
                )

        return {
            "id": variant.id,
            "product_id": variant.product_id,
            "selling_price": variant.selling_price,
            "offer_price": variant.offer_price,
            "stock_quantity": variant.stock_quantity,
        }

    # =====================================================
    # DEACTIVATE / SOFT DELETE PRODUCT
    # =====================================================

    async def deactivate_product(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        user_id: UUID,
        product_id: UUID,
    ) -> dict:
        row = await db.fetchrow(
            "SELECT * FROM products WHERE id = $1 LIMIT 1",
            product_id,
        )
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Product not found",
            )
        product = to_row_model(row)

        if product.tenant_id != tenant_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cannot delete product belonging to another shop",
            )

        if product.status == "INACTIVE":
            return {
                "success": True,
                "message": "Product is already inactive",
                "product_id": str(product.id),
                "status": "INACTIVE",
            }

        previous_status = product.status
        async with db.transaction():
            await db.execute(
                "UPDATE products SET status = 'INACTIVE', updated_at = $1 WHERE id = $2 AND tenant_id = $3",
                datetime.now(timezone.utc),
                product.id,
                tenant_id,
            )

            from app.services.audit_service import log as audit_log
            await audit_log(
                db=db,
                tenant_id=tenant_id,
                user_id=user_id,
                action="PRODUCT_DEACTIVATED",
                entity_type="product",
                entity_id=product.id,
                description=f"Product '{product.name}' deactivated",
                old_values={
                    "product_id": str(product.id),
                    "name": product.name,
                    "status": previous_status,
                },
                new_values={"status": "INACTIVE"},
            )

        return {
            "success": True,
            "message": "Product deactivated successfully",
            "product_id": str(product.id),
            "status": "INACTIVE",
        }


product_service = ProductService()
