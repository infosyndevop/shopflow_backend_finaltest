from fastapi import APIRouter, Depends, HTTPException, status

from app.core.database import AsyncPGSession, get_db
from app.core.dependencies import get_current_user, require_roles
from app.core.cache import cache_service
from app.core.redis import make_tenant_key
from app.schemas.category import CategoryCreate, CategoryResponse
from app.services.category_service import category_service


router = APIRouter(
    prefix="/categories",
    tags=["Categories"],
)


# =========================================================
# Create Category
# =========================================================

@router.post(
    "",
    response_model=CategoryResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_category(
    data: CategoryCreate,
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(require_roles(["OWNER", "MANAGER","EMPLOYEE"])),
):

    tenant_id = current_user["tenant_id"]

    category = await category_service.create_category(
        db=db,
        tenant_id=tenant_id,
        data=data,
    )

    await cache_service.invalidate_categories(tenant_id)

    return category


# =========================================================
# Get Shop Categories
# =========================================================

@router.get(
    "",
    response_model=list[CategoryResponse],
)
async def get_categories(
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):

    tenant_id = current_user["tenant_id"]
    cache_key = make_tenant_key(tenant_id, "categories", "all")

    cached = await cache_service.get_json(cache_key)
    if cached is not None:
        return [CategoryResponse.model_validate(c) for c in cached]

    categories = await category_service.get_categories(
        db=db,
        tenant_id=tenant_id,
    )

    serialized = [CategoryResponse.model_validate(c).model_dump() for c in categories]
    await cache_service.set_json(cache_key, serialized, ttl_seconds=1800)

    return categories
