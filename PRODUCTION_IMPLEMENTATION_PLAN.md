# CRYVEX SHOPFLOW: Production Hardening and Performance Implementation Plan

## 1. Executive Summary & Architecture Overview

CRYVEX SHOPFLOW is a multi-tenant retail and textile shop billing SaaS application built with FastAPI, SQLAlchemy (asyncio with asyncpg), PostgreSQL, and an optional Upstash Redis caching layer.

This implementation plan outlines the engineering roadmap to harden, optimize, secure, and production-proof the backend while maintaining 100% backward compatibility with the existing React frontend integration and all API contracts.

### Baseline Status:
- Test Suite Baseline: **359 passed, 1 skipped** (verified via `pytest`).
- Total Registered API Endpoints: **104 routes**.
- Database: PostgreSQL (hard connection limit = 20).
- Cache: Upstash Redis REST (optional performance acceleration layer; PostgreSQL remains authoritative).

---

## 2. Backend Comparison: Old Backend (`a306333`) vs Current Working Backend (`HEAD`)

A comprehensive git diff and route analysis between commit `a306333` ("initial checkpoint before audit and optimization") and current `HEAD` identified **24 changed/added files** and **0 deleted files**.

### 2.1 Changed Source Files
- **API Routers**:
  - `app/api/v1/bills.py` (Added optional `Idempotency-Key` / `X-Idempotency-Key` headers, date-summary cache check, invalidation hooks).
  - `app/api/v1/categories.py` (Added category invalidation hook).
  - `app/api/v1/customers.py` (Added customer invalidation hook).
  - `app/api/v1/products.py` (Added read-through caching for products, search, stock, barcode, variant, detail; invalidation hooks).
  - `app/api/v1/reports.py` (Added caching for monthly, weekly, most-sold reports).
- **Core Infrastructure**:
  - `app/core/config.py` (Added pool configuration and Redis settings).
  - `app/core/database.py` (Configured pool parameters and disposal hook).
  - `app/core/dependencies.py` (Consolidated user, tenant, role lookups into single SQL query with join).
  - `app/core/rate_limit.py` (Configured Redis TCP storage fallback to memory).
  - `app/core/security.py` (Added `async_hash_password` and `async_verify_password` executing Argon2 in threadpool).
  - `app/main.py` (Added `/health/live`, `/health/ready`, Request ID header propagation, graceful lifespan).
- **Repositories & Services**:
  - `app/repositories/bill_repository.py` (Enforced deterministic `ORDER BY id ASC` locking; batch cancellation queries; flush controls).
  - `app/repositories/audit_repository.py` (Added flush controls to prevent premature flushes).
  - `app/services/audit_service.py` (Added batching support).
  - `app/services/auth_service.py` (Switched to async password verification to avoid event loop starvation).
  - `app/services/billing_service.py` (Batched variant/loose-item cancellation lookups; deterministic locking).
- **Added Files**:
  - `app/core/cache.py` (High-level cache service with tenant key formatting).
  - `app/core/redis.py` (Resilient Upstash Redis client with circuit breaker).
  - `conftest.py` (Pytest async fixtures).
  - `migrations/versions/e8a9b0c1d2e3_add_production_performance_indexes.py` (Alembic migration for GIN trigram and composite indexes).
  - `scripts/benchmark.py` (Benchmarking script).
  - `tests/test_billing_hardening.py` (Tests for variant locks, cancellation batching, idempotency).
  - `tests/test_production_reliability.py` (Tests for auth query consolidation, health probes, CORS).
  - `tests/test_redis_fallback.py` (Tests for Redis circuit breaker, timeouts, offline fallbacks).

### 2.2 Route & Schema Compatibility Audit
All 104 endpoints in the application retain their exact HTTP methods, URL paths, query parameters, path parameters, request bodies, and response structures:
- `POST /api/v1/bills`: Preserved exact request schema (`BillCreate`) and response schema (`BillCreateResponse`). The idempotency headers (`Idempotency-Key` and `X-Idempotency-Key`) are completely optional with `default=None`.
- `GET /health` and `GET /health/database`: Preserved exact backward-compatible JSON structures; added `/health/live` and `/health/ready` for Kubernetes/container orchestration.
- Zero breaking changes to existing endpoints or schemas.

### 2.3 Dependency Analysis
- Current `requirements.txt` includes:
  `fastapi`, `uvicorn`, `sqlalchemy[asyncio]`, `asyncpg`, `alembic`, `pydantic-settings`, `python-jose[cryptography]`, `argon2-cffi`, `pytest`, `httpx`, `slowapi`, `email-validator`.
