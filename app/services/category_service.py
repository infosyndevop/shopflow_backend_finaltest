from uuid import UUID

from fastapi import HTTPException, status

from app.core.database import AsyncPGSession, RowModel
from app.repositories.category_repository import CategoryRepository
from app.schemas.category import CategoryCreate


class CategoryService:

    def __init__(self):
        self.repository = CategoryRepository()

    async def create_category(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        data: CategoryCreate,
    ) -> RowModel:
        name = data.name.strip()
        if not name:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Category name cannot be empty",
            )

        existing = await self.repository.get_by_name(
            db=db,
            tenant_id=tenant_id,
            name=name,
        )
        if existing:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Category already exists",
            )

        async with db.transaction():
            category = await self.repository.create(
                db=db,
                category={
                    "tenant_id": tenant_id,
                    "name": name,
                    "description": data.description.strip() if data.description else None,
                    "status": "ACTIVE",
                },
            )

        return category

    async def get_categories(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
    ) -> list[RowModel]:
        return await self.repository.get_all(
            db=db,
            tenant_id=tenant_id,
        )


category_service = CategoryService()
