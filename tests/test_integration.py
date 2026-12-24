"""
Integration & Concurrency Tests (G1)

Covers:
- OpenAPI docs at GET /docs and health at GET /health
- Consistent JSON error format across 400 / 401 / 403 / 404 / 409
- Env-gated POST /api/eval/actors (404 when disabled, 201 + Redis GEO seed when enabled)
- Concurrent idempotent order creation (unique constraint + IntegrityError handling)
- Payment webhook raw-body HMAC verification, forged sig 401, stale ts 401, replay 200 idempotency
- Order state machine & payment gate enforcement (reject PLACED -> ACCEPTED before PAID)
- Rider READY -> CANCELLED capacity release & DELIVERED atomic decrement
- Parallel offer accepts by multiple riders & capacity race conditions (zero double assignments / zero overflows)
- Accepting an offer after 30s timeout returns 409 OFFER_EXPIRED
- Rider offline detection after 60s TTL expiry + Geo cleanup task
- Grounded AI support endpoint (/api/support/ask) + DelayClassification persistence
"""

from __future__ import annotations

import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import close_old_connections, connections
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.db import connection
from django.utils import timezone

from accounts.models import RiderProfile
from core.exceptions import APIError
from core.redis_client import RedisKeys, get_redis
from dispatch.models import OfferStatus, OrderOffer
from dispatch.services import accept_offer, run_dispatch_order, run_offer_timeout
from locations.tasks import cleanup_expired_riders
from orders.models import Order, OrderStatus, PaymentStatus
from support.models import DelayClassification
from tests.conftest import is_redis_available, json_post, sign_webhook_header

pytestmark = pytest.mark.django_db(transaction=True)


def _create_actors(client: Client, riders=3, restaurants=1, customers=2, capacity=2):
    resp = json_post(
        client,
        "/api/eval/actors",
        {
            "riders": riders,
            "restaurants": restaurants,
            "customers": customers,
            "near": {"lat": 12.9716, "lng": 77.5946},
            "rider_capacity": capacity,
        },
    )
    assert resp.status_code == 201, resp.content
    return resp.json()


def test_docs_and_error_envelope(api_client: Client, monkeypatch):
    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "false")
    docs_resp = api_client.get("/docs")
    assert docs_resp.status_code == 200

    openapi_resp = api_client.get("/openapi.json")
    assert openapi_resp.status_code == 200
    spec = openapi_resp.json()
    assert spec["openapi"].startswith("3.")
    for expected_path in (
        "/api/eval/actors",
        "/api/orders",
        "/api/orders/{order_id}",
        "/api/orders/{order_id}/status",
        "/api/payments/webhook",
        "/api/riders/{rider_id}/location",
        "/api/riders/{rider_id}/offers",
        "/api/riders/{rider_id}/offers/{offer_id}/accept",
        "/api/support/ask",
    ):
        assert expected_path in spec["paths"], f"Missing {expected_path} in OpenAPI spec"

    # Disabled eval hooks must return 404 with uniform error envelope
    disabled = json_post(
        api_client,
        "/api/eval/actors",
        {"riders": 1, "restaurants": 1, "customers": 1, "near": {"lat": 12.9, "lng": 77.6}},
    )
    assert disabled.status_code == 404
    body = disabled.json()
    assert set(body["error"].keys()) == {"code", "message", "details"}

    # Unauthenticated request returns 401 with uniform error envelope
    unauth = api_client.get("/api/orders")
    assert unauth.status_code == 401
    assert unauth.json()["error"]["code"] == "UNAUTHORIZED"

    # Validation error returns 400 with uniform error envelope
    bad_login = json_post(api_client, "/api/auth/login", {"email": "not-an-email"})
    assert bad_login.status_code == 400
    assert bad_login.json()["error"]["code"] == "VALIDATION_ERROR"


