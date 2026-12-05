from uuid import UUID

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

from app.core.database import AsyncPGSession, RowModel, get_db
from app.core.security import JWTError, decode_access_token


# ============================================================
# HTTP BEARER SECURITY
# ============================================================

security = HTTPBearer()


# ============================================================
# GET CURRENT AUTHENTICATED USER
# ============================================================

async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: AsyncPGSession = Depends(get_db),
):
    """
    Verify JWT and load the authenticated user's complete context.

    Returns:
        {
            "user_id": UUID,
            "tenant_id": UUID,
            "role_id": UUID,
            "user": RowModel,
            "tenant": RowModel,
            "role": RowModel
        }

    Security rules:
    - JWT must be valid.
    - User must exist.
    - User must belong to the tenant in the JWT.
    - User must be ACTIVE.
    - Tenant must exist.
    - Tenant must be ACTIVE.
    - User must actually have the role from the JWT.
    """
    token = credentials.credentials

    try:
        payload = decode_access_token(token)
    except JWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired authentication token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user_id = payload.get("sub")
    tenant_id = payload.get("tenant_id")
    role_id = payload.get("role_id")

    if not user_id or not tenant_id or not role_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        user_uuid = UUID(str(user_id))
        tenant_uuid = UUID(str(tenant_id))
        role_uuid = UUID(str(role_id))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Consolidated auth context query (1 SQL round-trip)
    row = await db.fetchrow(
        """
        SELECT
            u.id AS u_id,
            u.tenant_id AS u_tenant_id,
            u.name AS u_name,
            u.email AS u_email,
            u.phone AS u_phone,
            u.password_hash AS u_password_hash,
            u.status AS u_status,
            u.created_at AS u_created_at,
            t.id AS t_id,
            t.name AS t_name,
            t.business_name AS t_business_name,
            t.phone AS t_phone,
            t.email AS t_email,
            t.address AS t_address,
            t.status AS t_status,
            t.last_bill_number AS t_last_bill_number,
            t.created_at AS t_created_at,
            t.updated_at AS t_updated_at,
            r.id AS r_id,
            r.name AS r_name,
            r.description AS r_description,
            r.created_at AS r_created_at
        FROM users u
        JOIN tenants t ON t.id = u.tenant_id
        JOIN user_roles ur ON ur.user_id = u.id
        JOIN roles r ON r.id = ur.role_id
        WHERE u.id = $1
          AND u.tenant_id = $2
          AND ur.role_id = $3
        LIMIT 1
        """,
        user_uuid,
        tenant_uuid,
        role_uuid,
    )

    if row is not None:
        user = RowModel({
            "id": row["u_id"],
            "tenant_id": row["u_tenant_id"],
            "name": row["u_name"],
            "email": row["u_email"],
            "phone": row["u_phone"],
            "password_hash": row["u_password_hash"],
            "status": row["u_status"],
            "created_at": row["u_created_at"],
        })
        tenant = RowModel({
            "id": row["t_id"],
            "name": row["t_name"],
            "business_name": row["t_business_name"],
            "phone": row["t_phone"],
            "email": row["t_email"],
            "address": row["t_address"],
            "status": row["t_status"],
            "last_bill_number": row["t_last_bill_number"],
            "created_at": row["t_created_at"],
            "updated_at": row["t_updated_at"],
        })
        role = RowModel({
            "id": row["r_id"],
            "name": row["r_name"],
            "description": row["r_description"],
            "created_at": row["r_created_at"],
        })

        if user.status != "ACTIVE":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="User account is inactive",
            )

        if tenant.status != "ACTIVE":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Shop account is inactive",
            )

        return {
            "user_id": user.id,
            "tenant_id": user.tenant_id,
            "role_id": role.id,
            "user": user,
            "tenant": tenant,
            "role": role,
        }

    # Error disambiguation (only on failed lookup)
    user_row = await db.fetchrow(
        "SELECT id, tenant_id, status FROM users WHERE id = $1 AND tenant_id = $2 LIMIT 1",
        user_uuid,
        tenant_uuid,
    )
    if user_row is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if user_row["status"] != "ACTIVE":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is inactive",
        )

    tenant_row = await db.fetchrow(
        "SELECT id, status FROM tenants WHERE id = $1 LIMIT 1",
        tenant_uuid,
    )
    if tenant_row is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Shop not found",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if tenant_row["status"] != "ACTIVE":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Shop account is inactive",
        )

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="User role not found",
    )


# ============================================================
# AUTHORIZATION DEPENDENCY
# ============================================================

def require_roles(allowed_roles: list[str]):
    """
    Dependency to enforce role-based access control.
    """
    def role_checker(current_user: dict = Depends(get_current_user)):
        role_name = current_user["role"].name.upper()
        if role_name not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied. Requires one of: {', '.join(allowed_roles)}"
            )
        return current_user
    return role_checker
