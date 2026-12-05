"""
app/core/rate_limit.py
======================
Rate limiting architecture supporting:
1. Distributed TCP Redis storage via SlowAPI (when REDIS_URL or UPSTASH_REDIS_TCP_URL is provided).
2. Resilient per-process in-memory SlowAPI fallback (when only REST credentials are provided).
3. Distributed atomic REST-compatible rate limiter using Upstash Redis REST API.

Explicit Security Invariant:
- Security-sensitive endpoints (login, register) must NEVER become unlimited.
- If Redis is down, slowapi fails closed to in-memory security limits.
"""

import asyncio
import hashlib
import logging
import os
import time
from typing import Optional
from fastapi import HTTPException, Request, status
from slowapi import Limiter
from slowapi.util import get_remote_address

from app.core.config import settings
from app.core.redis import redis_client

logger = logging.getLogger("shopflow.rate_limit")


def hash_rate_limit_identifier(identifier: Optional[str], prefix: str = "login_acct") -> str:
    """
    Hash user-supplied identifier (such as email, username, or phone) using SHA-256
    to prevent leaking PII into Redis keys, monitoring logs, or telemetry.
    Format: {prefix}:{sha256_hex}
    """
    cleaned = (identifier or "").strip().lower()
    hashed = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
    return f"{prefix}:{hashed}"


def get_safe_client_ip(request: Request) -> str:
    """
    Safely extract the real client IP address.
    - When executing inside Cloudflare Workers (`request.scope["env"]` present),
      `CF-Connecting-IP` is set by Cloudflare's edge and cannot be spoofed.
    - Otherwise, does not blindly trust arbitrary X-Forwarded-For headers;
      only inspects forwarding headers if the immediate connection is from a configured trusted proxy.
    """
    scope = getattr(request, "scope", None)
    if isinstance(scope, dict) and scope.get("env") is not None:
        cf_ip = request.headers.get("CF-Connecting-IP")
        if cf_ip and cf_ip.strip():
            return cf_ip.strip()

    direct_ip = request.client.host if request.client else "127.0.0.1"
    trusted_proxies = getattr(settings, "get_trusted_proxies", {"127.0.0.1", "::1"})

    if direct_ip in trusted_proxies:
        forwarded_for = request.headers.get("X-Forwarded-For")
        if forwarded_for:
            ips = [ip.strip() for ip in forwarded_for.split(",") if ip.strip()]
            if ips:
                return ips[0]
        real_ip = request.headers.get("X-Real-IP")
        if real_ip:
            return real_ip.strip()

    return direct_ip


# -------------------------------------------------------------
# 1. SLOWAPI STORAGE CONFIGURATION
# -------------------------------------------------------------
# SlowAPI connects to TCP/TLS Redis if a URL is provided.
# If only REST credentials are provided, it operates in per-process memory mode
# while distributed enforcement is handled atomically via check_distributed_rate_limit.

storage_uri = os.getenv("REDIS_URL") or os.getenv("UPSTASH_REDIS_TCP_URL")

try:
    if storage_uri:
        limiter = Limiter(
            key_func=get_safe_client_ip,
            storage_uri=storage_uri,
            in_memory_fallback_enabled=True,
            swallow_errors=True,
            key_prefix="shopflow:rl:",
        )
        logger.info(
            f"Configured distributed rate limiter with TCP storage: "
            f"{storage_uri.split('@')[-1] if '@' in storage_uri else 'redis'}"
        )
    else:
        limiter = Limiter(
            key_func=get_safe_client_ip,
            in_memory_fallback_enabled=True,
            swallow_errors=True,
            key_prefix="shopflow:rl:",
        )
        logger.info(
            "Configured per-process in-memory rate limiter with resilient fallback "
            "(REST credentials active; TCP Redis URL not set)."
        )
except Exception as e:
    logger.warning(f"Error configuring Redis rate limiter storage, falling back to memory: {e}")
    limiter = Limiter(key_func=get_safe_client_ip)


# -------------------------------------------------------------
# 2. REST-COMPATIBLE ATOMIC DISTRIBUTED RATE LIMITER
# -------------------------------------------------------------

_local_memory_windows: dict[str, list[float]] = {}

LUA_ATOMIC_INCR_EXPIRE = """
local current = redis.call('INCR', KEYS[1])
if tonumber(current) == 1 then
    redis.call('EXPIRE', KEYS[1], tonumber(ARGV[1]))
end
return current
"""


async def check_distributed_rate_limit(
    key: str,
    max_requests: int,
    window_seconds: int,
    timeout_seconds: float = 1.0,
) -> bool:
    """
    Check if a rate limit is exceeded. Returns True if allowed, False if exceeded.
    Uses atomic Lua script on Redis client if available; falls back safely to
    a local sliding window if Redis is offline or times out.
    """
    # 1. Try atomic Redis check if client is operational with bounded timeout
    if redis_client._can_attempt_redis():
        client = redis_client._get_client()
        if client is not None:
            redis_key = f"shopflow:rl:dist:{key}"
            try:
                if hasattr(client, "eval"):
                    eval_coro = client.eval(
                        LUA_ATOMIC_INCR_EXPIRE,
                        keys=[redis_key],
                        args=[window_seconds],
                    )
                    current = await asyncio.wait_for(eval_coro, timeout=timeout_seconds)
                    redis_client._record_success()
                    return int(current) <= max_requests
                elif hasattr(client, "incr"):
                    # Pipeline or sequential fallback
                    incr_coro = client.incr(redis_key)
                    current = await asyncio.wait_for(incr_coro, timeout=timeout_seconds)
                    if current == 1:
                        expire_coro = client.expire(redis_key, window_seconds)
                        await asyncio.wait_for(expire_coro, timeout=timeout_seconds)
                    redis_client._record_success()
                    return current <= max_requests
            except Exception as exc:
                redis_client._record_failure(exc)

    # 2. Resilient local in-memory sliding window fallback
    now = time.monotonic()
    timestamps = _local_memory_windows.get(key, [])
    # Filter out entries outside the window
    valid_timestamps = [t for t in timestamps if now - t < window_seconds]
    if len(valid_timestamps) >= max_requests:
        _local_memory_windows[key] = valid_timestamps
        return False

    valid_timestamps.append(now)
    _local_memory_windows[key] = valid_timestamps

    # Prune stale memory entries periodically
    if len(_local_memory_windows) > 2000:
        stale_keys = [
            k for k, ts in _local_memory_windows.items()
            if not ts or now - ts[-1] > window_seconds * 2
        ]
        for sk in stale_keys:
            del _local_memory_windows[sk]

    return True


async def enforce_distributed_rate_limit(
    key: str,
    max_requests: int,
    window_seconds: int,
    error_detail: str = "Rate limit exceeded. Please try again later.",
) -> None:
    """
    Convenience helper that checks rate limit and raises HTTP 429 if exceeded.
    Includes standard Retry-After header.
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
            headers={"Retry-After": str(window_seconds)},
        )