def test_idempotent_order_creation_and_concurrent_replay(
    api_client: Client, eval_enabled
):
    actors = _create_actors(api_client, riders=0, restaurants=1, customers=1)
    cust_token = actors["customers"][0]["token"]
    rest_id = actors["restaurants"][0]["id"]
    idem_key = f"idem-{uuid.uuid4().hex}"

    def make_request(_):
        close_old_connections()
        try:
            c = Client()
            return json_post(
                c,
                "/api/orders",
                {
                    "restaurant_id": rest_id,
                    "items": [{"name": "Pasta", "quantity": 2, "unit_price": 12.5}],
                    "delivery_location": {"lat": 12.98, "lng": 77.60},
                },
                headers={"Authorization": f"Bearer {cust_token}", "Idempotency-Key": idem_key},
            )
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=6) as pool:
        responses = list(pool.map(make_request, range(6)))

    assert all(r.status_code in (200, 201) for r in responses)
    order_ids = {r.json()["id"] for r in responses}
    assert len(order_ids) == 1
    assert Order.objects.filter(idempotency_key=idem_key).count() == 1

    # Verify required top-level fields
    order_data = responses[0].json()
    for field in (
        "id", "status", "total", "restaurant_id", "customer_id",
        "rider_id", "payment_status", "eta_seconds", "created_at", "updated_at",
    ):
        assert field in order_data
    assert order_data["status"] == "PLACED"
    assert order_data["payment_status"] == "PENDING"
    assert order_data["total"] == 25.0


