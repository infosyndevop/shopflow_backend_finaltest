import asyncio
from datetime import datetime, timedelta, timezone

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
import jwt as pyjwt
from jwt.exceptions import PyJWTError as JWTError  # noqa: F401 - exported for callers

from app.core.bindings import get_runtime_int, get_runtime_setting, is_pyodide_runtime


# ==================================================
# PASSWORD HASHING
# ==================================================

password_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    """
    Hash a plain-text password using Argon2 (synchronous).
    """
    return password_hasher.hash(password)


async def async_hash_password(password: str) -> str:
    """
    Non-blocking Argon2 password hashing executed in a threadpool worker on CPython
    to prevent event-loop starvation. On Cloudflare Python Workers (Pyodide),
    executes directly in the single-threaded Wasm runtime without OS threads.
    """
    if is_pyodide_runtime():
        return hash_password(password)
    try:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, hash_password, password)
    except (RuntimeError, NotImplementedError):
        return hash_password(password)


def verify_password(
    password: str,
    password_hash: str,
) -> bool:
    """
    Verify a plain-text password against an Argon2 hash (synchronous).
    """
    try:
        return password_hasher.verify(
            password_hash,
            password,
        )
    except VerifyMismatchError:
        return False


async def async_verify_password(
    password: str,
    password_hash: str,
) -> bool:
    """
    Non-blocking Argon2 password verification executed in a threadpool worker on CPython
    to prevent event-loop starvation. On Cloudflare Python Workers (Pyodide),
    executes directly in the single-threaded Wasm runtime without OS threads.
    """
    if is_pyodide_runtime():
        return verify_password(password, password_hash)
    try:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, verify_password, password, password_hash)
    except (RuntimeError, NotImplementedError):
        return verify_password(password, password_hash)


# ==================================================
# JWT ACCESS TOKEN
# ==================================================

def create_access_token(
    user_id,
    tenant_id,
    role_id,
) -> str:
    """
    Create a JWT access token for an authenticated ShopFlow user.
    Uses PyJWT (pure-Python HS256) and resolves JWT_SECRET_KEY from
    Cloudflare Worker bindings or local settings.
    """
    now = datetime.now(timezone.utc)
    expire_minutes = get_runtime_int("ACCESS_TOKEN_EXPIRE_MINUTES", default=60)
    secret_key = str(get_runtime_setting("JWT_SECRET_KEY", default=""))
    algorithm = str(get_runtime_setting("JWT_ALGORITHM", default="HS256"))

    expire = now + timedelta(minutes=expire_minutes)

    payload = {
        "sub": str(user_id),
        "tenant_id": str(tenant_id),
        "role_id": str(role_id),
        "iat": now,
        "exp": expire,
    }

    return pyjwt.encode(
        payload,
        secret_key,
        algorithm=algorithm,
    )


def decode_access_token(token: str) -> dict:
    """
    Decode and verify a JWT access token using runtime secret and algorithm.
    Raises `JWTError` on invalid or expired tokens.
    """
    secret_key = str(get_runtime_setting("JWT_SECRET_KEY", default=""))
    algorithm = str(get_runtime_setting("JWT_ALGORITHM", default="HS256"))
    return pyjwt.decode(
        token,
        secret_key,
        algorithms=[algorithm],
    )
