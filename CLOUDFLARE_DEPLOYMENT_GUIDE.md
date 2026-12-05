# CLOUDFLARE_DEPLOYMENT_GUIDE.md

## 1. Prerequisites

- Cloudflare account with **Workers Paid** (recommended for Python Workers CPU/memory limits & Hyperdrive)
- Node.js / `npx wrangler` and `uv` (`uv tool install workers-py` or `uv run pywrangler`)
- PostgreSQL database reachable from Cloudflare Hyperdrive
- Upstash Redis REST database

## 2. Database Migrations (Run Outside Cloudflare Workers)

Alembic is intentionally isolated from the Worker runtime. Run schema migrations from CI/CD or your workstation before deploying new Worker code:

```bash
pip install -r requirements-migrations.txt
export DATABASE_URL="postgresql://user:password@host:5432/shopflow"
alembic upgrade head
```

## 3. Create Hyperdrive Binding

```bash
npx wrangler hyperdrive create shopflow-pg --connection-string="postgresql://user:password@host:5432/shopflow"
```

Copy the returned Hyperdrive ID into [wrangler.jsonc](file:///c:/Users/Anandhu/Downloads/shopflow_backend-main%20(1)/shopflow_backend-main/wrangler.jsonc) (`hyperdrive[0].id`).

## 4. Configure Encrypted Secrets

```bash
npx wrangler secret put JWT_SECRET_KEY
npx wrangler secret put UPSTASH_REDIS_REST_URL
npx wrangler secret put UPSTASH_REDIS_REST_TOKEN
npx wrangler secret put VOICE_AI_INTERNAL_SERVICE_TOKEN
npx wrangler secret put CLOUD_INTERNAL_SERVICE_TOKEN
npx wrangler secret put VOICE_AI_TRANSCRIPTION_SERVICE_KEY
npx wrangler secret put VOICE_AI_PRODUCT_INTELLIGENCE_SERVICE_KEY
```

## 5. Local Worker Emulation & Smoke Verification

```bash
uv run pywrangler dev
curl http://localhost:8787/health
curl http://localhost:8787/health/ready
```

## 6. Deploy (CLI or GitHub-Connected Cloudflare Builds)

### CLI Deploy
```bash
uv run pywrangler deploy
```

### GitHub-Connected Cloudflare Workers Builds
- **Build command**: `uv run pywrangler sync`
- **Deploy command**: `npx wrangler deploy`
- **Root directory**: `/` (where `wrangler.jsonc`, `pyproject.toml`, and `worker.py` reside)
- **Important**: Do **NOT** use `alembic upgrade head && uvicorn app.main:app ...`.

## 7. 40-Shop Scale & Load-Testing Plan

Before cutting over all 40 shops:
1. Point a staging Worker + staging Hyperdrive at a staging PostgreSQL instance.
2. Simulate 40 concurrent shop tenants (mixed `/api/v1/unified-billing/bills`, `/api/v1/products`, `/api/v1/reports/daily-transactions`) using `scripts/simulate_load_test.py` against the staging `workers.dev` URL.
3. Verify zero duplicate bill numbers, zero negative stock, and p95 latency within Worker CPU/duration limits.