- **CRITICAL GAP**: `upstash-redis` is imported in `app/core/redis.py` (`from upstash_redis.asyncio import Redis`), but is **missing from requirements.txt**. It must be explicitly pinned (e.g. `upstash-redis>=1.7.0,<2.0.0`).

---

## 3. Existing Strengths

1. **Clean Multi-Tenant Scoping**: All queries explicitly filter by `tenant_id` extracted securely from verified JWT tokens.
2. **Robust Money Calculation**: Financial computations use `Decimal` with `ROUND_HALF_UP` and 2 decimal places, preventing floating-point drift.
3. **Pessimistic Locking**: `with_for_update()` is correctly used on inventory variants and accounts to prevent overselling.
4. **Deterministic Lock Ordering**: Variants are locked in sorted ID order (`ORDER BY id ASC`), preventing distributed deadlocks.
5. **Fail-Safe Design Intent**: The architecture explicitly positions Redis as an optional accelerator, with PostgreSQL as the sole source of truth.
6. **Threadpool Password Hashing**: Argon2 CPU-heavy computation is offloaded from the asyncio event loop.

---

## 4. Critical Bugs & Deficiencies Identified

| Severity | Category | Description | Impact |
| :--- | :--- | :--- | :--- |
| **CRITICAL** | **Database** | Database pool settings (`DATABASE_POOL_SIZE=15`, `MAX_OVERFLOW=10`) allow 25 connections per worker. On PostgreSQL with max 20 connections, this causes immediate pool exhaustion and server crashes under moderate load. | Production downtime / connection rejection |
| **CRITICAL** | **Billing / Concurrency** | Idempotency relies on Redis and an in-memory dictionary (`_in_memory_idempotency`). In-memory dictionary is process-local and lost on crash. Concurrent duplicate requests to multiple workers bypass cache and create duplicate bills, double-deducting stock and double-charging Kadan accounts. | Financial discrepancy / stock corruption |
| **HIGH** | **Redis / Circuit Breaker** | Circuit breaker state transitions (`HALF_OPEN`) lack concurrency controls. When recovery timeout elapses, multiple concurrent requests simultaneously enter `HALF_OPEN` and flood Redis. | Stampede on recovered Redis / repeated tripping |
| **HIGH** | **Cache Invalidation** | Naming mismatch: `products.py` caches `products:low-stock` (hyphen), but `cache.py` invalidates `products:low_stock` (underscore). Low-stock cache is never invalidated on stock changes. | Stale low-stock alerts served to shop owners |
| **HIGH** | **Cache Invalidation** | Cache invalidation is incomplete: customer details are never invalidated on bill creation/cancellation; parameterized reports (monthly, weekly, date-summary) are never invalidated. | Stale customer credit balance and stale financial reports |
| **MEDIUM** | **Rate Limiting** | SlowAPI expects Redis TCP connection (`REDIS_URL` or `UPSTASH_REDIS_TCP_URL`). Upstash REST credentials cannot be passed into SlowAPI's TCP storage. If no TCP URL is provided, SlowAPI falls back to memory without persistent cluster-wide tracking. | Inconsistent rate limiting across multiple workers |
| **MEDIUM** | **Performance** | Searches and report queries create high CPU load on PostgreSQL without proper composite and trigram indexes. | High query latency at scale |

---

## 5. Detailed Implementation Phases

### Phase 2: Database Connection Limit & Pool Hardening
- **Target Configuration**:
  - `DATABASE_POOL_SIZE = 5`
  - `DATABASE_MAX_OVERFLOW = 2`
  - `DATABASE_POOL_TIMEOUT = 15`
  - `DATABASE_POOL_RECYCLE = 1800`
  - `DATABASE_POOL_PRE_PING = True`
- **Budget**:
  - Application worker max connections = 5 + 2 = **7 connections**.
  - Total application connections across workers <= **14 connections**.
  - Reserved connections for migrations, admin, monitoring, background tasks >= **6 connections**.
  - Total PostgreSQL connections <= **20** (hard cap).
- **Implementation**:
  - Expose and validate pool parameters in `app/core/config.py` using Pydantic validators.
  - Reject configurations where `POOL_SIZE + MAX_OVERFLOW > 14`.
  - Ensure `engine.dispose()` is executed cleanly in `app/main.py` lifespan shutdown.
  - Verify all sessions in `get_db()` close and rollback on exception.

### Phase 3: Upstash Redis Async REST Integration & Thread-Safe Circuit Breaker
- **Dependencies**:
  - Pin `upstash-redis>=1.7.0,<2.0.0` in `requirements.txt`.
