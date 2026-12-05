from datetime import datetime, timezone
from uuid import uuid4

from app.core.database import AsyncPGSession, RowModel, to_row_model
from app.core.security import (
    async_hash_password,
    async_verify_password,
)


async def register_shop_and_user(
    db: AsyncPGSession,
    shop_data,
    user_data,
):
    """
    Register a new Shop and its first User.
    The Shop, User, and UserRole are created in the same database transaction.
    Caller is responsible for commit/rollback.
    """
    # 1. CHECK USER PHONE
    existing_users_by_phone = await db.fetch(
        "SELECT id, password_hash FROM users WHERE phone = $1",
        user_data.phone_number,
    )

    if existing_users_by_phone:
        for existing_user in existing_users_by_phone:
            existing_role = await db.fetchrow(
                """
                SELECT r.name
                FROM roles r
                JOIN user_roles ur ON ur.role_id = r.id
                WHERE ur.user_id = $1
                LIMIT 1
                """,
                existing_user["id"],
            )
            role_name = existing_role["name"].upper() if existing_role else None

            if role_name in {"EMPLOYEE", "MANAGER"}:
                raise ValueError("User phone number already registered")

            if role_name != "OWNER":
                raise ValueError("User phone number already registered")

            if await async_verify_password(user_data.password, existing_user["password_hash"]):
                raise ValueError(
                    "Password must be different from existing owner accounts using this phone number"
                )

    # 2. CHECK USER EMAIL
    if user_data.email:
        existing_email = await db.fetchval(
            "SELECT 1 FROM users WHERE email = $1 LIMIT 1",
            user_data.email,
        )
        if existing_email:
            raise ValueError("User email already registered")

    # 3. CREATE SHOP / TENANT
    tenant_id = uuid4()
    now = datetime.now(timezone.utc)
    tenant_row = await db.fetchrow(
        """
        INSERT INTO tenants (id, name, business_name, phone, email, address, status, created_at, updated_at)
        VALUES ($1, $2, $3, $4, $5, $6, 'ACTIVE', $7, $7)
        RETURNING *
        """,
        tenant_id,
        shop_data.name,
        shop_data.business_name,
        shop_data.phone_number,
        shop_data.email,
        shop_data.address,
        now,
    )
    tenant = to_row_model(tenant_row)

    # 4. HASH USER PASSWORD
    password_hash = await async_hash_password(user_data.password)

    # 5. CREATE USER
    user_id = uuid4()
    user_row = await db.fetchrow(
        """
        INSERT INTO users (id, tenant_id, name, email, phone, password_hash, status, created_at, updated_at)
        VALUES ($1, $2, $3, $4, $5, $6, 'ACTIVE', $7, $7)
        RETURNING *
        """,
        user_id,
        tenant_id,
        user_data.name,
        user_data.email,
        user_data.phone_number,
        password_hash,
        now,
    )
    user = to_row_model(user_row)

    # 6. FIND OWNER ROLE
    owner_role = await db.fetchrow(
        "SELECT id, name, description FROM roles WHERE name = 'OWNER' LIMIT 1"
    )
    if owner_role is None:
        raise ValueError("OWNER role does not exist")

    # 7. ASSIGN OWNER ROLE TO USER
    await db.execute(
        """
        INSERT INTO user_roles (id, user_id, role_id, created_at)
        VALUES ($1, $2, $3, $4)
        """,
        uuid4(),
        user_id,
        owner_role["id"],
        now,
    )

    return tenant, user


async def login_user(
    db: AsyncPGSession,
    identifier: str,
    password: str,
):
    """
    Authenticate a ShopFlow user using email or phone number.
    Returns (user, tenant, role). Caller is responsible for commit/rollback.
    """
    if "@" in identifier:
        user_row = await db.fetchrow(
            "SELECT * FROM users WHERE email = $1 LIMIT 1",
            identifier,
        )
        if user_row is None:
            raise ValueError("Invalid email/phone or password")

        user = to_row_model(user_row)
        if user.status != "ACTIVE":
            raise ValueError("User account is not active")

        tenant_row = await db.fetchrow(
            "SELECT * FROM tenants WHERE id = $1 LIMIT 1",
            user.tenant_id,
        )
        if tenant_row is None:
            raise ValueError("User shop not found")

        tenant = to_row_model(tenant_row)
        if tenant.status != "ACTIVE":
            raise ValueError("Shop account is not active")

        password_valid = await async_verify_password(password, user.password_hash)
        if not password_valid:
            raise ValueError("Invalid email/phone or password")
    else:
        matching_users = await db.fetch(
            "SELECT * FROM users WHERE phone = $1",
            identifier,
        )
        if not matching_users:
            raise ValueError("Invalid email/phone or password")

        matching_password_users = []
        for u in matching_users:
            if await async_verify_password(password, u["password_hash"]):
                matching_password_users.append(u)

        if len(matching_password_users) == 0:
            raise ValueError("Invalid email/phone or password")

        if len(matching_password_users) > 1:
            raise ValueError(
                "Multiple accounts match this credential. Please log in using your unique email or another supported identifier."
            )

        user = to_row_model(matching_password_users[0])
        if user.status != "ACTIVE":
            raise ValueError("User account is not active")

        tenant_row = await db.fetchrow(
            "SELECT * FROM tenants WHERE id = $1 LIMIT 1",
            user.tenant_id,
        )
        if tenant_row is None:
            raise ValueError("User shop not found")

        tenant = to_row_model(tenant_row)
        if tenant.status != "ACTIVE":
            raise ValueError("Shop account is not active")

    # Update last login time
    now = datetime.now(timezone.utc)
    await db.execute(
        "UPDATE users SET last_login_at = $1 WHERE id = $2",
        now,
        user.id,
    )
    user.last_login_at = now

    # Get user's role
    role_row = await db.fetchrow(
        """
        SELECT r.*
        FROM roles r
        JOIN user_roles ur ON ur.role_id = r.id
        WHERE ur.user_id = $1
        LIMIT 1
        """,
        user.id,
    )
    if role_row is None:
        raise ValueError("User role not found")

    role = to_row_model(role_row)
    return user, tenant, role
