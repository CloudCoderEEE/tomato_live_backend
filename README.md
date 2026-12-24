# Tomato Live

Production-grade order dispatch and live tracking backend built with **Python 3.12+**, **Django 5.2 LTS**, **Django Ninja** (OpenAPI 3.0 Swagger UI at `GET /docs`), **Uvicorn ASGI**, **PostgreSQL**, **Redis**, and **Celery** — designed to handle **50,000 orders/day** in one city with strict concurrency safety, real-time SSE tracking, HMAC-signed payment webhooks, and tool-grounded AI support.

---
## Live Deployment (Railway)

- **Base URL:** `https://web-production-f19dc745.up.railway.app`
- **Interactive OpenAPI 3.0 Docs:** `https://web-production-f19dc745.up.railway.app/docs`
- **OpenAPI JSON Schema:** `https://web-production-f19dc745.up.railway.app/openapi.json`
- **Health Check:** `https://web-production-f19dc745.up.railway.app/health`

### Test Logins

One demo account per role, all with the password `tomato-demo-2026`:

| Role | Email |
|---|---|
| Customer | `customer@tomato-live.example` |
| Restaurant | `restaurant@tomato-live.example` |
| Rider | `rider@tomato-live.example` |
| Admin | `admin@tomato-live.example` |

```bash
curl -s -X POST https://web-production-f19dc745.up.railway.app/api/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email": "customer@tomato-live.example", "password": "tomato-demo-2026"}'
```