- **Circuit Breaker State Machine**:
  - States: `CLOSED` -> `OPEN` -> `HALF_OPEN` -> `CLOSED`.
  - Use `asyncio.Lock` to guarantee atomic state transitions.
  - Introduce an explicit `_half_open_in_flight` flag so only **one single probe request** is permitted during `HALF_OPEN`. Other concurrent requests immediately bypass to PostgreSQL.
  - Configurable failure threshold (default: 3) and recovery timeout (default: 15s).
  - Resolve coroutine unawaited warnings by ensuring proper task lifecycle handling.
  - Fail cleanly if credentials are missing (`UPSTASH_REDIS_REST_URL` / `UPSTASH_REDIS_REST_TOKEN`), returning `None` / `False` without noise.

### Phase 4: PostgreSQL-Backed Idempotency Engine
- **Database Schema**:
  - Create table `idempotency_records`:
    - `id` (UUID, Primary Key)
    - `tenant_id` (UUID, Foreign Key, indexed)
    - `user_id` (UUID, Foreign Key, indexed)
    - `idempotency_key` (VARCHAR(255), indexed)
    - `request_hash` (VARCHAR(64), SHA-256 of request payload)
    - `status` (VARCHAR(32): `PENDING`, `COMPLETED`, `FAILED`)
    - `response_json` (JSONB / TEXT)
    - `bill_id` (UUID, Nullable, Foreign Key to `bills.id`)
    - `created_at` (TIMESTAMPTZ)
    - `expires_at` (TIMESTAMPTZ)
  - Unique Constraint: `(tenant_id, user_id, idempotency_key)`
- **Transactional Flow**:
  1. If `Idempotency-Key` or `X-Idempotency-Key` is provided:
  2. Compute SHA-256 hash of the canonical request body.
  3. Query `idempotency_records` in PostgreSQL (with optional Redis read-through cache for completed records):
     - If record exists with `status == "COMPLETED"`:
       - Validate `request_hash`. If mismatch, raise `HTTP 409 Conflict` ("Idempotency key reused with different request payload").
       - If match, return stored `response_json` immediately.
     - If record exists with `status == "PENDING"`:
       - Raise `HTTP 409 Conflict` ("A bill creation request with this key is currently in progress").
  4. If record does not exist:
     - Reserve key by inserting `idempotency_records(status='PENDING', request_hash=...)` within the transaction.
     - Handle concurrent insert race condition via `IntegrityError`: if duplicate insert fails, catch and check whether it completed or is in progress.
  5. Execute billing logic (lock variants, verify stock, insert bill items, payments, kadan, audit logs).
  6. Update `idempotency_records(status='COMPLETED', bill_id=bill.id, response_json=response_data)`.
  7. Commit entire unit of work in a single atomic `await db.commit()`.
  8. If any step fails, `await db.rollback()` rolls back both bill and idempotency reservation.
  9. Asynchronously update Redis cache for fast subsequent lookups.
  10. Purge expired idempotency records via background maintenance policy (TTL: 24 hours).

### Phase 5: Cache Correctness & Generation-Based Tenant Invalidation
- **Key Normalization**:
  - Fix mismatch: Ensure both `products.py` and `cache.py` use `make_tenant_key(tenant_id, "products", "low-stock")`.
- **Tenant Generation / Versioning**:
  - Implement tenant cache generation key: `shopflow:v1:tenant:{tenant_id}:products:gen`.
  - When products, variants, or categories are mutated, increment the generation counter.
  - Product listings and searches include the generation ID in the cache key. This guarantees O(1) instantaneous invalidation of all search combinations without costly `KEYS *` scans.
- **Customer & Report Invalidation**:
  - Call `invalidate_customers(tenant_id, customer_id)` on bill creation and cancellation.
  - Implement granular report invalidation covering `date-summary`, `monthly`, `weekly`, and `most-sold` reports.
- **Fail-Safe Recovery**:
  - During Redis outages, all operations fallback to PostgreSQL. On Redis recovery, generation mismatch ensures no stale data is served.

### Phase 6: Financial and Inventory Cache Safety
- **Guaranteed PostgreSQL Authority**:
  - All billing calculations, stock checks, and tax calculations fetch directly from PostgreSQL using row locks (`with_for_update()`).
  - Redis cache is strictly a read-through acceleration layer for public catalogue browsing.
  - Verify that no billing, payment, or Kadan transaction reads or trusts cached stock or pricing.

