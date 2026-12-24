# Tomato Live — System Architecture

## 1. High-Level System Diagram

```mermaid
flowchart LR
    Client["Customers / Restaurants / Riders / Eval Harness"]
    subgraph Web["ASGI Web Layer (Uvicorn + Django 5.2 + Django Ninja)"]
        API["REST API (/api/*, /docs, /health)"]
        RL["Redis Sliding-Window Rate Limiter"]
        SSE["Async SSE View (/api/orders/:id/track)"]
    end

    subgraph Async["Async Background Layer"]
        Worker["Celery Worker (dispatch_order, handle_offer_timeout)"]
        Beat["Celery Beat (dispatch sweep 10s, heartbeat 15s, geo cleanup 30s)"]
    end

    subgraph Data["Persistence & State"]
        PG[("PostgreSQL 16 (Orders, Offers, Riders, Webhooks, Events)")]
        Redis[("Redis 7 (GEO, 60s TTL, Pub/Sub, Rate Limit, Celery Broker)")]
    end

    AI["LLM Provider (Gemini / OpenAI) + Deterministic Tool Fallback"]

    Client -->|"HTTPS / JWT"| RL --> API
    Client -->|"EventSource (Bearer or ?token=)"| SSE
    API -->|"transaction.atomic() + select_for_update()"| PG
    API -->|"pipeline(GEOADD, SET EX 60, HSET)"| Redis
    API -->|"on_commit: dispatch_order.delay()"| Redis
    API -->|"POST /api/support/ask (4 backend tools)"| AI
    AI -->|"tool calls"| PG
    AI -->|"live rider/ETA"| Redis
    Redis -->|"Celery task queue"| Worker
    Beat -->|"schedules sweep, cleanup, heartbeat"| Redis
    Worker -->|"GEOSEARCH + MGET TTL"| Redis
    Worker -->|"OrderOffer + timeout countdown=30s"| PG
    API -->|"PUBLISH order:track:<id>"| Redis
    Redis -->|"redis.asyncio SUBSCRIBE"| SSE
```

---

## 2. Data Model

### PostgreSQL Tables & Constraints

| Table | Key Columns | Constraints & Indexes |
|---|---|---|
| `users` | `id (UUID PK)`, `email`, `password`, `name`, `role`, `is_active` | `UNIQUE(email)`, `INDEX(role)` |
| `restaurants` | `id (UUID PK)`, `user_id (1:1)`, `name`, `lat`, `lng`, `is_open` | `INDEX(lat, lng)` |
| `riders` | `id (UUID PK)`, `user_id (1:1)`, `name`, `capacity`, `active_order_count`, `last_lat`, `last_lng` | `INDEX(active_order_count, capacity)` |
| `orders` | `id (UUID PK)`, `customer_id`, `restaurant_id`, `rider_id`, `idempotency_key`, `status`, `payment_status`, `total`, `items`, `dropoff_lat`, `dropoff_lng`, `eta_seconds`, `surge_multiplier`, `batched`, timestamps | `UNIQUE(idempotency_key, customer_id)`, `INDEX(status, ready_at)`, `INDEX(rider_id, status)`, `INDEX(restaurant_id, status)`, `INDEX(customer_id, created_at)` |
| `order_events` | `id (UUID PK)`, `order_id`, `from_status`, `to_status`, `actor_id`, `actor_role`, `metadata`, `created_at` | `INDEX(order_id, created_at)` |
| `order_offers` | `id (UUID PK)`, `order_id`, `rider_id`, `status`, `batched`, `distance_km`, `detour_km`, `expires_at`, `responded_at` | `INDEX(rider_id, status, expires_at)`, `INDEX(order_id, status)` |
| `webhook_events` | `event_id (PK)`, `event_type`, `payload`, `processed_at` | `PRIMARY KEY(event_id)` (idempotency gate) |
| `payments` | `id (UUID PK)`, `order_id`, `event_id (UNIQUE)`, `amount`, `status`, `provider` | `UNIQUE(event_id)`, `INDEX(order_id)` |
| `delay_classifications` | `id (UUID PK)`, `order_id`, `classification`, `reason`, `metrics`, `created_at` | `INDEX(order_id, created_at)`, `INDEX(classification)` |

