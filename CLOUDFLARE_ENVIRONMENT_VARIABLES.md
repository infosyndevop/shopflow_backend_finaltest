# CLOUDFLARE_ENVIRONMENT_VARIABLES.md

## 1. Cloudflare Bindings (`wrangler.jsonc`)

| Binding Name | Type | Purpose | Where Configured |
|---|---|---|---|
| `HYPERDRIVE` | Hyperdrive | Pooled PostgreSQL connection (`host`, `port`, `user`, `password`, `database`) | `wrangler.jsonc` (`hyperdrive[].id`) |

## 2. Non-Secret Runtime Variables (`wrangler.jsonc` `vars`)

| Variable | Example / Default | Purpose |
|---|---|---|
| `APP_ENV` | `"production"` | Enables strict fail-closed production validation |
| `APP_NAME` | `"CRYVEX SHOPFLOW API"` | Service display name |
| `LOG_LEVEL` | `"INFO"` | Structured JSON logging level |
| `REDIS_ENABLED` | `"true"` | Enables Upstash Redis REST caching & distributed rate-limit checks |
| `TRUST_PROXY_HEADERS` | `"true"` | Allows `CF-Connecting-IP` in Worker scope |
| `JWT_ALGORITHM` | `"HS256"` | JWT signing algorithm |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | `"1440"` | JWT access token TTL |
| `CORS_ALLOWED_ORIGINS` | `"https://app.cryvex.in,https://shopflow.cryvex.in"` | Allowed frontend origins |
| `VOICE_AI_BASE_URL` | `"https://voice.cryvex.in"` | Upstream Voice AI service base URL |

## 3. Encrypted Cloudflare Secrets (`npx wrangler secret put <NAME>`)

**NEVER** place these in `wrangler.jsonc` or git:

| Secret Name | Required in Prod? | Purpose |
|---|---|---|
| `JWT_SECRET_KEY` | **Yes** (>= 32 random chars) | Signs & verifies POS user JWTs (`validate_runtime_configuration` rejects missing/weak/placeholder secrets) |
| `UPSTASH_REDIS_REST_URL` | Recommended | Upstash Redis REST endpoint URL |
| `UPSTASH_REDIS_REST_TOKEN` | Recommended | Upstash Redis REST bearer token |
| `VOICE_AI_INTERNAL_SERVICE_TOKEN` | Yes (if Voice enabled) | Internal auth token for `/api/v1/internal/voice/*` |
| `CLOUD_INTERNAL_SERVICE_TOKEN` | Yes (if Cloud enabled) | Internal auth token for `/api/v1/internal/cloud/*` |
| `VOICE_AI_TRANSCRIPTION_SERVICE_KEY` | If Voice AI enabled | Upstream transcription service key |
| `VOICE_AI_PRODUCT_INTELLIGENCE_SERVICE_KEY` | If Voice AI enabled | Upstream product intelligence service key |
| `DATABASE_URL` | Fallback only | Only needed outside Cloudflare Workers (local dev / Alembic migrations); Workers use `HYPERDRIVE` |
