from datetime import datetime, timezone
from uuid import UUID, uuid4

from app.core.database import AsyncPGSession, RowModel, to_row_model, to_row_models


class CategoryRepository:

    async def create(
        self,
        db: AsyncPGSession,
        category: dict | RowModel,
    ) -> RowModel:
        data = category.to_dict() if isinstance(category, RowModel) else dict(category)
        cat_id = data.get("id") or uuid4()
        now = datetime.now(timezone.utc)
        row = await db.fetchrow(
            """
            INSERT INTO categories (id, tenant_id, name, description, status, created_at, updated_at)
            VALUES ($1, $2, $3, $4, $5, $6, $6)
            RETURNING *
            """,
            cat_id,
            data["tenant_id"],
            data["name"],
            data.get("description"),
            data.get("status", "ACTIVE"),
            now,
        )
        return to_row_model(row)

    async def get_by_name(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        name: str,
    ) -> RowModel | None:
        row = await db.fetchrow(
            """
            SELECT * FROM categories
            WHERE tenant_id = $1 AND LOWER(name) = LOWER($2)
            LIMIT 1
            """,
            tenant_id,
            name,
        )
        return to_row_model(row)

    async def get_all(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
    ) -> list[RowModel]:
        rows = await db.fetch(
            """
            SELECT * FROM categories
            WHERE tenant_id = $1 AND status = 'ACTIVE'
            ORDER BY name ASC
            """,
            tenant_id,
        )
        return to_row_models(rows)


category_repository = CategoryRepository()
