from fastapi import APIRouter, Depends, HTTPException, Request

from app.core.database import AsyncPGSession, get_db
from app.schemas.auth import RegistrationRequest
from app.services.auth_service import register_shop_and_user

from app.core.security import create_access_token
from app.schemas.auth import (
    LoginRequest,
    AuthMeResponse,
    UserProfileUpdateRequest,
    UserPhoneUpdateRequest,
)
from app.services.auth_service import login_user
from app.services.user_service import update_user_profile, update_user_phone

from fastapi import Depends
from app.core.dependencies import get_current_user

from app.core.config import settings
from app.core.rate_limit import (
    limiter,
    get_safe_client_ip,
    enforce_distributed_rate_limit,
    hash_rate_limit_identifier,
)


router = APIRouter(
    prefix="/auth",
    tags=["Authentication"],
)


# endpoints for user and shop registration 
@router.post("/register")
@limiter.limit("3/10minutes")
async def register(
    request: Request,
    data: RegistrationRequest,
    db: AsyncPGSession = Depends(get_db),
):
    # Enforce distributed rate limiting across multiple workers
    client_ip = get_safe_client_ip(request)
    await enforce_distributed_rate_limit(
        key=f"register:{client_ip}",
        max_requests=3,
        window_seconds=600,
        error_detail="Too many registration attempts. Please try again in 10 minutes.",
    )

    try:
        async with db.transaction():
            tenant, user = await register_shop_and_user(
                db=db,
                shop_data=data.shop,
                user_data=data.user,
            )

        return {
            "success": True,
            "message": "Shop and user registered successfully",
            "shop": {
                "id": str(tenant.id),
                "name": tenant.name,
            },
            "user": {
                "id": str(user.id),
                "name": user.name,
            },
        }

    except ValueError as exc:
        await db.rollback()

        raise HTTPException(
            status_code=400,
            detail=str(exc),
        )

    except HTTPException:
        await db.rollback()
        raise

    except Exception:
        await db.rollback()

        raise HTTPException(
            status_code=500,
            detail="Registration failed",
        )



#enpoints for user login and token generation------

@router.post("/login")
@limiter.limit("5/minute")
async def login(
    request: Request,
    data: LoginRequest,
    db: AsyncPGSession = Depends(get_db),
):
    # Enforce distributed IP-level limit across workers
    client_ip = get_safe_client_ip(request)
    await enforce_distributed_rate_limit(
        key=f"login:ip:{client_ip}",
        max_requests=settings.RATE_LIMIT_LOGIN_PER_MINUTE,
        window_seconds=60,
        error_detail="Too many login attempts from this IP address. Please try again later.",
    )

    # Enforce distributed account-level limit against brute-force attempts without storing raw PII
    clean_identifier = (data.identifier or "").strip().lower()
    if clean_identifier:
        account_hash_key = hash_rate_limit_identifier(clean_identifier, prefix="login_acct")
        await enforce_distributed_rate_limit(
            key=account_hash_key,
            max_requests=10,
            window_seconds=600,
            error_detail="Too many login attempts for this account. Please try again later.",
        )

    try:
        async with db.transaction():
            # Authenticate user
            user, tenant, role = await login_user(
                db=db,
                identifier=data.identifier,
                password=data.password,
            )

            from app.services.audit_service import log as audit_log
            await audit_log(
                db=db,
                tenant_id=tenant.id,
                user_id=user.id,
                action="AUTH_LOGIN",
                entity_type="user",
                entity_id=user.id,
                description=f"User {user.name} logged in",
            )

        # Create JWT access token
        access_token = create_access_token(
            user_id=user.id,
            tenant_id=tenant.id,
            role_id=role.id,
        )

        return {
            "success": True,
            "message": "Login successful",
            "access_token": access_token,
            "token_type": "bearer",
        }

    except ValueError as exc:
        await db.rollback()

        raise HTTPException(
            status_code=401,
            detail=str(exc),
        )

    except Exception:
        await db.rollback()

        raise HTTPException(
            status_code=500,
            detail="Login failed",
        )

#for find the user-------

@router.get(
    "/me",
    response_model=AuthMeResponse,
)
async def get_me(
    current_user: dict = Depends(get_current_user),
):
    user = current_user["user"]
    tenant = current_user["tenant"]
    role = current_user["role"]

    return {
        "type": "success",
        "message": "Authenticated user verified successfully",
        "data": {
            "user": {
                "id": str(user.id),
                "name": user.name,
                "phone": user.phone,
                "email": user.email,
                "status": user.status,
            },
            "tenant": {
                "id": str(tenant.id),
                "name": tenant.name,
                "business_name": tenant.business_name,
                "status": tenant.status,
            },
            "role": {
                "id": str(role.id),
                "name": role.name,
                "description": role.description,
            },
            "authenticated": True,
        }
    }


@router.patch(
    "/me",
)
async def update_auth_me(
    update_data: UserProfileUpdateRequest,
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """
    Update the authenticated user's profile details.
    """
    return await update_user_profile(
        db=db,
        current_user=current_user,
        update_data=update_data,
    )


@router.patch(
    "/me/phone",
)
async def update_auth_me_phone(
    update_data: UserPhoneUpdateRequest,
    db: AsyncPGSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """
    Update the authenticated user's mobile phone number.
    """
    return await update_user_phone(
        db=db,
        current_user=current_user,
        new_phone=update_data.phone_number,
    )
