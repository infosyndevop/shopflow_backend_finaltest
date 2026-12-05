from datetime import datetime, timezone
import uuid

from fastapi import HTTPException, status

from app.core.database import AsyncPGSession, to_row_model
from app.core.security import async_hash_password


async def create_employee(
    db: AsyncPGSession,
    current_user,
    tenant,
    employee_data,
):
    """
    Create a new employee or manager.
    User + UserRole + AuditLog are created in the caller's transaction.
    """
    if current_user is None:
        raise ValueError("Authentication required")

    role_name = getattr(current_user, "role_name", None)
    if role_name and role_name.upper() != "OWNER":
        raise PermissionError("Only OWNER can create employees")

    if tenant is None:
        raise ValueError("Tenant not found")
    if tenant.status != "ACTIVE":
        raise ValueError("Shop account is not active")

    tenant_id = tenant.id

    # Check user phone
    existing_phone = await db.fetchval(
        "SELECT 1 FROM users WHERE phone = $1 LIMIT 1",
        employee_data.phone_number,
    )
    if existing_phone:
        raise ValueError("User phone number already registered")

    # Check user email
    if employee_data.email:
        existing_email = await db.fetchval(
            "SELECT 1 FROM users WHERE email = $1 LIMIT 1",
            employee_data.email,
        )
        if existing_email:
            raise ValueError("User email already registered")

    # Find requested role
    requested_role = employee_data.role.upper()
    if requested_role not in {"EMPLOYEE", "MANAGER"}:
        raise ValueError("Invalid role. Only EMPLOYEE or MANAGER is allowed")

    role_row = await db.fetchrow(
        "SELECT * FROM roles WHERE name = $1 LIMIT 1",
        requested_role,
    )
    if role_row is None:
        raise ValueError(f"{requested_role} role does not exist")
    role = to_row_model(role_row)

    # Hash password
    password_hash = await async_hash_password(employee_data.password)

    now = datetime.now(timezone.utc)
    user_id = uuid.uuid4()
    user_row = await db.fetchrow(
        """
        INSERT INTO users (id, tenant_id, name, email, phone, password_hash, status, created_at, updated_at)
        VALUES ($1, $2, $3, $4, $5, $6, 'ACTIVE', $7, $7)
        RETURNING *
        """,
        user_id,
        tenant_id,
        employee_data.name,
        employee_data.email,
        employee_data.phone_number,
        password_hash,
        now,
    )
    user = to_row_model(user_row)

    await db.execute(
        """
        INSERT INTO user_roles (id, user_id, role_id, created_at)
        VALUES ($1, $2, $3, $4)
        """,
        uuid.uuid4(),
        user.id,
        role.id,
        now,
    )

    from app.services.audit_service import log as audit_log
    await audit_log(
        db=db,
        tenant_id=tenant_id,
        user_id=current_user.id,
        action="USER_CREATED",
        entity_type="user",
        entity_id=user.id,
        description=f"Created user {user.name} with role {role.name}",
        new_values={
            "name": user.name,
            "email": user.email,
            "phone": user.phone,
            "role": role.name,
        },
    )

    return user, role


async def update_user_profile(
    db: AsyncPGSession,
    current_user: dict,
    update_data,
) -> dict:
    """Update the current authenticated user's profile."""
    update_dict = update_data.model_dump(exclude_unset=True)
    if not update_dict:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No fields provided for update",
        )

    user = current_user["user"]
    allowed_fields = {"name", "email"}

    old_values = {}
    new_values = {}
    set_clauses = []
    args = []

    for key, value in update_dict.items():
        if key not in allowed_fields:
            continue
        old_val = getattr(user, key, None)
        if old_val != value:
            old_values[key] = old_val
            new_values[key] = value
        setattr(user, key, value)
        args.append(value)
        set_clauses.append(f"{key} = ${len(args)}")

    async with db.transaction():
        if set_clauses:
            args.append(datetime.now(timezone.utc))
            set_clauses.append(f"updated_at = ${len(args)}")
            args.append(user.id)
            id_idx = len(args)
            updated_row = await db.fetchrow(
                f"UPDATE users SET {', '.join(set_clauses)} WHERE id = ${id_idx} RETURNING *",
                *args,
            )
            if updated_row is not None:
                user = to_row_model(updated_row)

        if new_values:
            from app.services.audit_service import log as audit_log
            await audit_log(
                db=db,
                tenant_id=current_user["tenant_id"],
                user_id=user.id,
                action="USER_PROFILE_UPDATED",
                entity_type="user",
                entity_id=user.id,
                description=f"User {user.name} updated profile",
                old_values=old_values,
                new_values=new_values,
            )

    return {
        "type": "success",
        "message": "Profile updated successfully",
        "data": {
            "user": {
                "id": str(user.id),
                "name": user.name,
                "phone": user.phone,
                "email": user.email,
                "status": user.status,
                "created_at": user.created_at,
                "updated_at": getattr(user, "updated_at", None),
            }
        },
    }