### Phase 7: REST-Compatible and Resilient Rate Limiting
- **Dual Support**:
  - If `REDIS_URL` or `UPSTASH_REDIS_TCP_URL` is configured, connect SlowAPI to distributed Redis storage.
  - If only REST credentials are provided, use SlowAPI with resilient in-memory storage, while logging the configuration mode.
  - Security-critical endpoints (`/api/v1/auth/login`, `/api/v1/auth/register`) must always enforce rate limits, falling back to local memory without ever failing open.

### Phase 8: Query & Billing Optimization
- **N+1 Elimination**:
  - Verify that variant loading, loose item loading, payment creation, and audit logging are completely batched.
  - Set `flush=False` on intermediate repository operations until transaction commit.
- **Query Efficiency**:
  - Batch load customer details and bill items.
  - Ensure indexes match actual SQL filter criteria.

### Phase 9: Migration & Index Verification
- **Alembic Revisions**:
  - Ensure `e8a9b0c1d2e3_add_production_performance_indexes.py` cleanly applies GIN trigram and composite indexes.
  - Create new migration `f1a2b3c4d5e6_create_idempotency_table.py` chained to `e8a9b0c1d2e3`.
  - Verify upgrade and downgrade scripts against SQLite (test) and PostgreSQL (production).

### Phase 10: Security & Application Reliability
- **CORS & Environment**:
  - Ensure all allowed CORS origins are normalized (trailing slashes stripped).
  - Verify `.env` is ignored by Git and provide complete, secure `.env.example`.
- **Audit & Diagnostics**:
  - Request ID correlation middleware for end-to-end request tracing.
  - Non-blocking Argon2 password hashing via threadpool.

### Phase 11: Comprehensive Test Suite
- Add dedicated test modules covering:
  - Database pool size validation and connection budget enforcement.
  - Circuit breaker thread safety and single-probe `HALF_OPEN` behavior.
  - PostgreSQL-backed idempotency under concurrent execution.
  - Payload mismatch rejection on key reuse.
  - Redis outage fallback and recovery without data loss or downtime.
  - Cache invalidation correctness for products, customers, and reports.
  - Full regression pass verifying all 360 baseline tests pass.

### Phase 12: Load & Performance Testing
- Create benchmark and stress tests:
  - Simulate concurrent bill creation with identical and distinct idempotency keys.
  - Measure p50, p95, p99 latencies, connection usage, and error rates.
  - Progressively test at 25, 50, 100, and 250 concurrent virtual users.

---

## 6. Files Requiring Modification & Risk Assessment

| File Path | Purpose of Modification | Potential Risk & Mitigation |
| :--- | :--- | :--- |
| `requirements.txt` | Add pinned `upstash-redis>=1.7.0,<2.0.0` | None. Missing dependency was causing silent fallback. |
| `app/core/config.py` | Configure safe DB pool (5/2) and validation | Low. Validated via unit tests to prevent startup errors. |
| `app/core/redis.py` | Add thread-safe lock and single-probe `HALF_OPEN` | Low. Guarantees fail-safe fallback to PostgreSQL. |
| `app/core/cache.py` | Fix `low-stock` key mismatch, add customer/report invalidation, remove local dict idempotency | Low. Completely backward-compatible. |
| `app/models/idempotency.py` *(New)* | SQLAlchemy model for `idempotency_records` table | None. New isolated model. |
| `app/models/__init__.py` | Export new `IdempotencyRecord` model | None. |
| `migrations/versions/...` *(New)* | Alembic migration for idempotency table | Low. Non-destructive migration. |
| `app/services/billing_service.py` | Coordinate idempotency transactionally with bill creation | Medium. Preserve single `db.commit()` and exact rollback. |
| `app/api/v1/bills.py` | Route idempotency through PostgreSQL-backed service | Low. Preserves exact request/response schemas. |
| `app/api/v1/customers.py` | Invalidate customer cache after mutations | Low. Preserves existing API behavior. |
| `app/core/rate_limit.py` | Ensure fail-closed / memory fallback for auth | Low. Prevents unlimited login attempts. |
| `.env.example` | Document complete set of environment variables | None. |

---

## 7. Approval & Execution Roadmap

With this assessment complete, implementation will proceed systematically:
1. **Phase 2**: Database pool limits & connection budget.
2. **Phase 3**: Upstash Redis client & thread-safe circuit breaker.
3. **Phase 4**: PostgreSQL-backed idempotency table & service integration.
4. **Phase 5 & 6**: Cache invalidation correctness & financial safety verification.
5. **Phase 7 & 8**: Rate limiting & query optimizations.
6. **Phase 9 & 10**: Alembic migrations, security, and health checks.
7. **Phase 11 & 12**: Comprehensive automated testing & load benchmarks.
8. **Phase 13**: Final deliverable reports and deployment checklist.
