
from contextlib import asynccontextmanager
import logging
import uuid

import asyncpg
from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from starlette.middleware.base import BaseHTTPMiddleware

from app.core.bindings import (
    get_env_from_request,
    get_runtime_setting,
    reset_worker_env,
    set_worker_env,
)
from app.core.config import settings
from app.core.database import close_database_connections, open_db_session
from app.core.logging import request_id_var, setup_logging
from app.core.rate_limit import limiter
from app.core.redis import redis_client

# ============================================================
# API ROUTERS
# ============================================================

from app.api.v1.auth import router as auth_router
from app.api.v1.users import router as users_router
from app.api.v1.categories import router as categories_router
from app.api.v1.products import router as products_router
from app.api.v1.bills import router as bills_router
from app.api.v1.vegetables import router as vegetables_router
from app.api.v1.unified_billing import router as unified_billing_router
from app.api.v1.kadan import router as kadan_router
from app.api.v1.customers import router as customers_router
from app.api.v1.reports import router as reports_router
from app.api.v1.tenants import router as tenants_router
from app.api.v1.audit_logs import router as audit_logs_router

# Internal CRYVEX Cloud
from app.api.v1.internal.cloud.router import router as cloud_internal_router

# Internal ShopFlow Voice AI catalogue
from app.api.v1.internal.voice_catalogue import router as voice_catalogue_router

# ShopFlow Voice AI transcription proxy
from app.api.v1.voice_proxy import router as voice_proxy_router


# ============================================================
# STRUCTURED LOGGING
# ============================================================

setup_logging(str(get_runtime_setting("LOG_LEVEL", default=settings.LOG_LEVEL)))