The response holds the JWT in `token`. For the restaurant and rider, `user.actor_id` is the `restaurant_id` / rider id used in the other endpoints. In [`/docs`](https://web-production-f19dc745.up.railway.app/docs), click **Authorize** and paste the token.

The rider goes online with its first `POST /api/riders/:id/location` and offline after 60 silent seconds. These accounts exist only while `ENABLE_EVAL_HOOKS=true`; `manage.py ensure_demo_accounts` disables them on the next start without it.

### Run Live Simulation
```bash
python scripts/simulate.py \
  --base-url https://web-production-f19dc745.up.railway.app \
  --orders 50 --riders 25 --duration 30 \
  --webhook-secret "whsec_aiopen_r2_test"
```

---

## Getting Started

### 1. Environment Configuration
Copy `.env.example` to `.env` and fill in secrets (never commit `.env` or real secrets):

```bash
cp .env.example .env
```

> **Evaluation / Deployment Note:** On deployment, set `PAYMENT_WEBHOOK_SECRET=<your-webhook-secret>` and `ENABLE_EVAL_HOOKS=true` in your hosting environment variables (never hardcoded in source).

### 2. Run with Docker Compose (Recommended)
Starts PostgreSQL 16, Redis 7, Uvicorn ASGI web server, Celery worker, and Celery Beat scheduler:

```bash
docker compose up --build -d
docker compose exec web python manage.py migrate
```

- Interactive OpenAPI 3.0 Docs: `http://localhost:8000/docs`
- OpenAPI JSON Schema: `http://localhost:8000/openapi.json`
- Health Check: `http://localhost:8000/health`

### 3. Local Development (without Docker for app)
```bash
python -m venv venv
# Windows: venv\Scripts\activate   |   Linux/macOS: source venv/bin/activate
pip install -r requirements.txt
python manage.py migrate

# Terminal 1: ASGI web server (supports async SSE)
uvicorn config.asgi:application --host 0.0.0.0 --port 8000 --lifespan off --reload

# Terminal 2: Celery dispatch & timeout worker
celery -A config worker --loglevel=info --concurrency=8

# Terminal 3: Celery Beat periodic geo cleanup
celery -A config beat --loglevel=info
```

### 4. Run Tests & Load Simulator
```bash
# Full pytest unit + integration + concurrency suite (needs Postgres and Redis)
pytest

# Async load simulator (default: 200 orders, 100 riders, 120s)
python scripts/simulate.py --base-url http://localhost:8000 --orders 300 --riders 100 --duration 120 --webhook-secret "$PAYMENT_WEBHOOK_SECRET"
```

---

## Environment Variables

| Variable | Description | Default / Example |
|---|---|---|
| `DJANGO_ENV` | Runtime environment (`development` / `production`) | `development` |
| `DJANGO_DEBUG` | Enable Django debug mode | `false` |
| `DJANGO_SECRET_KEY` | Django signing secret (ephemeral if unset locally) | *(required in prod)* |
| `ALLOWED_HOSTS` | Comma-separated allowed hostnames | `*` |
| `PORT` | HTTP listen port | `8000` |
| `DATABASE_URL` | PostgreSQL connection URL | `postgresql://tomato:tomato_dev_password@localhost:5432/tomato_live` |
| `REDIS_URL` | Redis URL for GEO, heartbeats, Pub/Sub, rate limiting | `redis://localhost:6379/0` |
| `CELERY_BROKER_URL` | Redis DB for Celery broker | `redis://localhost:6379/1` |
| `CELERY_RESULT_BACKEND` | Redis DB for Celery results | `redis://localhost:6379/2` |
| `JWT_SECRET` | HS256 secret for JWT auth | *(required in prod)* |
| `JWT_ALGORITHM` | JWT signing algorithm | `HS256` |
| `JWT_EXPIRES_HOURS` | JWT token lifetime in hours | `24` |
| `ADMIN_EMAIL` / `ADMIN_PASSWORD` | First admin, created on boot (public sign-up cannot create admins) | *(unset)* |
| `RUN_MODE` | `all`, `web`, `worker` or `beat` | `all` |
| `UVICORN_WORKERS` / `CELERY_CONCURRENCY` | Process counts | `1` / `4` |
| `LOG_LEVEL` | Root log level | `INFO` |
| `PAYMENT_WEBHOOK_SECRET` | HMAC-SHA256 secret for `POST /api/payments/webhook` | Set to `<your-webhook-secret>` on deployment |
| `PAYMENT_WEBHOOK_TOLERANCE_SECONDS` | Max timestamp skew for webhook replay defense | `300` |
| `ENABLE_EVAL_HOOKS` | Enable `POST /api/eval/actors` (`404` otherwise) and the demo logins | `true` on evaluation deployment |
| `OFFER_TIMEOUT_SECONDS` | Dispatch offer expiration window | `30` |
| `RIDER_ONLINE_TTL_SECONDS` | Rider heartbeat online TTL in Redis | `60` |
| `DISPATCH_RADII_KM` | Expanding `GEOSEARCH` radii | `3,6,12` |
| `DISPATCH_MAX_ATTEMPTS` | Quick retries before the sweep takes over | `20` |
| `DISPATCH_MAX_WAIT_SECONDS` | How long a ready order keeps being offered before it is left to ops | `600` |
| `DISPATCH_SWEEP_INTERVAL_SECONDS` | How often Beat rescues waiting orders and lapsed offers | `10` |
| `REJECT_COOLDOWN_SECONDS` | How long a rider who declined an order is not asked again | `120` |
| `DISPATCH_RETRY_DELAY_SECONDS` | Delay between dispatch retries | `3` |
| `AVG_CITY_SPEED_KMH` | Average rider speed for ETA calculation | `22` |
| `ROAD_FACTOR` | Straight-line to road distance multiplier | `1.35` |
| `GEO_CLEANUP_INTERVAL_SECONDS` | Celery Beat cleanup interval for stale riders | `30` |
| `ENABLE_BATCHING` | Enable route-compatible order batching | `true` |
| `BATCH_MAX_RESTAURANT_DISTANCE_KM` | Max pickup distance between batched orders | `1.0` |
| `BATCH_MAX_DETOUR_KM` | Max customer detour for batched orders | `2.0` |
| `SURGE_RADIUS_KM` | Zone radius for surge demand/supply ratio | `5.0` |
| `RATE_LIMIT_ENABLED` | Enable Redis sliding-window rate limiter | `true` |
| `RATE_LIMIT_DEFAULT_PER_MIN` | Base requests/min (scaled by role) | `5000` |
| `RATE_LIMIT_RIDER_LOCATION_PER_MIN` | High ceiling for GPS pings | `10000` |
| `RATE_LIMIT_EVAL_PER_MIN` | High ceiling for eval actor seeding | `1000` |
| `RATE_LIMIT_AUTH_PER_MIN` | Login / register attempts per IP | `60` |
| `GEMINI_API_KEY` | Optional Gemini API key (`google-genai` tool calling) | `""` |
| `GEMINI_MODEL` | Gemini model ID | `gemini-flash-lite-latest` |
| `OPENAI_API_KEY` | Optional OpenAI API key (tool calling) | `""` |
| `OPENAI_MODEL` | OpenAI model ID | `gpt-4o-mini` |

---

## API Examples (curl)

### 1. Seed Eval Actors (`POST /api/eval/actors`)
```bash
curl -s -X POST http://localhost:8000/api/eval/actors \
  -H "Content-Type: application/json" \
  -d '{"riders": 3, "restaurants": 1, "customers": 1, "near": {"lat": 12.9716, "lng": 77.5946}, "rider_capacity": 2}' | jq
```

### 2. Create an Order (Idempotent)
```bash
curl -s -X POST http://localhost:8000/api/orders \
  -H "Authorization: Bearer $CUSTOMER_TOKEN" \
  -H "Idempotency-Key: order-demo-001" \
  -H "Content-Type: application/json" \
  -d "{\"restaurant_id\":\"$RESTAURANT_ID\",\"items\":[{\"name\":\"Masala Dosa\",\"quantity\":2,\"unit_price\":11.5}],\"delivery_location\":{\"lat\":12.981,\"lng\":77.604}}" | jq
```

### 3. Send HMAC-SHA256 Signed Payment Webhook
```bash
BODY="{\"id\":\"evt_001\",\"type\":\"payment.succeeded\",\"data\":{\"order_id\":\"$ORDER_ID\",\"amount\":23.0}}"
TS=$(date +%s)
SIG=$(printf "%s.%s" "$TS" "$BODY" | openssl dgst -sha256 -hmac "$PAYMENT_WEBHOOK_SECRET" | awk '{print $2}')

curl -s -X POST http://localhost:8000/api/payments/webhook \
  -H "Content-Type: application/json" \
  -H "X-Signature: t=$TS,v1=$SIG" \
  -d "$BODY" | jq
```

### 4. Transition Order to `ACCEPTED` -> `READY` (Async Celery Dispatch)
```bash
curl -s -X POST "http://localhost:8000/api/orders/$ORDER_ID/status" \
  -H "Authorization: Bearer $RESTAURANT_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"status":"ACCEPTED"}' | jq

curl -s -X POST "http://localhost:8000/api/orders/$ORDER_ID/status" \
  -H "Authorization: Bearer $RESTAURANT_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"status":"READY"}' | jq
```

### 5. Live SSE Tracking Stream
```bash
curl -N "http://localhost:8000/api/orders/$ORDER_ID/track?token=$CUSTOMER_TOKEN"
```

| Event | Sent when | Main fields |
|---|---|---|
| `snapshot` | On connect | `status`, `payment_status`, `rider_location`, `rider_online`, `eta_seconds` |
| `status_update` | Any status, payment or assignment change | `status`, `rider_id`, `rider_location`, `eta_seconds` |
| `location_update` | Every ping from the assigned rider | `rider_location`, `status`, `eta_seconds` |
| `eta_update` | Every ping from the assigned rider | `status`, `eta_seconds` |
| `end` | After DELIVERED or CANCELLED; the server then closes the stream | `order_id` |

Browsers reconnect automatically, so call `eventSource.close()` on `end`. A reconnect at any other time starts with a fresh `snapshot`.

### 6. Grounded AI Support (`POST /api/support/ask`)
```bash
curl -s -X POST http://localhost:8000/api/support/ask \
  -H "Authorization: Bearer $CUSTOMER_TOKEN" \
  -H "Content-Type: application/json" \
  -d "{\"order_id\":\"$ORDER_ID\",\"question\":\"Where is my order and why is it delayed?\"}" | jq
```
`order_id` is optional and defaults to the customer's latest open order. Admins get the ops view of late orders and their reasons from `GET /api/support/delays?hours=24`.

---

## Feature Status Checklist

- [x] **M1 — Auth, Validation & Uniform Error Format:** Custom Django `User` (4 roles), `PyJWT`, Pydantic v2 via Django Ninja, `APPEND_SLASH = False`, uniform `{ "error": { "code", "message", "details" } }` envelope, OpenAPI 3.0 Swagger UI at `GET /docs`, `GET /health`.
- [x] **M2 — Orders & Strict State Machine:** `UniqueConstraint(idempotency_key, customer)` + `IntegrityError` replay safety, strict `PLACED -> ACCEPTED -> READY -> PICKED_UP -> DELIVERED` + role-gated cancellation + atomic rider capacity release.
- [x] **M3 — High-Frequency Rider Locations:** Single Redis pipeline (`GEOADD`, `SET EX 60`, `HSET`), Celery Beat stale member cleanup (`ZREM`), active order Pub/Sub fan-out.
- [x] **M4 — Async Celery Dispatch & Concurrency Safety:** `transaction.on_commit(dispatch_order.delay)`, expanding `GEOSEARCH` (3/6/12 km), deterministic `select_for_update()` lock ordering (`Order -> RiderProfile -> OrderOffer`), 30s `handle_offer_timeout` re-dispatch, 10s sweep that rescues waiting orders for up to 10 minutes, then flags them to ops.
- [x] **M5 — Live Tracking & Dynamic ETA:** Async Django `StreamingHttpResponse` over Uvicorn ASGI using `redis.asyncio` Pub/Sub, `?token=<jwt>` or Bearer auth, immediate snapshot, 15s `: ping` keepalive, Haversine × 1.35 road factor @ 22 km/h + state buffer.
- [x] **M6 — Signed Payment Webhooks & Payment Gate:** Raw `request.body` HMAC-SHA256 verification via `hmac.compare_digest`, 300s skew check, `WebhookEvent` PK deduplication, amount must equal the order total, `409 PAYMENT_REQUIRED` gate before `ACCEPTED`.
- [x] **M7 — Grounded AI Support:** Real tool-calling (`google-genai` Gemini / OpenAI `httpx` / deterministic tool-backed fallback), 4 backend tools bound to the authorized order, LLM answers checked against the database before use, `DelayClassification` log plus `GET /api/support/delays` for ops.
- [x] **Bonus 1 — Route-Compatible Order Batching:** Same/nearby restaurant (< 1km) & direction-aware drop-off detour (< 2km) with `batched = True`.
- [x] **Bonus 2 — Surge-Aware Assignment:** Live 5km Redis GEO demand/supply ratio, `surge_multiplier` on orders, wider batching detour as surge rises, longest-waiting orders swept first.
- [x] **Bonus 3 — Redis Sliding-Window Rate Limiting:** Role-aware sorted-set limiter with high ceilings on `/api/riders/:id/location` and `/api/eval/actors`.
- [x] **G1 — Pytest Integration & Concurrency Suite:** Multi-threaded parallel offer accept tests, capacity race, timeout expiry, webhook security, idempotent concurrent orders, offline expiry, and grounded AI support.
- [x] **G2 — Async Load Simulator:** `scripts/simulate.py` (`httpx.AsyncClient` + `asyncio`) verifying zero double assignments, capacity compliance, READY-to-assigned latency, and SSE streaming.

---

## AI Usage Log

| Area | How AI Assisted | Human Verification / Guardrails |
|---|---|---|
| Architecture & Schema Design | Designed modular Django 5.2 LTS apps, PostgreSQL indexes/constraints, Redis key taxonomy, and Celery task boundaries. | Verified deterministic row-locking order (`Order -> RiderProfile -> OrderOffer`) and `APPEND_SLASH = False` routing across all endpoints. |
| Concurrency & Security Implementation | Implemented `select_for_update()` accept flow, `transaction.on_commit()` Celery triggers, raw-body HMAC-SHA256 verification (`hmac.compare_digest`), and idempotent `UniqueConstraint` handling. | Added multi-threaded race-condition tests in `tests/test_integration.py` asserting zero double assignments and zero capacity overflows. |
| Real-time SSE & Geospatial ETA | Authored async `StreamingHttpResponse` SSE view using `redis.asyncio` Pub/Sub and direction-aware Haversine batching detour calculations. | Unit-tested same-direction vs opposite-direction batching math and state-aware ETA progression. |
| Grounded AI Support & Simulator | Built tool-calling layer (`google-genai`, OpenAI, and deterministic fallback) plus `scripts/simulate.py` load simulator. | Enforced strict tool-grounded system prompt and verified zero secrets hardcoded in git. |
| Audit & Hardening (24 Dec 2026) | Claude Code audited the service against the brief, found the gaps by probing the live API and reproducing bugs locally, and wrote most of the resulting changes: dispatch sweep and candidate ranking, SSE connection handling, webhook amount check, admin sign-up fix, support answer checks and delay report, process supervision, demo logins and documentation. | Checks written and run by the AI: `tests/test_regressions.py`, end-to-end probes on the live deployment, and a 300-order / 100-rider load run on a local container with zero double assignments and zero capacity overflows. |
