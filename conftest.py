"""
conftest.py
===========
Root test configuration for CRYVEX SHOPFLOW backend.

CRITICAL: Redis must be disabled during the unit test session.
The sandbox has no outbound network access — any attempt to connect to
Upstash Redis (even with asyncio.wait_for) blocks indefinitely because
the kernel-level TCP SYN packet is dropped by the firewall before the
asyncio event loop ever gets control back.

This conftest patches the GLOBAL redis_client singleton's is_configured()
to return False at session scope. Individual tests in test_redis_fallback.py
that want to simulate Redis being available create their own LOCAL
ResilientRedisClient() instances and patch those instances independently,
so they are unaffected by this session-scoped guard.
"""

import os
import pytest
from unittest.mock import patch, MagicMock

# ---------------------------------------------------------------------------
# Ensure required env vars are set before any app import
# ---------------------------------------------------------------------------
if os.getenv("TEST_DATABASE_URL"):
    os.environ["DATABASE_URL"] = os.getenv("TEST_DATABASE_URL")
else:
    os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://fake:fake@localhost/fake")
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-unit-tests-only")


# ---------------------------------------------------------------------------
# Session-scoped autouse patch: global redis_client singleton → no-op
# Tests that need a live (mocked) client create local instances and patch them.
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True, scope="session")
def disable_global_redis_client():
    """
    Disable live Redis connections on the global redis_client singleton
    for the unit test session unless TEST_LIVE_REDIS=1 is explicitly requested.

    - Protects sandboxed CI environments from network timeout hangs.
    - Allows live integration tests when TEST_LIVE_REDIS=1.
    """
    if os.getenv("TEST_LIVE_REDIS") == "1":
        yield
        return

    import app.core.redis as redis_module
    with patch.object(redis_module.redis_client, "is_configured", return_value=False):
        yield