# ============================================================
# LIFECYCLE MANAGEMENT
# ============================================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Application startup and shutdown lifecycle handler.
    Cloudflare Workers are request-driven; scheduled audit cleanup is executed
    via Cloudflare Cron Triggers in `worker.py` rather than an infinite loop.
    """
    logging.info("CRYVEX SHOPFLOW API initialized and ready.")
    yield
    logging.info("Shutting down CRYVEX SHOPFLOW API: disposing cache and database resources...")
    try:
        await close_database_connections()
    except Exception as e:
        logging.error(f"Error disposing database connections: {e}")
    try:
        await redis_client.close()
    except Exception as e:
        logging.error(f"Error closing Redis client: {e}")
    logging.info("CRYVEX SHOPFLOW API shutdown complete.")


# ============================================================
# APPLICATION
# ============================================================

app = FastAPI(
    title="CRYVEX SHOPFLOW API",
    description="Backend API for CRYVEX SHOPFLOW SaaS",
    version="1.0.0",
    lifespan=lifespan,
)

app.state.limiter = limiter

app.add_exception_handler(
    RateLimitExceeded,
    _rate_limit_exceeded_handler,
)


# ============================================================
# REQUEST ID MIDDLEWARE
# ============================================================

class RequestIdMiddleware(BaseHTTPMiddleware):

    async def dispatch(self, request: Request, call_next):
        scope = getattr(request, "scope", None)
        env_token = set_worker_env(
            scope.get("env") if isinstance(scope, dict) else None
        )
        # Propagate upstream correlation ID if present, otherwise generate a new UUID
        request_id = (
            request.headers.get("X-Request-ID")
            or request.headers.get("X-Correlation-ID")
            or str(uuid.uuid4())
        )
        req_token = request_id_var.set(request_id)

        try:
            response = await call_next(request)
            response.headers["X-Request-ID"] = request_id
            return response
        finally:
            request_id_var.reset(req_token)
            reset_worker_env(env_token)


app.add_middleware(RequestIdMiddleware)


# ============================================================
# GLOBAL EXCEPTION HANDLERS
# ============================================================

@app.exception_handler(asyncpg.PostgresError)
async def postgres_exception_handler(
    request: Request,
    exc: asyncpg.PostgresError,
):

    logging.error(
        f"Database error: {type(exc).__name__}",
        exc_info=True,
    )

    return JSONResponse(
        status_code=500,
        content={
            "detail": "An internal database error occurred."
        },
    )


@app.exception_handler(Exception)
async def global_exception_handler(
    request: Request,
    exc: Exception,
):

    logging.error(
        f"Unhandled exception: {exc}",
        exc_info=True,
    )

    return JSONResponse(
        status_code=500,
        content={
            "detail": "An internal server error occurred."
        },
    )


# ============================================================
# CORS MIDDLEWARE
# ============================================================

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.get_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ============================================================
# SECURITY HEADERS MIDDLEWARE
# ============================================================

class SecurityHeadersMiddleware(BaseHTTPMiddleware):

    async def dispatch(self, request: Request, call_next):

        response = await call_next(request)

        response.headers["Strict-Transport-Security"] = (
            "max-age=31536000; includeSubDomains"
        )

        response.headers["X-Content-Type-Options"] = "nosniff"

        response.headers["X-Frame-Options"] = "DENY"

        # Content Security Policy
        # No trailing whitespace in the final header value.
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
            "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
            "img-src 'self' data: https://fastapi.tiangolo.com;"
        )

        response.headers["Referrer-Policy"] = (
            "strict-origin-when-cross-origin"
        )

        return response


app.add_middleware(SecurityHeadersMiddleware)


# ============================================================
# HEALTH CHECKS & MONITORING
# ============================================================

@app.get(
    "/health",
    tags=["Health"],
)
async def health_check():
    """Basic API health check."""
    return {
        "status": "ok",
        "service": "shopflow-api",
    }


@app.get(
    "/health/live",
    tags=["Health"],
)
async def liveness_check():
    """Liveness probe: verifies the ASGI process is running and responsive."""
    return {
        "status": "alive",
        "service": "shopflow-api",
    }


@app.get(
    "/health/ready",
    tags=["Health"],
)
async def readiness_check(request: Request):
    """
    Readiness probe: checks required database connectivity and reports
    optional cache status. A database failure returns HTTP 503.
    Redis downtime reports degraded/offline cache but maintains ready status.
    """
    env = get_env_from_request(request)
    try:
        async with open_db_session(env=env) as session:
            val = await session.fetchval("SELECT 1")
            if val != 1:
                raise RuntimeError("Unexpected database health check result")
    except Exception as exc:
        logging.error(f"Readiness check database failure: {type(exc).__name__}")
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "not_ready",
                "database": "unavailable",
                "error": "Database dependency unavailable",
            },
        )

    # Check optional Redis status
    redis_status = "disabled"
    if redis_client.is_configured():
        if redis_client.circuit_state == "OPEN":
            redis_status = "degraded (circuit breaker open)"
        else:
            is_ping = await redis_client.ping()
            redis_status = "connected" if is_ping else "unavailable"

    return {
        "status": "ready",
        "database": "connected",
        "redis": redis_status,
        "circuit_state": redis_client.circuit_state,
    }


@app.get(
    "/health/database",
    tags=["Health"],
)
async def database_health_check(request: Request):
    """Check whether the API can connect to PostgreSQL."""
    env = get_env_from_request(request)
    try:
        async with open_db_session(env=env) as session:
            value = await session.fetchval("SELECT 1")

        return {
            "status": "ok",
            "database": "connected",
            "test": value,
        }
    except Exception as exc:
        logging.error(f"Database health check failed: {type(exc).__name__}")
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "error",
                "database": "disconnected",
                "detail": "Failed to connect to PostgreSQL",
            },
        )


# ============================================================
# API ROUTER REGISTRATION
# ============================================================

# Authentication
app.include_router(
    auth_router,
    prefix="/api/v1",
)

# Users / Employees
app.include_router(
    users_router,
    prefix="/api/v1",
)

# Categories
app.include_router(
    categories_router,
    prefix="/api/v1",
)

# Products
app.include_router(
    products_router,
    prefix="/api/v1",
)

# Billing
app.include_router(
    bills_router,
    prefix="/api/v1",
)

# Weight-based vegetables
app.include_router(
    vegetables_router,
    prefix="/api/v1",
)

# Unified Billing (Packaged + Loose-weight products in ONE bill)
app.include_router(
    unified_billing_router,
    prefix="/api/v1",
)

# Kadan
app.include_router(
    kadan_router,
    prefix="/api/v1",
)

# Customers
app.include_router(
    customers_router,
    prefix="/api/v1",
)

# Reports
app.include_router(
    reports_router,
    prefix="/api/v1",
)

# Tenants
app.include_router(
    tenants_router,
    prefix="/api/v1",
)

# Audit Logs
app.include_router(
    audit_logs_router,
    prefix="/api/v1",
)


# ============================================================
# INTERNAL CRYVEX CLOUD
# ============================================================

app.include_router(
    cloud_internal_router,
    prefix="/api/v1/internal/cloud",
)


# ============================================================
# SHOPFLOW VOICE BILLING PROXY
# Authenticated user -> Voice AI
# No direct billing or stock mutations
# ============================================================

app.include_router(
    voice_proxy_router,
    prefix="/api/v1",
)


# ============================================================
# INTERNAL SHOPFLOW VOICE AI
# READ-ONLY CATALOGUE ACCESS
# ============================================================

app.include_router(
    voice_catalogue_router,
    prefix="/internal/api/v1",
)
