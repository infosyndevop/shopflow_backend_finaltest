
"""
app/core/rate_limit.py
======================

Rate limiting architecture supporting:
1. SlowAPI on conventional Python servers.
2. Cloudflare Workers-compatible operation without thread-based storage.
3. Distributed atomic rate limiting through Upstash Redis REST API.
4. Local sliding-window fallback when Redis is unavailable.

IMPORTANT:
- SlowAPI's in-memory storage starts background threads.
- Cloudflare Workers does not support starting Python background threads.
- Therefore, SlowAPI is not initialized inside Cloudflare Workers.
- Endpoints requiring protection on Workers must use
  enforce_distributed_rate_limit().
"""

import asyncio
import hashlib
import logging
import os
import sys
import time
from functools import wraps
from typing import Optional

from fastapi import HTTPException, Request, status

from app.core.config import settings
from app.core.redis import redis_client

logger = logging.getLogger("shopflow.rate_limit")


# -------------------------------------------------------------
# 1. RUNTIME DETECTION
# -------------------------------------------------------------

def is_cloudflare_workers() -> bool:
    """
    Detect the Pyodide-based Python runtime used by Cloudflare Workers.
    """
    return (
        sys.platform == "emscripten"
        or "pyodide" in sys.modules
        or os.getenv("CLOUDFLARE_WORKERS", "").lower() == "true"
    )


IS_CLOUDFLARE_WORKERS = is_cloudflare_workers()


# -------------------------------------------------------------
# 2. IDENTIFIER HASHING
# -------------------------------------------------------------

def hash_rate_limit_identifier(
    identifier: Optional[str],
    prefix: str = "login_acct",
) -> str:
    """
    Hash user-supplied identifiers to avoid storing PII in Redis keys.
    """
    cleaned = (identifier or "").strip().lower()
    hashed = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()

    return f"{prefix}:{hashed}"


# -------------------------------------------------------------
# 3. SAFE CLIENT IP EXTRACTION
# -------------------------------------------------------------

def get_safe_client_ip(request: Request) -> str:
    """
    Extract the client IP address.

    Cloudflare Workers:
        Prefer CF-Connecting-IP.

    Conventional servers:
        Trust forwarding headers only when the direct client
        is in the configured trusted proxy list.
    """

    scope = getattr(request, "scope", None)

    if isinstance(scope, dict) and scope.get("env") is not None:
        cf_ip = request.headers.get("CF-Connecting-IP")

        if cf_ip and cf_ip.strip():
            return cf_ip.strip()

    direct_ip = (
        request.client.host
        if request.client
        else "127.0.0.1"
    )

    trusted_proxies = getattr(
        settings,
        "get_trusted_proxies",
        {"127.0.0.1", "::1"},
    )

    if direct_ip in trusted_proxies:
        forwarded_for = request.headers.get("X-Forwarded-For")

        if forwarded_for:
            ips = [
                ip.strip()
                for ip in forwarded_for.split(",")
                if ip.strip()
            ]

            if ips:
                return ips[0]

        real_ip = request.headers.get("X-Real-IP")

        if real_ip:
            return real_ip.strip()

    return direct_ip


# -------------------------------------------------------------
# 4. CLOUDFLARE-COMPATIBLE SLOWAPI PLACEHOLDER
# -------------------------------------------------------------

class WorkersLimiter:
    """
    Lightweight replacement for SlowAPI's Limiter on Cloudflare Workers.

    It intentionally does not create SlowAPI storage or background threads.

    IMPORTANT:
    Decorators using this object do not enforce rate limits.
    Protected endpoints must explicitly call
    enforce_distributed_rate_limit().
    """

    enabled = False

    def __init__(self, key_func):
        self.key_func = key_func

    def limit(self, *args, **kwargs):
        """
        Compatible decorator interface for @limiter.limit(...).
        """
        def decorator(func):
            return func

        return decorator

    def shared_limit(self, *args, **kwargs):
        """
        Compatible decorator interface for @limiter.shared_limit(...).
        """
        def decorator(func):
            return func

        return decorator

    def exempt(self, func=None):
        """
        Compatible decorator interface for @limiter.exempt.
        """
        if func is None:
            def decorator(target):
                return target
            return decorator

        return func

    def reset(self):
        """
        No-op compatibility method.
        """
        return None


# -------------------------------------------------------------
# 5. SLOWAPI CONFIGURATION
# -------------------------------------------------------------

storage_uri = (
    os.getenv("REDIS_URL")
    or os.getenv("UPSTASH_REDIS_TCP_URL")
)

if IS_CLOUDFLARE_WORKERS:

    # Never initialize SlowAPI storage inside Cloudflare Workers.
    # Its default memory storage attempts to start a background thread.

    limiter = WorkersLimiter(
        key_func=get_safe_client_ip
    )

    logger.info(
        "Cloudflare Workers detected. "
        "SlowAPI thread-based storage disabled. "
        "Use distributed rate-limit helpers for protected endpoints."
    )