### Redis Key Structures & TTLs

| Key Pattern | Type | TTL | Purpose |
|---|---|---|---|
| `riders:geo` | Sorted Set (GEO) | Persistent (cleaned by Celery Beat) | Geospatial index for `GEOSEARCH` dispatch queries (`lng, lat`) |
| `rider:online:<rider_id>` | String (`"1"`) | `60s` (`EX 60`) | Authoritative rider online heartbeat; silent riders auto-expire |
| `rider:meta:<rider_id>` | Hash (`lat`, `lng`, `updated_at`) | `300s` | Latest rider coordinates for fast order snapshots & ETA |
| `orders:ready:geo` | Sorted Set (GEO) | Removed on assign/pickup/cancel | Tracks unassigned `READY` orders for 5km surge ratio calculation |
| `rider:active_orders:<rider_id>` / `order:coords:<order_id>` | Set / Hash | `24h` | Lets a GPS ping update ETAs without touching PostgreSQL |
| `health:worker` | String | `60s` | Worker + Beat heartbeat shown by `GET /health` |
| `order:track:<order_id>` | Pub/Sub Channel | Ephemeral | Streams `status_update`, `location_update`, `eta_update` to SSE clients |
| `rl:<bucket>` | Sorted Set (score = ms timestamp) | `61s` (`PEXPIRE`) | Sliding-window rate limiting per actor/route |

---

## 3. Key Engineering Trade-Offs & Deep Dives

### 1. How Double Assignment and Capacity Overflow Are Prevented Under Parallel Dispatch

Under peak load (100 riders / 300 orders in 2 minutes), multiple riders can tap **Accept** simultaneously on the same order, or a single rider with `capacity = 2` can receive parallel accept requests for multiple orders.

Tomato Live enforces strict **zero double assignments** and **zero capacity overflows** via five layers:
1. **Asynchronous Decoupled Dispatch:** Marking an order `READY` never assigns a rider inline. Instead, `transaction.on_commit(lambda: dispatch_order.delay(str(order.id)))` schedules work strictly after Postgres commits, preventing workers from seeing uncommitted rows or blocking HTTP handlers.
2. **Deterministic Row-Level Locking Order:** Every `accept_offer()` call runs inside `with transaction.atomic():` and acquires PostgreSQL `SELECT ... FOR UPDATE` locks in a strict global order to eliminate deadlocks:
   1. `Order.objects.select_for_update()`
   2. `RiderProfile.objects.select_for_update()`
   3. `OrderOffer.objects.select_for_update()`