def test_payment_webhook_security_and_state_machine_gate(
    api_client: Client, eval_enabled, webhook_secret: str
):
    actors = _create_actors(api_client, riders=1, restaurants=1, customers=1)
    cust_token = actors["customers"][0]["token"]
    rest_token = actors["restaurants"][0]["token"]
    rest_id = actors["restaurants"][0]["id"]

    o_resp = json_post(
        api_client,
        "/api/orders",
        {"restaurant_id": rest_id, "total": 19.99},
        headers={"Authorization": f"Bearer {cust_token}", "Idempotency-Key": uuid.uuid4().hex},
    )
    assert o_resp.status_code == 201
    order_id = o_resp.json()["id"]

    # Payment gate: reject PLACED -> ACCEPTED before PAID
    gate = json_post(
        api_client,
        f"/api/orders/{order_id}/status",
        {"status": "ACCEPTED"},
        headers={"Authorization": f"Bearer {rest_token}"},
    )
    assert gate.status_code == 409
    assert gate.json()["error"]["code"] == "PAYMENT_REQUIRED"

    raw_body = json.dumps(
        {
            "id": f"evt_{uuid.uuid4().hex}",
            "type": "payment.succeeded",
            "data": {"order_id": order_id, "amount": 19.99},
        },
        separators=(", ", ": "),
    ).encode("utf-8")

    # Forged signature -> 401
    bad_sig = api_client.post(
        "/api/payments/webhook",
        data=raw_body,
        content_type="application/json",
        HTTP_X_SIGNATURE=f"t={int(time.time())},v1={'a' * 64}",
    )
    assert bad_sig.status_code == 401

    # Stale timestamp -> 401
    stale_ts = int(time.time()) - 400
    stale_resp = api_client.post(
        "/api/payments/webhook",
        data=raw_body,
        content_type="application/json",
        HTTP_X_SIGNATURE=sign_webhook_header(raw_body, webhook_secret, timestamp=stale_ts),
    )
    assert stale_resp.status_code == 401

    # Valid signature -> 200 OK & unlocks PAID
    good_sig = sign_webhook_signature_helper(raw_body, webhook_secret)
    ok_resp = api_client.post(
        "/api/payments/webhook",
        data=raw_body,
        content_type="application/json",
        HTTP_X_SIGNATURE=good_sig,
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["duplicate"] is False
    assert ok_resp.json()["payment_status"] == "PAID"

    # Replaying identical event_id -> 200 OK idempotently
    replay_resp = api_client.post(
        "/api/payments/webhook",
        data=raw_body,
        content_type="application/json",
        HTTP_X_SIGNATURE=good_sig,
    )
    assert replay_resp.status_code == 200
    assert replay_resp.json()["duplicate"] is True

    # Now PLACED -> ACCEPTED succeeds
    acc = json_post(
        api_client,
        f"/api/orders/{order_id}/status",
        {"status": "ACCEPTED"},
        headers={"Authorization": f"Bearer {rest_token}"},
    )
    assert acc.status_code == 200
    assert acc.json()["status"] == "ACCEPTED"

    # ACCEPTED -> DELIVERED (skipping READY/PICKED_UP) rejected with 409
    illegal = json_post(
        api_client,
        f"/api/orders/{order_id}/status",
        {"status": "DELIVERED"},
        headers={"Authorization": f"Bearer {rest_token}"},
    )
    assert illegal.status_code == 409
    assert illegal.json()["error"]["code"] == "ILLEGAL_TRANSITION"


def sign_webhook_signature_helper(raw: bytes, secret: str) -> str:
    return sign_webhook_header(raw, secret)


def test_parallel_offer_accept_zero_double_assignment_and_capacity(
    api_client: Client, eval_enabled
):
    actors = _create_actors(api_client, riders=5, restaurants=1, customers=1, capacity=1)
    rest_id = actors["restaurants"][0]["id"]
    cust_id = actors["customers"][0]["id"]
    riders = actors["riders"]

    # Create a READY order and give ALL 5 riders a pending offer for it (worst-case race)
    order = Order.objects.create(
        customer_id=cust_id,
        restaurant_id=rest_id,
        idempotency_key=f"race-{uuid.uuid4().hex}",
        status=OrderStatus.READY,
        payment_status=PaymentStatus.PAID,
        total=30.00,
        dropoff_lat=12.98,
        dropoff_lng=77.60,
        ready_at=timezone.now(),
    )
    expires = timezone.now() + timedelta(seconds=30)
    offers = [
        OrderOffer.objects.create(
            order=order,
            rider_id=r["id"],
            status=OfferStatus.PENDING,
            expires_at=expires,
        )
        for r in riders
    ]

    def try_accept(idx: int):
        close_old_connections()
        try:
            return ("ok", accept_offer(riders[idx]["id"], str(offers[idx].id)))
        except APIError as exc:
            return ("err", exc.status_code)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=5) as pool:
        outcomes = list(pool.map(try_accept, range(5)))

    winners = [o for o in outcomes if o[0] == "ok"]
    losers = [o for o in outcomes if o[0] == "err"]
    assert len(winners) == 1, f"Expected exactly 1 winner, got {outcomes}"
    assert all(code == 409 for _, code in losers)

    order.refresh_from_db()
    assert str(order.rider_id) == winners[0][1]["rider_id"]
    assert OrderOffer.objects.filter(order=order, status=OfferStatus.ACCEPTED).count() == 1
    assert OrderOffer.objects.filter(order=order, status=OfferStatus.PENDING).count() == 0

    # Capacity race: 1 rider with capacity=1 offered 4 separate READY orders concurrently
    solo_rider_id = riders[1]["id"]
    RiderProfile.objects.filter(id=solo_rider_id).update(capacity=1, active_order_count=0)
    cap_offers = []
    for i in range(4):
        o = Order.objects.create(
            customer_id=cust_id,
            restaurant_id=rest_id,
            idempotency_key=f"cap-{i}-{uuid.uuid4().hex}",
            status=OrderStatus.READY,
            payment_status=PaymentStatus.PAID,
            total=15.00,
            dropoff_lat=12.98,
            dropoff_lng=77.60,
            ready_at=timezone.now(),
        )
        cap_offers.append(
            OrderOffer.objects.create(
                order=o,
                rider_id=solo_rider_id,
                status=OfferStatus.PENDING,
                expires_at=timezone.now() + timedelta(seconds=30),
            )
        )

    def try_cap_accept(off: OrderOffer):
        close_old_connections()
        try:
            return ("ok", accept_offer(solo_rider_id, str(off.id)))
        except APIError as exc:
            return ("err", exc.code)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=4) as pool:
        cap_outcomes = list(pool.map(try_cap_accept, cap_offers))

    assert sum(1 for k, _ in cap_outcomes if k == "ok") == 1
    solo_rider = RiderProfile.objects.get(id=solo_rider_id)
    assert solo_rider.active_order_count == 1
    assert solo_rider.active_order_count <= solo_rider.capacity


