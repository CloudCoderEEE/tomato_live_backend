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
        Beat["Celery Beat (cleanup_expired_riders every 30s)"]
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
    Beat -->|"periodic ZREM"| Redis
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
| `order:track:<order_id>` | Pub/Sub Channel | Ephemeral | Streams `status_update`, `location_update`, `eta_update` to SSE clients |
| `rl:<bucket>` | Sorted Set (score = ms timestamp) | `61s` (`PEXPIRE`) | Sliding-window rate limiting per actor/route |

---

## 3. Key Engineering Trade-Offs & Deep Dives

### 1. How Double Assignment and Capacity Overflow Are Prevented Under Parallel Dispatch

Under peak load (100 riders / 300 orders in 2 minutes), multiple riders can tap **Accept** simultaneously on the same order, or a single rider with `capacity = 2` can receive parallel accept requests for multiple orders.

Tomato Live enforces strict **zero double assignments** and **zero capacity overflows** via four layers:
1. **Asynchronous Decoupled Dispatch:** Marking an order `READY` never assigns a rider inline. Instead, `transaction.on_commit(lambda: dispatch_order.delay(str(order.id)))` schedules work strictly after Postgres commits, preventing workers from seeing uncommitted rows or blocking HTTP handlers.
2. **Deterministic Row-Level Locking Order:** Every `accept_offer()` call runs inside `with transaction.atomic():` and acquires PostgreSQL `SELECT ... FOR UPDATE` locks in a strict global order to eliminate deadlocks:
   1. `Order.objects.select_for_update()`
   2. `RiderProfile.objects.select_for_update()`
   3. `OrderOffer.objects.select_for_update()`
3. **Atomic Re-Verification Inside the Lock:** Once locked, the transaction re-checks:
   - `offer.status == PENDING` and `now <= offer.expires_at`
   - `order.rider_id is None` and `order.status == READY`
   - `rider.active_order_count < rider.capacity`
   Only the first competing transaction wins: it assigns `order.rider`, increments `active_order_count` via `F("active_order_count") + 1`, sets `offer.status = ACCEPTED`, and marks all peer pending offers for that order `CANCELLED`. Every losing concurrent caller receives `409 Conflict`.
4. **Atomic Capacity Release:** Both `DELIVERED` and `READY -> CANCELLED` lock `Order -> RiderProfile` and decrement `active_order_count` using `Greatest(F("active_order_count") - 1, 0)`, preventing negative counts even under retries.

### 2. Exact Behavior When a Rider Accepts an Offer After the 30-Second Timeout

Two asynchronous actors can observe an expired offer (`expires_at = created_at + 30s`): the rider calling `POST /api/riders/:id/offers/:offerId/accept` and the Celery delayed task `handle_offer_timeout(offer_id)`.

- **Case A — Accept arrives after `expires_at` but BEFORE `handle_offer_timeout` runs:**
  Because `accept_offer()` explicitly checks `timezone.now() > offer.expires_at` inside the locked transaction rather than trusting the task alone, it immediately updates `offer.status = 'EXPIRED'` and `responded_at = now`. Crucially, it saves this conflict outcome, **commits the transaction** (never rolling back the `EXPIRED` write by raising inside `atomic()`), and then raises `409 Conflict` with error code `OFFER_EXPIRED`. When the delayed `handle_offer_timeout` task subsequently fires, it locks the offer, sees `status != PENDING`, and exits cleanly as a no-op (while dispatch has already moved on).
- **Case B — `handle_offer_timeout` runs BEFORE the late accept:**
  `handle_offer_timeout` locks `Order -> OrderOffer`, marks the offer `EXPIRED`, gathers all previously offered `rider_id`s for that order, and enqueues `dispatch_order.delay(order_id, excluded_rider_ids=...)` via `transaction.on_commit()`. When the rider's late accept arrives, it sees `offer.status == 'EXPIRED'` (or `order.rider_id is not None`) and immediately returns `409 Conflict` (`OFFER_EXPIRED` or `ORDER_ALREADY_ASSIGNED`).

In both races, the rider is **never** falsely assigned an expired order, and the order is **never** left orphaned.

### 3. How 5-Second Rider Location Writes Scale to 50,000 Orders/Day and Beyond

At **50,000 orders/day** (~0.6 orders/sec average, ~3–5 orders/sec peak), assuming ~1,000–2,000 concurrent active riders pinging every 5 seconds yields **200–400 location writes/sec** (easily peaking near 1,000 writes/sec during dinner rush).

Tomato Live scales this hot path cleanly:
1. **Single-Round-Trip Redis Pipeline:** Each `POST /api/riders/:id/location` executes `GEOADD`, `SET rider:online:<id> 1 EX 60`, `HSET rider:meta:<id>`, and `EXPIRE` in **one network pipeline** (~0.3ms in Redis). All `GEOSEARCH` dispatch queries hit Redis in-memory skip lists — never PostgreSQL spatial scans.
2. **Automatic TTL Expiry + Periodic Geo Pruning:** Heartbeats auto-expire after 60s via Redis native TTL (`rider:online:<id>`). Dispatch verifies liveness with a single batched `MGET`, while Celery Beat (`cleanup_expired_riders`) sweeps stale members from `riders:geo` in chunks of 200 every 30s so the geospatial index stays bounded to online riders only.
3. **Selective Order Pub/Sub Fan-Out:** Only orders currently in `READY` or `PICKED_UP` assigned to that rider receive `location_update` and `eta_update` events over `order:track:<order_id>`. Idle riders never trigger Postgres order updates or Pub/Sub broadcasts.
4. **Non-Blocking Async SSE Streaming:** `GET /api/orders/:id/track` runs as an async Django view on **Uvicorn ASGI** using `redis.asyncio` Pub/Sub, keeping memory per connected tracking client minimal without occupying WSGI/threadpool workers.
5. **Clear Scale-Out Path:** To grow 10×–50× (500k–2.5M orders/day), you simply scale stateless Uvicorn web pods and Celery worker pods horizontally, move the `RiderProfile.last_lat/last_lng` write to a batched Redis Stream flusher, and partition `riders:geo` by city/geohash cell.