3. **Atomic Re-Verification Inside the Lock:** Once locked, the transaction re-checks:
   - `offer.status == PENDING` and `now <= offer.expires_at`
   - `order.rider_id is None` and `order.status == READY`
   - `rider.active_order_count < rider.capacity` (a full rider's offer is closed and the order moves on at once)
   Only the first competing transaction wins: it assigns `order.rider`, increments `active_order_count` via `F("active_order_count") + 1`, sets `offer.status = ACCEPTED`, and marks all peer pending offers for that order `CANCELLED` (while any later caller arriving after assignment sees `order.rider_id is not None` or `order.status != READY` and has its offer marked `SUPERSEDED`). Every losing concurrent caller receives `409 Conflict`.
4. **Atomic Capacity Release:** Both `DELIVERED` and `READY -> CANCELLED` lock `Order -> RiderProfile` and decrement `active_order_count` using `Greatest(F("active_order_count") - 1, 0)`, preventing negative counts even under retries.

5. **Capacity-Safe Offers:** Creating an offer locks `Order -> RiderProfile` too and counts accepted orders plus live pending offers, so parallel dispatchers cannot offer a rider more than they can carry. Each candidate is tried in its own transaction, so no dispatcher ever holds two rider locks.

**Who gets the offer.** Riders inside 3, then 6, then 12 km, nearest first. Idle riders and route-compatible batches come first, then riders with spare capacity. Riders already asked are asked again only when nobody else can take the order; one who declined is left alone for 2 minutes.

**Nothing is stranded silently.** The queue makes dispatch fast, but PostgreSQL is the source of truth. Every 10 seconds `sweep_dispatch` expires lapsed offers and re-dispatches any `READY` order with no rider and no live offer, oldest first. That covers lost tasks, worker restarts and rider shortages. After 10 minutes (`DISPATCH_MAX_WAIT_SECONDS`) automatic offers stop, so abandoned orders cannot use up rider capacity that fresh ones need. The order then shows up in `GET /api/support/delays` until the restaurant or an admin cancels it.

### 2. Exact Behavior When a Rider Accepts an Offer After the 30-Second Timeout

Two asynchronous actors can observe an expired offer (`expires_at = created_at + 30s`): the rider calling `POST /api/riders/:id/offers/:offerId/accept` and the Celery delayed task `handle_offer_timeout(offer_id)`.

- **Case A — Accept arrives after `expires_at` but BEFORE `handle_offer_timeout` runs:**
  Because `accept_offer()` explicitly checks `timezone.now() > offer.expires_at` inside the locked transaction rather than trusting the task alone, it immediately updates `offer.status = 'EXPIRED'` and `responded_at = now`. While still inside `transaction.atomic()`, if `order.rider_id is None`, `order.status == READY`, and no other `OrderOffer` for that order has `status == PENDING`, it collects all previously offered `rider_id`s (including the expired offer's `rider_id`) into `excluded` and registers `transaction.on_commit(lambda: dispatch_order.delay(oid, attempt=len(excluded) + 1, excluded_rider_ids=excluded))`. Crucially, it **commits the transaction** (firing the `on_commit` hook and never rolling back the `EXPIRED` write by raising inside `atomic()`), and then raises `409 Conflict` with error code `OFFER_EXPIRED`. When the delayed `handle_offer_timeout` task subsequently fires, it locks the offer, sees `status != PENDING`, and exits cleanly as a no-op without double-dispatching or leaving the order orphaned.
- **Case B — `handle_offer_timeout` runs BEFORE the late accept:**
  `handle_offer_timeout` locks `Order -> OrderOffer`, marks the offer `EXPIRED`, gathers all previously offered `rider_id`s for that order, and enqueues `dispatch_order.delay(order_id, excluded_rider_ids=...)` via `transaction.on_commit()`. When the rider's late accept arrives, it sees `offer.status == 'EXPIRED'` (or `order.rider_id is not None`) and immediately returns `409 Conflict` (`OFFER_EXPIRED` or `ORDER_ALREADY_ASSIGNED`).

The clock is read after the row locks are held, so time spent waiting for a lock cannot let a late accept through.

In both races, the rider is **never** falsely assigned an expired order, and the order is **never** left orphaned.

### 3. How 5-Second Rider Location Writes Scale to 50,000 Orders/Day and Beyond

At **50,000 orders/day** (~0.6 orders/sec average, ~3–5 orders/sec peak), assuming ~1,000–2,000 concurrent active riders pinging every 5 seconds yields **200–400 location writes/sec** (easily peaking near 1,000 writes/sec during dinner rush).

Tomato Live scales this hot path cleanly:
1. **Single-Round-Trip Redis Pipeline:** Each `POST /api/riders/:id/location` executes `GEOADD`, `SET rider:online:<id> 1 EX 60`, `HSET rider:meta:<id>`, and `EXPIRE` in **one network pipeline** (~0.3ms in Redis). All `GEOSEARCH` dispatch queries hit Redis in-memory skip lists — never PostgreSQL spatial scans.
2. **Automatic TTL Expiry + Periodic Geo Pruning:** Heartbeats auto-expire after 60s via Redis native TTL (`rider:online:<id>`). Dispatch verifies liveness with a single batched `MGET`, while Celery Beat (`cleanup_expired_riders`) sweeps stale members from `riders:geo` in chunks of 200 every 30s so the geospatial index stays bounded to online riders only.
3. **Selective Order Pub/Sub Fan-Out:** Only orders currently in `READY` or `PICKED_UP` assigned to that rider receive `location_update` and `eta_update` events over `order:track:<order_id>`. Idle riders never trigger Postgres order updates or Pub/Sub broadcasts.
4. **Async SSE Streaming:** `GET /api/orders/:id/track` is an async view on `redis.asyncio` Pub/Sub. It subscribes before reading the snapshot, so no event is lost while connecting, returns its PostgreSQL connection to the pool immediately, and closes after `DELIVERED` or `CANCELLED`. Each open stream still costs one Redis connection and one idle thread, so the next step at several thousand concurrent trackers is one shared subscriber per process.
5. **Scale-Out Path:** Add Uvicorn and Celery containers horizontally, then partition `riders:geo` by city or geohash cell.

### 4. Deployment Topology (`RUN_MODE=all`)

`start.sh` supports decoupled `web`, `worker`, and `beat` containers via the `RUN_MODE` environment variable (falling back to `SERVICE_ROLE`, defaulting to `all`):
- `RUN_MODE=web`: runs database migrations and starts Uvicorn (`config.asgi:application`).
- `RUN_MODE=worker`: runs the Celery worker (`celery -A config worker`).
- `RUN_MODE=beat`: runs Celery Beat (`celery -A config beat`).
- `RUN_MODE=all`: consolidates migrations, Celery worker, Celery beat, and Uvicorn into a single container for Railway's trial tier, requiring zero code changes to split and scale them independently. If any of the three processes dies the container exits, so the platform restarts it, and `SIGTERM` shuts all three down cleanly.

### 5. AI Support Grounding & Deterministic Fallback

`POST /api/support/ask` (`support/services.py` and `support/tools.py`) grounds every response strictly in live PostgreSQL and Redis outputs from four backend tools:
- `get_order_details` — authoritative order status, payment status, total, restaurant, dropoff, and timestamps from PostgreSQL.
- `get_rider_live_location_and_eta` — rider online heartbeat, live GPS coordinates from Redis, distances, and calculated ETA.
- `get_order_timeline_and_offers` — order transition events and dispatch offer records with status summary.
- `classify_delay_reason` — structured operational delay classification persisted to `delay_classifications`.

When an LLM provider is configured (`GEMINI_API_KEY` or `OPENAI_API_KEY`), it answers through those tools with three safeguards:
- **Bound tools:** the tools take no arguments; the server fixes the order the caller is authorized for, so a prompt injection cannot read another customer's order.
- **Status check:** an answer is used only if it names the order's real status and no status the order never reached. Other wording, such as times, relies on the prompt; the structured fields (`order_status`, `eta_seconds`, `delay_classification`) always come from the tools.
- **Deadline:** after 8 seconds, or on any provider error, `_deterministic_answer()` replies from the same tool outputs.

Delay reasons compare each stage (accept, cook, pickup, transit) with its normal time and blame the largest overrun, for open and delivered orders alike. Ops read them at `GET /api/support/delays` (admin).

### 6. Known Limits

- An order that reaches the 10-minute dispatch limit can only be cancelled; there is no manual re-dispatch endpoint yet.
- The ETA of a batched order does not include the rider's other stop.
- Cancelling a paid order does not trigger a refund; the mock provider has no refund call.
- Reusing an `Idempotency-Key` with a different body returns the original order rather than an error.
- Rate limits trust the first `X-Forwarded-For` address, so run behind a proxy that overwrites it (Railway does).
