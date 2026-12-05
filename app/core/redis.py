"""
app/core/redis.py
=================
Resilient Upstash Redis integration with Circuit Breaker, automatic fallback,
and multi-tenant key isolation for CRYVEX SHOPFLOW.

Design Principles:
1. OPTIONAL: Redis is never required for application startup or billing operations.
2. FAIL-SAFE: If Redis is unavailable, credentials invalid, or network times out,
   the application transparently falls back to PostgreSQL without error or blocking.
3. RECOVERY: Automatic recovery when Redis becomes reachable again via circuit breaker.
4. CONCURRENCY-SAFE: Thread-safe and task-safe circuit breaker preventing stampedes
   during HALF_OPEN probe states.
5. TENANT ISOLATION: Every key is strictly prefixed with tenant_id.
6. FINANCIAL SAFETY: Financial and inventory transactions NEVER use cached data as authority.
"""

import asyncio
import json
import logging
import time
from typing import Any, Optional
from uuid import UUID

from app.core.bindings import get_runtime_bool, get_runtime_float, get_runtime_int, get_runtime_setting
from app.core.config import settings

logger = logging.getLogger("shopflow.redis")


class CircuitState:
    CLOSED = "CLOSED"        # Normal: traffic flows to Redis
    OPEN = "OPEN"            # Tripped: Redis calls bypassed immediately
    HALF_OPEN = "HALF_OPEN"  # Probing: testing single call to see if Redis recovered