async def update_user_phone(
    db: AsyncPGSession,
    current_user: dict,
    new_phone: str,
) -> dict:
    """Update the authenticated user's phone number."""
    phone = new_phone.strip()
    if not phone or len(phone) < 10 or len(phone) > 20:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Phone number must be between 10 and 20 digits",
        )

    user = current_user["user"]
    tenant_id = current_user["tenant_id"]
    caller_role = current_user["role"].name.upper()
    old_phone = user.phone

    if phone == old_phone:
        return {
            "type": "success",
            "message": "Phone number updated successfully",
            "data": {
                "user": {
                    "id": str(user.id),
                    "name": user.name,
                    "phone": user.phone,
                    "email": user.email,
                    "status": user.status,
                    "created_at": user.created_at,
                    "updated_at": getattr(user, "updated_at", None),
                }
            },
        }

    existing_users = await db.fetch(
        "SELECT id, tenant_id FROM users WHERE phone = $1 AND id != $2",
        phone,
        user.id,
    )

    for existing_user in existing_users:
        if existing_user["tenant_id"] == tenant_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Phone number already registered in this shop",
            )

    if caller_role in {"EMPLOYEE", "MANAGER"}:
        if existing_users:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Phone number already registered to another account",
            )

    if caller_role == "OWNER":
        for existing_user in existing_users:
            eu_role = await db.fetchrow(
                """
                SELECT r.name
                FROM roles r
                JOIN user_roles ur ON ur.role_id = r.id
                WHERE ur.user_id = $1
                LIMIT 1
                """,
                existing_user["id"],
            )
            eu_role_name = eu_role["name"].upper() if eu_role else None

            if eu_role_name in {"EMPLOYEE", "MANAGER"}:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Phone number already registered to an employee or manager",
                )

            if eu_role_name != "OWNER":
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Phone number already registered to an incompatible account",
                )

    async with db.transaction():
        updated_row = await db.fetchrow(
            "UPDATE users SET phone = $1, updated_at = $2 WHERE id = $3 RETURNING *",
            phone,
            datetime.now(timezone.utc),
            user.id,
        )
        if updated_row is not None:
            user = to_row_model(updated_row)

        from app.services.audit_service import log as audit_log
        await audit_log(
            db=db,
            tenant_id=tenant_id,
            user_id=user.id,
            action="USER_PHONE_UPDATED",
            entity_type="user",
            entity_id=user.id,
            description=f"User {user.name} updated phone number",
            old_values={"phone": old_phone},
            new_values={"phone": phone},
        )

    return {
        "type": "success",
        "message": "Phone number updated successfully",
        "data": {
            "user": {
                "id": str(user.id),
                "name": user.name,
                "phone": user.phone,
                "email": user.email,
                "status": user.status,
                "created_at": user.created_at,
                "updated_at": getattr(user, "updated_at", None),
            }
        },
    }


async def deactivate_employee(
    db: AsyncPGSession,
    current_user: dict,
    employee_id: uuid.UUID,
) -> dict:
    """Soft-delete / deactivate an EMPLOYEE or MANAGER."""
    caller_role = current_user["role"].name.upper()
    if caller_role != "OWNER":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only OWNER can remove employees",
        )

    tenant_id = current_user["tenant_id"]
    caller_id = current_user["user_id"]

    target_row = await db.fetchrow(
        "SELECT * FROM users WHERE id = $1 LIMIT 1",
        employee_id,
    )
    if target_row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Employee not found",
        )
    target_user = to_row_model(target_row)

    if target_user.tenant_id != tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot remove employee belonging to another shop",
        )

    target_role = await db.fetchrow(
        """
        SELECT r.name
        FROM roles r
        JOIN user_roles ur ON ur.role_id = r.id
        WHERE ur.user_id = $1
        LIMIT 1
        """,
        target_user.id,
    )
    target_role_name = target_role["name"].upper() if target_role else None

    if target_role_name not in {"EMPLOYEE", "MANAGER"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot remove owner through this endpoint. Only EMPLOYEE or MANAGER can be removed.",
        )

    if target_user.status == "INACTIVE":
        return {
            "success": True,
            "message": "Employee is already inactive",
            "employee": {
                "id": str(target_user.id),
                "name": target_user.name,
                "role": target_role_name,
                "status": "INACTIVE",
            },
        }

    previous_status = target_user.status
    async with db.transaction():
        await db.execute(
            "UPDATE users SET status = 'INACTIVE', updated_at = $1 WHERE id = $2",
            datetime.now(timezone.utc),
            target_user.id,
        )

        from app.services.audit_service import log as audit_log
        await audit_log(
            db=db,
            tenant_id=tenant_id,
            user_id=caller_id,
            action="USER_DEACTIVATED",
            entity_type="user",
            entity_id=target_user.id,
            description=f"Deactivated user {target_user.name} with role {target_role_name}",
            old_values={
                "employee_id": str(target_user.id),
                "name": target_user.name,
                "role": target_role_name,
                "status": previous_status,
            },
            new_values={"status": "INACTIVE"},
        )

    return {
        "success": True,
        "message": "Employee removed successfully",
        "employee": {
            "id": str(target_user.id),
            "name": target_user.name,
            "role": target_role_name,
            "status": "INACTIVE",
        },
    }
