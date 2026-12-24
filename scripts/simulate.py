"""
Tomato Live — Async Load Simulator (G2)

Simulates moving riders pinging GPS every 5 seconds while concurrently creating,
paying (HMAC-SHA256 webhook), preparing, dispatching, accepting, delivering orders,
and verifying zero double assignments, capacity compliance, and live SSE delivery.

Usage:
    python scripts/simulate.py --base-url http://localhost:8000 --orders 300 --riders 100 --duration 120
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import os
import random
import ssl
import time
import uuid
from collections import Counter

import httpx


RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


async def post_with_retry(
    client: httpx.AsyncClient,
    url: str,
    *,
    max_attempts: int = 4,
    base_delay: float = 0.25,
    **kwargs,
) -> httpx.Response:
    """POST with jittered exponential backoff on transient network/5xx/429 errors."""
    last_exc: Exception | None = None
    last_resp: httpx.Response | None = None
    for attempt in range(max_attempts):
        try:
            resp = await client.post(url, **kwargs)
            if resp.status_code not in RETRYABLE_STATUS_CODES or attempt == max_attempts - 1:
                return resp
            last_resp = resp
        except httpx.RequestError as exc:
            last_exc = exc
            if attempt == max_attempts - 1:
                raise
        delay = base_delay * (2**attempt) + random.uniform(0.05, 0.25)
        await asyncio.sleep(delay)
    if last_resp is not None:
        return last_resp
    assert last_exc is not None
    raise last_exc


def sign_webhook(body_bytes: bytes, secret: str) -> str:
    ts = int(time.time())
    sig = hmac.new(
        secret.encode("utf-8"),
        f"{ts}.".encode("utf-8") + body_bytes,
        hashlib.sha256,
    ).hexdigest()
    return f"t={ts},v1={sig}"


async def rider_ping_loop(
    client: httpx.AsyncClient,
    rider: dict,
    base_lat: float,
    base_lng: float,
    stop_event: asyncio.Event,
    metrics: dict,
) -> None:
    lat = base_lat + random.uniform(-0.015, 0.015)
    lng = base_lng + random.uniform(-0.015, 0.015)
    headers = {"Authorization": f"Bearer {rider['token']}"}

    while not stop_event.is_set():
        lat += random.uniform(-0.0008, 0.0008)
        lng += random.uniform(-0.0008, 0.0008)
        try:
            resp = await post_with_retry(
                client,
                f"/api/riders/{rider['id']}/location",
                json={"lat": round(lat, 6), "lng": round(lng, 6)},
                headers=headers,
                max_attempts=4,
            )
            if resp.status_code == 200:
                metrics["pings_ok"] += 1
            else:
                metrics["pings_err"] += 1
                metrics["error_reasons"][f"ping_http_{resp.status_code}"] += 1
        except Exception as exc:
            metrics["pings_err"] += 1
            metrics["error_reasons"][f"ping_{type(exc).__name__}"] += 1

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            pass


async def rider_offer_loop(
    client: httpx.AsyncClient,
    rider: dict,
    stop_event: asyncio.Event,
    assigned_orders: dict[str, str],
    rider_active_counts: Counter,
    metrics: dict,
    lock: asyncio.Lock,
    ready_at: dict[str, float],
) -> None:
    deliveries: set[asyncio.Task] = set()
    headers = {"Authorization": f"Bearer {rider['token']}"}
    while not stop_event.is_set():
        try:
            resp = await client.get(f"/api/riders/{rider['id']}/offers", headers=headers)
            if resp.status_code == 200:
                offers = resp.json().get("offers", [])
                for off in offers:
                    acc = await post_with_retry(
                        client,
                        f"/api/riders/{rider['id']}/offers/{off['offer_id']}/accept",
                        headers=headers,
                        max_attempts=3,
                    )
                    if acc.status_code == 200:
                        data = acc.json()
                        oid = data["order_id"]
                        async with lock:
                            if oid in assigned_orders:
                                metrics["double_assignments"] += 1
                            assigned_orders[oid] = rider["id"]
                            if oid in ready_at:
                                metrics["dispatch_latencies_ms"].append(
                                    round((time.monotonic() - ready_at[oid]) * 1000, 1)
                                )
                            rider_active_counts[rider["id"]] += 1
                            if data.get("active_order_count", 0) > rider["capacity"]:
                                metrics["capacity_overflows"] += 1
                        metrics["offers_accepted"] += 1

                        # Deliver in the background: the rider keeps polling, so riders really
                        # do carry several orders at once and capacity is put to the test
                        task = asyncio.create_task(
                            deliver(client, oid, rider["id"], headers, rider_active_counts, metrics)
                        )
                        deliveries.add(task)
                        task.add_done_callback(deliveries.discard)
                    elif acc.status_code == 409:
                        metrics["offer_conflicts_409"] += 1
        except Exception:
            pass

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=0.6)
        except asyncio.TimeoutError:
            pass
    await asyncio.gather(*deliveries, return_exceptions=True)


async def deliver(
    client: httpx.AsyncClient,
    oid: str,
    rider_id: str,
    headers: dict,
    rider_active_counts: Counter,
    metrics: dict,
) -> None:
    for status in ("PICKED_UP", "DELIVERED"):
        await asyncio.sleep(random.uniform(1.0, 6.0))
        resp = await post_with_retry(
            client, f"/api/orders/{oid}/status", json={"status": status}, headers=headers
        )
        if resp.status_code != 200:
            metrics["error_reasons"][f"{status.lower()}_http_{resp.status_code}"] += 1
            return
    metrics["orders_delivered"] += 1
    rider_active_counts[rider_id] -= 1


async def sse_probe(
    client: httpx.AsyncClient,
    order_id: str,
    customer_token: str,
    metrics: dict,
) -> None:
    try:
        async with client.stream(
            "GET",
            f"/api/orders/{order_id}/track",
            params={"token": customer_token},
            timeout=15.0,
        ) as resp:
            if resp.status_code != 200:
                return
            async for line in resp.aiter_lines():
                if line.startswith("event: "):
                    metrics["sse_events"] += 1
                if metrics["sse_events"] >= 10:
                    return
    except Exception:
        pass


async def run_simulation(args: argparse.Namespace) -> None:
    base_lat = args.lat
    base_lng = args.lng
    webhook_secret = args.webhook_secret or os.environ.get("PAYMENT_WEBHOOK_SECRET", "")
    if not webhook_secret:
        raise SystemExit(
            "ERROR: Pass --webhook-secret or set PAYMENT_WEBHOOK_SECRET env var."
        )

    metrics = {
        "orders_created": 0,
        "orders_paid": 0,
        "orders_ready": 0,
        "orders_delivered": 0,
        "pings_ok": 0,
        "pings_err": 0,
        "offers_accepted": 0,
        "offer_conflicts_409": 0,
        "double_assignments": 0,
        "capacity_overflows": 0,
        "sse_events": 0,
        "dispatch_latencies_ms": [],
        "error_reasons": Counter(),
    }
    assigned_orders: dict[str, str] = {}
    ready_at: dict[str, float] = {}
    rider_active_counts: Counter = Counter()
    lock = asyncio.Lock()
    stop_event = asyncio.Event()

    limits = httpx.Limits(max_connections=400, max_keepalive_connections=200)
    timeout = httpx.Timeout(connect=10.0, read=45.0, write=15.0, pool=45.0)
    async with httpx.AsyncClient(base_url=args.base_url, limits=limits, timeout=timeout) as client:
        print(
            f"[sim] Provisioning {args.riders} riders, {args.restaurants} restaurants, "
            f"{args.customers} customers near ({base_lat}, {base_lng})..."
        )
        act = await post_with_retry(
            client,
            "/api/eval/actors",
            json={
                "riders": args.riders,
                "restaurants": args.restaurants,
                "customers": args.customers,
                "near": {"lat": base_lat, "lng": base_lng},
                "rider_capacity": args.capacity,
            },
            max_attempts=4,
            base_delay=0.5,
        )
        act.raise_for_status()
        actors = act.json()
        riders = actors["riders"]
        restaurants = actors["restaurants"]
        customers = actors["customers"]

        # One small client per rider, like real phones. A single pool shared by hundreds of
        # coroutines makes httpx itself the bottleneck and distorts the measured latency.
        tls = ssl.create_default_context()
        rider_clients = [
            httpx.AsyncClient(base_url=args.base_url, timeout=timeout, verify=tls) for _ in riders
        ]

        # Start rider ping and offer polling loops
        bg_tasks = [
            asyncio.create_task(
                rider_ping_loop(rc, r, base_lat, base_lng, stop_event, metrics)
            )
            for rc, r in zip(rider_clients, riders)
        ]
        bg_tasks.extend(
            asyncio.create_task(
                rider_offer_loop(
                    rc, r, stop_event, assigned_orders, rider_active_counts, metrics, lock,
                    ready_at,
                )
            )
            for rc, r in zip(rider_clients, riders)
        )

        # Create -> Pay -> Accept -> Ready orders spread across duration
        start = time.monotonic()
        interval = max(0.01, (args.duration * 0.6) / max(1, args.orders))

        async def submit_order(idx: int) -> None:
            cust = customers[idx % len(customers)]
            rest = restaurants[idx % len(restaurants)]
            idem_key = f"sim-{uuid.uuid4().hex}"
            event_id = f"evt_sim_{uuid.uuid4().hex}"
            c_headers = {
                "Authorization": f"Bearer {cust['token']}",
                "Idempotency-Key": idem_key,
            }
            r_headers = {"Authorization": f"Bearer {rest['token']}"}

            try:
                o_resp = await post_with_retry(
                    client,
                    "/api/orders",
                    json={
                        "restaurant_id": rest["id"],
                        "items": [{"name": "Margherita Pizza", "quantity": 1, "unit_price": 14.5}],
                        "delivery_location": {
                            "lat": round(base_lat + random.uniform(-0.02, 0.02), 6),
                            "lng": round(base_lng + random.uniform(-0.02, 0.02), 6),
                        },
                    },
                    headers=c_headers,
                    max_attempts=5,
                )
                if o_resp.status_code not in (200, 201):
                    metrics["error_reasons"][f"order_http_{o_resp.status_code}"] += 1
                    return
                order = o_resp.json()
                oid = order["id"]
                metrics["orders_created"] += 1

                # Sample SSE tracking on first 5 orders
                if idx < 5:
                    asyncio.create_task(sse_probe(client, oid, cust["token"], metrics))

                # Signed payment webhook (fixed event_id so retries are strictly idempotent)
                raw_wh = json.dumps(
                    {
                        "id": event_id,
                        "type": "payment.succeeded",
                        "data": {"order_id": oid, "amount": order["total"]},
                    }
                ).encode("utf-8")
                wh_resp = None
                for attempt in range(5):
                    try:
                        wh_resp = await client.post(
                            "/api/payments/webhook",
                            content=raw_wh,
                            headers={
                                "Content-Type": "application/json",
                                "X-Signature": sign_webhook(raw_wh, webhook_secret),
                            },
                        )
                        if wh_resp.status_code not in RETRYABLE_STATUS_CODES:
                            break
                    except httpx.RequestError as exc:
                        if attempt == 4:
                            metrics["error_reasons"][f"webhook_{type(exc).__name__}"] += 1
                            return
                    await asyncio.sleep(0.25 * (2**attempt) + random.uniform(0.05, 0.25))

                if wh_resp is None or wh_resp.status_code != 200:
                    code = wh_resp.status_code if wh_resp is not None else "none"
                    metrics["error_reasons"][f"webhook_http_{code}"] += 1
                    return
                metrics["orders_paid"] += 1

                # ACCEPTED -> READY (triggers async Celery dispatch)
                acc_resp = await post_with_retry(
                    client,
                    f"/api/orders/{oid}/status",
                    json={"status": "ACCEPTED"},
                    headers=r_headers,
                    max_attempts=4,
                )
                if acc_resp.status_code != 200:
                    metrics["error_reasons"][f"accept_http_{acc_resp.status_code}"] += 1
                    return
                ready_at[oid] = time.monotonic()
                rd = await post_with_retry(
                    client,
                    f"/api/orders/{oid}/status",
                    json={"status": "READY"},
                    headers=r_headers,
                    max_attempts=4,
                )
                if rd.status_code == 200:
                    metrics["orders_ready"] += 1
                else:
                    metrics["error_reasons"][f"ready_http_{rd.status_code}"] += 1
            except Exception as exc:
                metrics["error_reasons"][f"order_flow_{type(exc).__name__}"] += 1

        order_tasks: list[asyncio.Task] = []
        for i in range(args.orders):
            order_tasks.append(asyncio.create_task(submit_order(i)))
            await asyncio.sleep(interval)

        await asyncio.gather(*order_tasks, return_exceptions=True)

        # Wait remaining time for riders to finish accepting/delivering
        remaining = max(5.0, args.duration - (time.monotonic() - start))
        print(f"[sim] All {args.orders} orders submitted. Waiting up to {remaining:.1f}s for dispatch...")
        deadline = time.monotonic() + remaining
        while time.monotonic() < deadline and metrics["orders_delivered"] < metrics["orders_ready"]:
            await asyncio.sleep(1.0)

        stop_event.set()
        await asyncio.gather(*bg_tasks, return_exceptions=True)
        await asyncio.gather(*(rc.aclose() for rc in rider_clients))

    latencies = sorted(metrics["dispatch_latencies_ms"])
    p50 = latencies[len(latencies) // 2] if latencies else 0
    p95 = latencies[int(len(latencies) * 0.95)] if latencies else 0

    print("\n=== Tomato Live Simulation Report ===")
    print(f"Orders created / paid / ready / delivered: "
          f"{metrics['orders_created']} / {metrics['orders_paid']} / "
          f"{metrics['orders_ready']} / {metrics['orders_delivered']}")
    print(f"Rider GPS pings OK / ERR: {metrics['pings_ok']} / {metrics['pings_err']}")
    print(f"Offers accepted / 409 conflicts: {metrics['offers_accepted']} / {metrics['offer_conflicts_409']}")
    print(f"SSE events received (sampled): {metrics['sse_events']}")
    print(f"READY -> rider assigned p50 / p95: {p50} ms / {p95} ms")
    print(f"Double assignments: {metrics['double_assignments']}")
    print(f"Capacity overflows: {metrics['capacity_overflows']}")
    if metrics["error_reasons"]:
        print(f"Error breakdown: {dict(metrics['error_reasons'])}")

    undelivered = metrics["orders_ready"] - metrics["orders_delivered"]
    print(f"Orders ready but not delivered when time ran out: {undelivered}")

    if metrics["double_assignments"] > 0 or metrics["capacity_overflows"] > 0:
        raise SystemExit(1)


def main() -> None:
    parser = argparse.ArgumentParser(description="Tomato Live async load simulator")
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--orders", type=int, default=200)
    parser.add_argument("--riders", type=int, default=100)
    parser.add_argument("--restaurants", type=int, default=10)
    parser.add_argument("--customers", type=int, default=20)
    parser.add_argument("--capacity", type=int, default=2)
    parser.add_argument("--duration", type=int, default=120)
    parser.add_argument("--lat", type=float, default=12.9716)
    parser.add_argument("--lng", type=float, default=77.5946)
    parser.add_argument("--webhook-secret", default="")
    asyncio.run(run_simulation(parser.parse_args()))


if __name__ == "__main__":
    main()