class ResilientRedisClient:
    """
    Resilient Redis client wrapper with circuit breaker and fallback.
    Supports Upstash Redis REST API asynchronously.
    """

    def __init__(self):
        self._client: Optional[Any] = None
        self._client_creds: Optional[tuple[str, str]] = None
        self._initialized = False
        self._init_failed = False

        # Circuit Breaker state
        self._circuit_state = CircuitState.CLOSED
        self._failure_count = 0
        self._last_failure_time = 0.0
        self._consecutive_success_count = 0
        self._half_open_in_flight = False

        # Circuit breaker tuning
        self._failure_threshold = 3            # Trip after 3 consecutive failures
        self._recovery_timeout = 15.0          # Retry after 15 seconds in OPEN state
        self._half_open_success_threshold = 2  # Close circuit after 2 successful probes

    def is_configured(self) -> bool:
        """Check if Redis is enabled and valid credentials are provided."""
        enabled = get_runtime_bool("REDIS_ENABLED", default=True)
        url = get_runtime_setting("UPSTASH_REDIS_REST_URL")
        token = get_runtime_setting("UPSTASH_REDIS_REST_TOKEN")
        return bool(
            enabled
            and url
            and str(url).strip()
            and token
            and str(token).strip()
        )

    def _get_client(self):
        """Lazily initialize the Upstash Redis async client."""
        if not self.is_configured():
            return None

        url = str(get_runtime_setting("UPSTASH_REDIS_REST_URL")).strip()
        token = str(get_runtime_setting("UPSTASH_REDIS_REST_TOKEN")).strip()
        creds = (url, token)

        if self._client is not None and self._client_creds != creds:
            self._client = None
            self._initialized = False
            self._init_failed = False

        if self._client is None and not self._init_failed:
            try:
                from upstash_redis.asyncio import Redis
                self._client = Redis(
                    url=url,
                    token=token,
                    rest_retries=1,
                    rest_retry_interval=0.5,
                )
                self._client_creds = creds
                self._initialized = True
                logger.info("Initialized Upstash Redis client")
            except Exception as e:
                self._init_failed = True
                logger.warning(f"Failed to initialize Upstash Redis client: {e}")
                self._client = None
        return self._client

    def _can_attempt_redis(self) -> bool:
        """
        Evaluate circuit breaker to decide whether to attempt Redis call.
        Enforces single-probe execution during HALF_OPEN to prevent stampedes.
        """
        if not self.is_configured():
            return False

        now = time.monotonic()
        if self._circuit_state == CircuitState.OPEN:
            if (now - self._last_failure_time) > self._recovery_timeout:
                if not self._half_open_in_flight:
                    self._circuit_state = CircuitState.HALF_OPEN
                    self._half_open_in_flight = True
                    logger.info("Redis circuit breaker entering HALF_OPEN probe state")
                    return True
                return False
            return False

        if self._circuit_state == CircuitState.HALF_OPEN:
            if not self._half_open_in_flight:
                self._half_open_in_flight = True
                return True
            return False

        return True

    def _record_success(self):
        """Record successful Redis operation and recover circuit breaker if probing."""
        self._failure_count = 0
        self._half_open_in_flight = False

        if self._circuit_state == CircuitState.HALF_OPEN:
            self._consecutive_success_count += 1
            if self._consecutive_success_count >= self._half_open_success_threshold:
                logger.info("Redis circuit breaker recovered to CLOSED state")
                self._circuit_state = CircuitState.CLOSED
                self._consecutive_success_count = 0

    def _record_failure(self, error: Exception):
        """Record failed Redis operation and trip circuit breaker if threshold reached."""
        self._last_failure_time = time.monotonic()
        self._failure_count += 1
        self._half_open_in_flight = False

        logger.warning(
            f"Redis operation error ({self._failure_count}/{self._failure_threshold}): {type(error).__name__}: {error}"
        )

        if self._circuit_state in (CircuitState.CLOSED, CircuitState.HALF_OPEN):
            if self._failure_count >= self._failure_threshold or self._circuit_state == CircuitState.HALF_OPEN:
                logger.error(
                    f"Redis circuit breaker TRIPPED to OPEN state for {self._recovery_timeout}s. "
                    "All operations will bypass Redis and query PostgreSQL directly."
                )
                self._circuit_state = CircuitState.OPEN
                self._consecutive_success_count = 0

    async def get(self, key: str) -> Optional[str]:
        """
        Safely fetch a value by key. Returns None on cache miss, failure, or outage.
        """
        if not self._can_attempt_redis():
            return None

        client = self._get_client()
        if client is None:
            return None

        get_timeout = getattr(settings, "REDIS_GET_TIMEOUT", settings.REDIS_OPERATION_TIMEOUT)
        coro = client.get(key)
        try:
            val = await asyncio.wait_for(
                coro,
                timeout=get_timeout,
            )
            self._record_success()
            return val
        except Exception as exc:
            if hasattr(coro, "close"):
                try:
                    coro.close()
                except Exception:
                    pass
            self._record_failure(exc)
            return None

    async def set(
        self,
        key: str,
        value: str,
        ex: Optional[int] = None,
    ) -> bool:
        """
        Safely set a key-value pair with TTL. Returns False on failure without raising.
        """
        if not self._can_attempt_redis():
            return False

        client = self._get_client()
        if client is None:
            return False

        ttl = ex if ex is not None else settings.REDIS_DEFAULT_TTL
        set_timeout = getattr(settings, "REDIS_SET_TIMEOUT", settings.REDIS_OPERATION_TIMEOUT)
        coro = client.set(key, value, ex=ttl)
        try:
            await asyncio.wait_for(
                coro,
                timeout=set_timeout,
            )
            self._record_success()
            return True
        except Exception as exc:
            if hasattr(coro, "close"):
                try:
                    coro.close()
                except Exception:
                    pass
            self._record_failure(exc)
            return False

    async def delete(self, *keys: str) -> bool:
        """
        Safely delete one or more keys. Returns False on failure without raising.
        """
        if not keys or not self._can_attempt_redis():
            return False

        client = self._get_client()
        if client is None:
            return False

        del_timeout = getattr(settings, "REDIS_DELETE_TIMEOUT", settings.REDIS_OPERATION_TIMEOUT)
        coro = client.delete(*keys)
        try:
            await asyncio.wait_for(
                coro,
                timeout=del_timeout,
            )
            self._record_success()
            return True
        except Exception as exc:
            if hasattr(coro, "close"):
                try:
                    coro.close()
                except Exception:
                    pass
            self._record_failure(exc)
            return False

    async def ping(self) -> bool:
        """Check Redis connectivity."""
        if not self.is_configured():
            return False

        client = self._get_client()
        if client is None:
            return False

        health_timeout = getattr(settings, "REDIS_HEALTH_TIMEOUT", settings.REDIS_CONNECT_TIMEOUT)
        coro = client.ping()
        try:
            res = await asyncio.wait_for(
                coro,
                timeout=health_timeout,
            )
            return bool(res)
        except Exception:
            if hasattr(coro, "close"):
                try:
                    coro.close()
                except Exception:
                    pass
            return False

    async def close(self):
        """Gracefully close Redis client resources."""
        if self._client is not None:
            try:
                if hasattr(self._client, "close"):
                    await self._client.close()
            except Exception as e:
                logger.debug(f"Error closing Redis client: {e}")
            finally:
                self._client = None
                self._initialized = False
                self._init_failed = False

    @property
    def circuit_state(self) -> str:
        return self._circuit_state


# Global singleton instance
redis_client = ResilientRedisClient()


# ============================================================
# TENANT CACHE KEY UTILITIES
# ============================================================

def make_tenant_key(tenant_id: UUID | str, namespace: str, *subkeys: Any) -> str:
    """
    Construct a strict tenant-isolated Redis cache key.
    Format: shopflow:v1:tenant:{tenant_id}:{namespace}:{subkey_1}:{subkey_2}...
    """
    clean_subkeys = [str(k).strip() for k in subkeys if k is not None and str(k).strip()]
    suffix = f":{':'.join(clean_subkeys)}" if clean_subkeys else ""
    return f"shopflow:v1:tenant:{str(tenant_id)}:{namespace}{suffix}"