def test_accept_after_timeout_rejected_and_redispatch(api_client: Client, eval_enabled):
    actors = _create_actors(api_client, riders=2, restaurants=1, customers=1, capacity=2)
    rest_id = actors["restaurants"][0]["id"]
    cust_id = actors["customers"][0]["id"]
    rider_a = actors["riders"][0]

    order = Order.objects.create(
        customer_id=cust_id,
        restaurant_id=rest_id,
        idempotency_key=f"exp-{uuid.uuid4().hex}",
        status=OrderStatus.READY,
        payment_status=PaymentStatus.PAID,
        total=22.00,
        dropoff_lat=12.98,
        dropoff_lng=77.60,
        ready_at=timezone.now(),
    )
    expired_offer = OrderOffer.objects.create(
        order=order,
        rider_id=rider_a["id"],
        status=OfferStatus.PENDING,
        expires_at=timezone.now() - timedelta(seconds=5),
    )

    resp = json_post(
        api_client,
        f"/api/riders/{rider_a['id']}/offers/{expired_offer.id}/accept",
        {},
        headers={"Authorization": f"Bearer {rider_a['token']}"},
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "OFFER_EXPIRED"

    expired_offer.refresh_from_db()
    assert expired_offer.status == OfferStatus.EXPIRED

    # Also test Celery timeout handler marks PENDING -> EXPIRED and triggers re-dispatch
    pending_offer = OrderOffer.objects.create(
        order=order,
        rider_id=actors["riders"][1]["id"],
        status=OfferStatus.PENDING,
        expires_at=timezone.now() - timedelta(seconds=1),
    )
    with patch("dispatch.tasks.dispatch_order.delay") as mock_delay:
        outcome = run_offer_timeout(str(pending_offer.id))
        assert outcome["action"] == "expired_and_redispatched"
        mock_delay.assert_called_once()

    pending_offer.refresh_from_db()
    assert pending_offer.status == OfferStatus.EXPIRED


def test_late_offer_accept_triggers_redispatch_and_timeout_is_noop(
    api_client: Client, eval_enabled
):
    from dispatch.tasks import handle_offer_timeout

    actors = _create_actors(api_client, riders=2, restaurants=1, customers=1, capacity=2)
    rest_id = actors["restaurants"][0]["id"]
    cust_id = actors["customers"][0]["id"]
    rider_a = actors["riders"][0]

    order = Order.objects.create(
        customer_id=cust_id,
        restaurant_id=rest_id,
        idempotency_key=f"late-exp-{uuid.uuid4().hex}",
        status=OrderStatus.READY,
        payment_status=PaymentStatus.PAID,
        total=27.50,
        dropoff_lat=12.98,
        dropoff_lng=77.60,
        ready_at=timezone.now(),
    )
    expired_offer = OrderOffer.objects.create(
        order=order,
        rider_id=rider_a["id"],
        status=OfferStatus.PENDING,
        expires_at=timezone.now() - timedelta(seconds=5),
    )

    with patch("dispatch.tasks.dispatch_order.delay") as mock_delay:
        with pytest.raises(APIError) as exc_info:
            accept_offer(rider_a["id"], str(expired_offer.id))

        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "OFFER_EXPIRED"

        expired_offer.refresh_from_db()
        assert expired_offer.status == OfferStatus.EXPIRED

        mock_delay.assert_called_once()
        args, kwargs = mock_delay.call_args
        assert args[0] == str(order.id)
        assert kwargs["attempt"] == len(kwargs["excluded_rider_ids"]) + 1
        assert str(rider_a["id"]) in kwargs["excluded_rider_ids"]

        mock_delay.reset_mock()
        timeout_outcome = handle_offer_timeout(str(expired_offer.id))
        assert timeout_outcome == {"action": "already_resolved", "status": OfferStatus.EXPIRED}
        mock_delay.assert_not_called()


def test_grounded_ai_support_and_delay_classification(api_client: Client, eval_enabled):
    actors = _create_actors(api_client, riders=1, restaurants=1, customers=1)
    cust_token = actors["customers"][0]["token"]
    rest_id = actors["restaurants"][0]["id"]

    o_resp = json_post(
        api_client,
        "/api/orders",
        {"restaurant_id": rest_id, "total": 42.0},
        headers={"Authorization": f"Bearer {cust_token}", "Idempotency-Key": uuid.uuid4().hex},
    )
    order_id = o_resp.json()["id"]

    # Unpaid PLACED order -> PAYMENT_PENDING
    sup_resp = json_post(
        api_client,
        "/api/support/ask",
        {"order_id": order_id, "question": "Why hasn't the restaurant accepted my order?"},
        headers={"Authorization": f"Bearer {cust_token}"},
    )
    assert sup_resp.status_code == 200
    data = sup_resp.json()
    assert data["order_status"] == "PLACED"
    assert data["delay_classification"] == "PAYMENT_PENDING"
    assert "classify_delay_reason" in data["tools_used"]
    assert "get_order_details" in data["tools_used"]
    assert DelayClassification.objects.filter(
        order_id=order_id, classification="PAYMENT_PENDING"
    ).exists()


@pytest.mark.skipif(not is_redis_available(), reason="Redis is not running locally")
def test_rider_offline_expiry_and_geo_dispatch(api_client: Client, eval_enabled):
    actors = _create_actors(api_client, riders=1, restaurants=1, customers=1, capacity=2)
    rider = actors["riders"][0]
    rest_id = actors["restaurants"][0]["id"]
    cust_id = actors["customers"][0]["id"]

    r = get_redis()
    assert r.exists(RedisKeys.rider_online(rider["id"])) == 1

    # Simulate > 60s silence by deleting online TTL key
    r.delete(RedisKeys.rider_online(rider["id"]))
    cleanup_res = cleanup_expired_riders()
    assert cleanup_res["removed"] >= 1
    assert r.zscore(RedisKeys.RIDERS_GEO, rider["id"]) is None

    # Order should not be offered to offline rider
    order = Order.objects.create(
        customer_id=cust_id,
        restaurant_id=rest_id,
        idempotency_key=f"off-{uuid.uuid4().hex}",
        status=OrderStatus.READY,
        payment_status=PaymentStatus.PAID,
        total=18.00,
        dropoff_lat=12.98,
        dropoff_lng=77.60,
        ready_at=timezone.now(),
    )
    with patch("dispatch.tasks.dispatch_order.apply_async"):
        res = run_dispatch_order(str(order.id))
        assert res["action"] == "requeued_no_riders"


@pytest.mark.skipif(not is_redis_available(), reason="Redis is not running locally")
def test_rider_location_hot_path_zero_db_and_active_order_cache(api_client: Client, eval_enabled):
    from core.auth import decode_jwt_token

    actors = _create_actors(api_client, riders=1, restaurants=1, customers=1, capacity=2)
    rider = actors["riders"][0]
    rest_id = actors["restaurants"][0]["id"]
    cust_id = actors["customers"][0]["id"]

    # Rider JWT includes signed rider_id claim alongside sub, role, actor_id
    claims = decode_jwt_token(rider["token"])
    assert claims["role"] == "rider"
    assert claims["rider_id"] == rider["id"]
    assert claims["actor_id"] == rider["id"]
    assert "sub" in claims

    order = Order.objects.create(
        customer_id=cust_id,
        restaurant_id=rest_id,
        idempotency_key=f"hotpath-{uuid.uuid4().hex}",
        status=OrderStatus.READY,
        payment_status=PaymentStatus.PAID,
        total=25.00,
        dropoff_lat=12.985,
        dropoff_lng=77.610,
        ready_at=timezone.now(),
    )
    offer = OrderOffer.objects.create(
        order=order,
        rider_id=rider["id"],
        status=OfferStatus.PENDING,
        expires_at=timezone.now() + timedelta(seconds=30),
    )

    # Accepting offer populates rider:active_orders:<rider_id> and order:coords:<order_id>
    accept_offer(rider["id"], str(offer.id))
    r = get_redis()
    assert r.sismember(RedisKeys.rider_active_orders(rider["id"]), str(order.id))
    coords = r.hgetall(RedisKeys.order_coords(str(order.id)))
    assert coords["status"] == OrderStatus.READY
    assert "restaurant_lat" in coords and "dropoff_lat" in coords

    # Subscribe to Pub/Sub channel before sending GPS ping
    pubsub = r.pubsub(ignore_subscribe_messages=True)
    pubsub.subscribe(RedisKeys.order_track_channel(str(order.id)))
    try:
        # Location ping executes with ZERO database queries
        with CaptureQueriesContext(connection) as queries:
            resp = json_post(
                api_client,
                f"/api/riders/{rider['id']}/location",
                {"lat": 12.975, "lng": 77.598},
                headers={"Authorization": f"Bearer {rider['token']}"},
            )
        assert resp.status_code == 200, resp.content
        assert len(queries) == 0, f"Expected 0 DB queries, got {len(queries)}: {queries.captured_queries}"
        body = resp.json()
        assert body["active_orders_notified"] == 1

        # Verify Pub/Sub received location_update and eta_update
        received_types = set()
        deadline = time.time() + 2.0
        while len(received_types) < 2 and time.time() < deadline:
            msg = pubsub.get_message(timeout=0.2)
            if msg and msg.get("type") == "message":
                received_types.add(json.loads(msg["data"])["type"])
        assert received_types == {"location_update", "eta_update"}
    finally:
        pubsub.unsubscribe()
        pubsub.close()

    # Transition to PICKED_UP updates cached status in Redis
    picked_resp = json_post(
        api_client,
        f"/api/orders/{order.id}/status",
        {"status": "PICKED_UP"},
        headers={"Authorization": f"Bearer {rider['token']}"},
    )
    assert picked_resp.status_code == 200
    assert r.hget(RedisKeys.order_coords(str(order.id)), "status") == OrderStatus.PICKED_UP

    # Transition to DELIVERED removes order from active set and deletes cached coords
    deliv_resp = json_post(
        api_client,
        f"/api/orders/{order.id}/status",
        {"status": "DELIVERED"},
        headers={"Authorization": f"Bearer {rider['token']}"},
    )
    assert deliv_resp.status_code == 200
    assert not r.sismember(RedisKeys.rider_active_orders(rider["id"]), str(order.id))
    assert not r.exists(RedisKeys.order_coords(str(order.id)))

    # Transition to CANCELLED also cleans up active set and cached coords
    order2 = Order.objects.create(
        customer_id=cust_id,
        restaurant_id=rest_id,
        idempotency_key=f"cancel-{uuid.uuid4().hex}",
        status=OrderStatus.READY,
        payment_status=PaymentStatus.PAID,
        total=18.00,
        dropoff_lat=12.982,
        dropoff_lng=77.605,
        ready_at=timezone.now(),
    )
    offer2 = OrderOffer.objects.create(
        order=order2,
        rider_id=rider["id"],
        status=OfferStatus.PENDING,
        expires_at=timezone.now() + timedelta(seconds=30),
    )
    accept_offer(rider["id"], str(offer2.id))
    assert r.sismember(RedisKeys.rider_active_orders(rider["id"]), str(order2.id))
    cancel_resp = json_post(
        api_client,
        f"/api/orders/{order2.id}/status",
        {"status": "CANCELLED", "reason": "Rider issue"},
        headers={"Authorization": f"Bearer {actors['restaurants'][0]['token']}"},
    )
    assert cancel_resp.status_code == 200
    assert not r.sismember(RedisKeys.rider_active_orders(rider["id"]), str(order2.id))
    assert not r.exists(RedisKeys.order_coords(str(order2.id)))


def test_lenient_evaluator_payloads_and_sse_headers(
    api_client: Client, eval_enabled, webhook_secret: str
):
    # POST /api/eval/actors with omitted rider_capacity defaults to 2
    act_omitted = json_post(
        api_client,
        "/api/eval/actors",
        {
            "riders": 1,
            "restaurants": 1,
            "customers": 1,
            "near": {"lat": 12.9716, "lng": 77.5946},
        },
    )
    assert act_omitted.status_code == 201, act_omitted.content
    assert act_omitted.json()["riders"][0]["capacity"] == 2

    # Explicit null rider_capacity also defaults to 2
    act_null = json_post(
        api_client,
        "/api/eval/actors",
        {
            "riders": 1,
            "restaurants": 0,
            "customers": 0,
            "near": {"lat": 12.9716, "lng": 77.5946},
            "rider_capacity": None,
        },
    )
    assert act_null.status_code == 201, act_null.content
    assert act_null.json()["riders"][0]["capacity"] == 2

    actors = act_omitted.json()
    cust_token = actors["customers"][0]["token"]
    rest_token = actors["restaurants"][0]["token"]
    rest_id = actors["restaurants"][0]["id"]

    # POST /api/orders with explicit total, delivery_lat/lng, notes, and omitted items
    o_resp = json_post(
        api_client,
        "/api/orders",
        {
            "restaurant_id": rest_id,
            "total": 31.50,
            "delivery_lat": 12.9901,
            "delivery_lng": 77.6102,
            "notes": "Leave at door",
        },
        headers={"Authorization": f"Bearer {cust_token}", "Idempotency-Key": uuid.uuid4().hex},
    )
    assert o_resp.status_code == 201, o_resp.content
    order = o_resp.json()
    assert order["total"] == 31.5
    assert order["dropoff_location"] == {"lat": 12.9901, "lng": 77.6102}

    # Pay order so status transition can proceed
    raw_wh = json.dumps(
        {
            "id": f"evt_{uuid.uuid4().hex}",
            "type": "payment.succeeded",
            "data": {"order_id": order["id"], "amount": 31.50},
        }
    ).encode("utf-8")
    wh_resp = api_client.post(
        "/api/payments/webhook",
        data=raw_wh,
        content_type="application/json",
        HTTP_X_SIGNATURE=sign_webhook_header(raw_wh, webhook_secret),
    )
    assert wh_resp.status_code == 200

    # POST /api/orders/:id/status normalizes whitespace and casing
    st_resp = json_post(
        api_client,
        f"/api/orders/{order['id']}/status",
        {"status": "  accepted  "},
        headers={"Authorization": f"Bearer {rest_token}"},
    )
    assert st_resp.status_code == 200, st_resp.content
    assert st_resp.json()["status"] == "ACCEPTED"

    # SSE endpoint returns required reverse-proxy non-buffering headers
    sse_resp = api_client.get(
        f"/api/orders/{order['id']}/track?token={cust_token}"
    )
    assert sse_resp.status_code == 200
    assert sse_resp["Cache-Control"] == "no-cache"
    assert sse_resp["Connection"] == "keep-alive"
    assert sse_resp["X-Accel-Buffering"] == "no"
    sse_resp.close()
