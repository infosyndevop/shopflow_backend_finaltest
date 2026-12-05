# CLOUDFLARE_TEST_REPORT.md

## 1. Local Automated Test Execution Summary

**Command Executed**:
```bash
python -m pytest --ignore=tests/integration -q
```

**Observed Result**:
- **Passed**: `470`
- **Failed**: `0`
- **Skipped**: `1` (`tests/test_sku_concurrency_integration.py::test_concurrent_sku_allocation` — requires `TEST_POSTGRES_URL`)
- **Duration**: `110.45s`

### Coverage Breakdown

- **Cloudflare Worker Entrypoint, Bindings & Runtime Isolation** ([test_cloudflare_worker.py](file:///c:/Users/Anandhu/Downloads/shopflow_backend-main%20(1)/shopflow_backend-main/tests/test_cloudflare_worker.py)):
  - Fresh-process import check confirming `app.main` and `worker` load zero `sqlalchemy`, `greenlet`, or `jose` modules.
  - `worker.Default.fetch` (`workers.asgi.fetch`) and `worker.Default.scheduled` (`audit_cleanup_service.execute_cleanup` + `run_idempotency_cleanup`) with mocked `workers` runtime.
  - `app/core/bindings.py` ContextVar lifecycle, `HYPERDRIVE` binding resolution, fail-closed `JWT_SECRET_KEY` and `HYPERDRIVE` production validation.
  - `create_asyncpg_connection` Hyperdrive parameter check (`statement_cache_size=0`), `AsyncPGSession` commit/rollback/nested `SAVEPOINT` behaviour, `RowModel.items` field access.
  - `PyJWT` + `argon2-cffi` (including `is_pyodide_runtime()` direct execution path) and `CF-Connecting-IP` Worker-scope trust.
- **Security Hardening & Production Readiness** ([test_production_readiness_security.py](file:///c:/Users/Anandhu/Downloads/shopflow_backend-main%20(1)/shopflow_backend-main/tests/test_production_readiness_security.py)):
  - Zero secrets in `wrangler.jsonc` `vars`; valid `python_workers` flag, `compatibility_date >= 2026-09-08`, `HYPERDRIVE` binding, `triggers.crons`, and `pyproject.toml`.
  - JWT `alg="none"`, tampered signature, and expired token rejection; `get_current_user` inactive user & suspended tenant rejection (403); `verify_cloud_service_token` 401/403 enforcement; audit snapshot secret redaction; spoofed proxy IP rejection; OpenAPI schema compilation across all routes; `/health`, `/health/live`, `/health/ready` handler verification.
- **Existing Business Logic & Hardening Suites**:
  - `test_billing_hardening.py`, `test_bill_cancellation_by_number.py`, `test_blocker_fixes.py`, `test_custom_price.py`, `test_custom_product_billing.py`, `test_daily_transactions_and_billing_latency.py`, `test_migration_safety.py`, `test_production_hardening_and_concurrency.py`, `test_production_reliability.py`, `test_redis_fallback.py`, `test_sku_concurrency_integration.py` (8 passed, 1 skipped), `test_sku_generation.py`, `test_unified_billing.py`, `test_updates.py`, `test_v2_1_enhancements.py`, `test_vegetables.py`, `test_vegetable_custom_price.py`, `test_voice_ai_v5_integration.py`.

## 2. Tests Not Executed Locally (External Dependencies Required)

| Category | Reason Not Executed Locally | Required Environment |
|---|---|---|
| `uv run pywrangler dev` / `pywrangler deploy` & Pyodide `workerd` runtime | `wrangler` / `pywrangler` CLI not installed; offline Windows sandbox | **Cloudflare Account + `wrangler`/`pywrangler`** |
| Live Hyperdrive + PostgreSQL end-to-end queries & `tests/integration/` | No live PostgreSQL / Hyperdrive instance in sandbox | **Staging PostgreSQL + Hyperdrive ID** |
| Concurrent 5-worker SKU allocation (`test_concurrent_sku_allocation`) | Skipped when `TEST_POSTGRES_URL` is unset | **Staging PostgreSQL** |
| Live Upstash Redis REST calls (`check_distributed_rate_limit`, cache read/write) | No network access or Upstash credentials in sandbox | **Upstash Redis REST URL & Token** |
| 40-shop staging load test (`scripts/simulate_load_test.py`) | Requires deployed staging Worker + staging PostgreSQL | **Cloudflare Staging Worker + Staging DB** |