else:

    # Conventional Python deployment.
    # SlowAPI can use TCP Redis or its normal in-memory storage.

    try:
        from slowapi import Limiter

        if storage_uri:
            limiter = Limiter(
                key_func=get_safe_client_ip,
                storage_uri=storage_uri,
                in_memory_fallback_enabled=True,
                swallow_errors=True,
                key_prefix="shopflow:rl:",
            )

            logger.info(
                "Configured SlowAPI with TCP Redis storage."
            )

        else:
            limiter = Limiter(
                key_func=get_safe_client_ip,
                in_memory_fallback_enabled=True,
                swallow_errors=True,
                key_prefix="shopflow:rl:",
            )

            logger.info(
                "Configured SlowAPI with in-memory storage."
            )

    except Exception as exc:
        logger.exception(
            "Failed to initialize SlowAPI limiter: %s",
            exc,
        )

        # Do not silently create another thread-based storage backend.
        # Use the lightweight decorator replacement instead.
        limiter = WorkersLimiter(
            key_func=get_safe_client_ip
        )


# -------------------------------------------------------------
# 6. LOCAL SLIDING-WINDOW STORAGE
# -------------------------------------------------------------

_local_memory_windows: dict[str, list[float]] = {}

LUA_ATOMIC_INCR_EXPIRE = """
local current = redis.call('INCR', KEYS[1])

if tonumber(current) == 1 then
    redis.call('EXPIRE', KEYS[1], tonumber(ARGV[1]))
end

return current
"""


# -------------------------------------------------------------
# 7. DISTRIBUTED RATE-LIMIT CHECK
# -------------------------------------------------------------

async def check_distributed_rate_limit(
    key: str,
    max_requests: int,
    window_seconds: int,
    timeout_seconds: float = 1.0,
) -> bool:
    """
    Check whether a request is allowed.

    Returns:
        True  = request allowed
        False = rate limit exceeded

    First attempts atomic Redis enforcement.
    Falls back to a local sliding window if Redis is unavailable.
    """

    if max_requests <= 0 or window_seconds <= 0:
        logger.error(
            "Invalid rate-limit configuration: "
            "max_requests=%s, window_seconds=%s",
            max_requests,
            window_seconds,
        )
        return False

    # 1. Attempt distributed Redis enforcement.

    try:
        if redis_client._can_attempt_redis():

            client = redis_client._get_client()

            if client is not None:

                redis_key = f"shopflow:rl:dist:{key}"

                if hasattr(client, "eval"):

                    eval_result = client.eval(
                        LUA_ATOMIC_INCR_EXPIRE,
                        keys=[redis_key],
                        args=[window_seconds],
                    )

                    current = await asyncio.wait_for(
                        eval_result,
                        timeout=timeout_seconds,
                    )

                    redis_client._record_success()

                    return int(current) <= max_requests

                elif hasattr(client, "incr"):

                    incr_result = client.incr(redis_key)

                    current = await asyncio.wait_for(
                        incr_result,
                        timeout=timeout_seconds,
                    )

                    if int(current) == 1:

                        expire_result = client.expire(
                            redis_key,
                            window_seconds,
                        )

                        await asyncio.wait_for(
                            expire_result,
                            timeout=timeout_seconds,
                        )

                    redis_client._record_success()

                    return int(current) <= max_requests

    except Exception as exc:

        logger.warning(
            "Distributed rate-limit Redis check failed: %s",
            type(exc).__name__,
        )

        try:
            redis_client._record_failure(exc)
        except Exception:
            logger.exception(
                "Could not update Redis failure state."
            )

    # 2. Local sliding-window fallback.

    now = time.monotonic()

    timestamps = _local_memory_windows.get(key, [])

    valid_timestamps = [
        timestamp
        for timestamp in timestamps
        if now - timestamp < window_seconds
    ]

    if len(valid_timestamps) >= max_requests:

        _local_memory_windows[key] = valid_timestamps

        return False

    valid_timestamps.append(now)

    _local_memory_windows[key] = valid_timestamps

    # 3. Periodically remove stale keys.

    if len(_local_memory_windows) > 2000:

        stale_keys = [
            stored_key
            for stored_key, stored_timestamps
            in _local_memory_windows.items()
            if (
                not stored_timestamps
                or now - stored_timestamps[-1] > window_seconds * 2
            )
        ]

        for stale_key in stale_keys:
            _local_memory_windows.pop(stale_key, None)

    return True


# -------------------------------------------------------------
# 8. ENFORCE RATE LIMIT
# -------------------------------------------------------------

async def enforce_distributed_rate_limit(
    key: str,
    max_requests: int,
    window_seconds: int,
    error_detail: str = (
        "Rate limit exceeded. Please try again later."
    ),
) -> None:
    """
    Enforce distributed rate limiting.

    Raises HTTP 429 when the configured limit is exceeded.
    """

    allowed = await check_distributed_rate_limit(
        key=key,
        max_requests=max_requests,
        window_seconds=window_seconds,
    )

    if not allowed:

        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=error_detail,
            headers={
                "Retry-After": str(window_seconds)
            },
        )
