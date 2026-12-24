"""Regression tests for gaps found while auditing the service against the brief."""

from __future__ import annotations

import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.db import close_old_connections, connections
from django.utils import timezone

from accounts.models import RiderProfile, User
from core.auth import create_jwt_token
from core.exceptions import APIError
from core.redis_client import RedisKeys, get_redis
from dispatch.models import OfferStatus, OrderOffer
from dispatch.services import accept_offer, run_dispatch_order, run_dispatch_sweep
from orders.models import Order, OrderEvent, OrderStatus, PaymentStatus
from support.services import _is_grounded
from tests.conftest import is_redis_available, json_post, sign_webhook_header
from tests.test_integration import _create_actors

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(not is_redis_available(), reason="Redis is not running locally"),
]


@pytest.fixture(autouse=True)
def clean_geo():
    get_redis().delete(RedisKeys.RIDERS_GEO, RedisKeys.READY_ORDERS_GEO)


@pytest.fixture
def no_queue():
    with (
        patch("dispatch.tasks.dispatch_order.apply_async") as apply_async,
        patch("dispatch.tasks.dispatch_order.delay") as delay,
        patch("dispatch.tasks.handle_offer_timeout.apply_async"),
    ):
        yield type("Q", (), {"apply_async": apply_async, "delay": delay})


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def admin_token() -> str:
    admin = User.objects.create_superuser(email=f"{uuid.uuid4().hex}@t.io", password="secret-pw")
    return create_jwt_token(str(admin.id), "admin", admin.email)


def ready_order(actors: dict, **kw) -> Order:
    fields = {
        "customer_id": actors["customers"][0]["id"],
        "restaurant_id": actors["restaurants"][0]["id"],
        "idempotency_key": uuid.uuid4().hex,
        "status": OrderStatus.READY,
        "payment_status": PaymentStatus.PAID,
        "total": 20,
        "dropoff_lat": 12.98,
        "dropoff_lng": 77.60,
        "ready_at": timezone.now(),
    }
    return Order.objects.create(**{**fields, **kw})


# --- API -------------------------------------------------------------------------------


def test_malformed_ids_and_values_are_client_errors(api_client, eval_enabled):
    a = _create_actors(api_client, riders=1)
    cust, rest, rider = a["customers"][0], a["restaurants"][0], a["riders"][0]
    get = lambda p, t: api_client.get(p, HTTP_AUTHORIZATION=f"Bearer {t}")  # noqa: E731
    body = {"restaurant_id": rest["id"], "total": 5}
    idem = lambda k: {**auth(cust["token"]), "Idempotency-Key": k}  # noqa: E731
    responses = [
        get("/api/orders/nope", cust["token"]),
        get("/api/orders/nope/track", cust["token"]),
        json_post(api_client, "/api/orders/nope/status", {"status": "READY"}, auth(rest["token"])),
        json_post(api_client, f"/api/riders/{rider['id']}/offers/nope/accept", {}, auth(rider["token"])),
        json_post(api_client, "/api/support/ask", {"order_id": "nope", "question": "?"}, auth(cust["token"])),
        json_post(api_client, "/api/orders", {**body, "restaurant_id": "nope"}, idem("a")),
        json_post(api_client, "/api/orders", body, idem("k" * 201)),
        json_post(api_client, "/api/orders", {**body, "delivery_address": "\x00"}, idem("b")),
        json_post(api_client, f"/api/riders/{rider['id']}/location", {"lat": 88, "lng": 1}, auth(rider["token"])),
    ]
    for r in responses:
        assert r.status_code in (400, 404), (r.status_code, r.content)
        assert set(r.json()["error"]) == {"code", "message", "details"}


def test_admin_cannot_be_self_registered(api_client, monkeypatch):
    body = {"email": "boss@t.io", "password": "secret-pw", "name": "Boss"}
    assert json_post(api_client, "/api/auth/register", {**body, "role": "admin"}).status_code == 400

    # An account that already uses the address is never promoted
    assert json_post(api_client, "/api/auth/register", {**body, "role": "customer"}).status_code == 201
    monkeypatch.setenv("ADMIN_EMAIL", "boss@t.io")
    monkeypatch.setenv("ADMIN_PASSWORD", "another-pw")
    call_command("ensure_admin")
    assert User.objects.get(email="boss@t.io").role == "customer"

    monkeypatch.setenv("ADMIN_EMAIL", "real-boss@t.io")
    call_command("ensure_admin")
    call_command("ensure_admin")
    login = json_post(api_client, "/api/auth/login", {"email": "real-boss@t.io", "password": "another-pw"})
    assert login.json()["user"]["role"] == "admin"

    User.objects.filter(email="real-boss@t.io").update(is_active=False)
    login = json_post(api_client, "/api/auth/login", {"email": "real-boss@t.io", "password": "another-pw"})
    assert login.status_code == 401


def test_demo_logins_follow_the_eval_flag(api_client, monkeypatch):
    def login(role):
        body = {"email": f"{role}@tomato-live.example", "password": "tomato-demo-2026"}
        return json_post(api_client, "/api/auth/login", body)

    roles = ("customer", "restaurant", "rider", "admin")
    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "false")
    call_command("ensure_demo_accounts")
    assert [login(r).status_code for r in roles] == [401] * 4

    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "true")
    call_command("ensure_demo_accounts")
    call_command("ensure_demo_accounts")
    users = {r: login(r).json()["user"] for r in roles}
    assert all(users[r]["role"] == r for r in roles)
    assert users["restaurant"]["actor_id"] and users["rider"]["actor_id"]

    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "false")
    call_command("ensure_demo_accounts")
    assert [login(r).status_code for r in roles] == [401] * 4


def test_home_page_leads_to_the_docs(api_client):
    r = api_client.get("/")
    assert (r.status_code, r["Location"]) == (302, "/docs")


def test_stranger_cannot_probe_order_status(api_client, eval_enabled):
    a = _create_actors(api_client, riders=0, customers=2)
    order = ready_order(a)
    r = json_post(api_client, f"/api/orders/{order.id}/status", {"status": "DELIVERED"}, auth(a["customers"][1]["token"]))
    assert r.status_code == 403
    r = json_post(api_client, f"/api/orders/{order.id}/status", {"status": "PICKED_UP"}, auth(admin_token()))
    assert r.json()["error"]["code"] == "RIDER_NOT_ASSIGNED"


def test_openapi_documents_the_contract(api_client):
    spec = api_client.get("/openapi.json").json()["paths"]
    assert "/api/orders/{order_id}/track" in spec
    assert [p["name"] for p in spec["/api/orders"]["post"]["parameters"]] == ["Idempotency-Key"]
    assert "requestBody" in spec["/api/payments/webhook"]["post"]


def test_browser_may_send_idempotency_key(api_client):
    r = api_client.options(
        "/api/orders",
        HTTP_ORIGIN="https://app.example",
        HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
        HTTP_ACCESS_CONTROL_REQUEST_HEADERS="idempotency-key",
    )
    assert "idempotency-key" in r["Access-Control-Allow-Headers"]


def test_webhook_amount_must_match_total(api_client, eval_enabled, webhook_secret):
    order = ready_order(_create_actors(api_client, riders=0), status=OrderStatus.PLACED, payment_status=PaymentStatus.PENDING)

    def send(amount):
        raw = json.dumps(
            {"id": "evt_amount", "type": "payment.succeeded", "data": {"order_id": str(order.id), "amount": amount}}
        ).encode()
        return api_client.post(
            "/api/payments/webhook", raw, content_type="application/json",
            HTTP_X_SIGNATURE=sign_webhook_header(raw, webhook_secret),
        )

    assert send(1).json()["error"]["code"] == "AMOUNT_MISMATCH"
    assert send(float("nan")).status_code == 400
    order.refresh_from_db()
    assert order.payment_status == PaymentStatus.PENDING
    assert send(20.0).json()["payment_status"] == "PAID"  # a rejected event is not "processed"


# --- Dispatch --------------------------------------------------------------------------


def test_only_rider_is_asked_again_after_missing_the_window(api_client, eval_enabled, no_queue):
    order = ready_order(_create_actors(api_client, riders=1))
    first = run_dispatch_order(str(order.id))
    assert first["action"] == "offer_created"
    OrderOffer.objects.update(status=OfferStatus.EXPIRED)
    again = run_dispatch_order(str(order.id), attempt=2, excluded_rider_ids=[first["rider_id"]])
    assert again["action"] == "offer_created"

    # ...but a rider who said no is left alone for a while
    OrderOffer.objects.filter(id=again["offer_id"]).update(status=OfferStatus.REJECTED)
    assert run_dispatch_order(str(order.id))["action"] == "requeued_no_riders"


def test_sweep_rescues_orders_whose_tasks_were_lost(api_client, eval_enabled, no_queue, settings):
    a = _create_actors(api_client, riders=1)
    old = timezone.now() - timedelta(minutes=5)
    lapsed, forgotten = ready_order(a, ready_at=old), ready_order(a, ready_at=old)
    offer = OrderOffer.objects.create(order=lapsed, rider_id=a["riders"][0]["id"], expires_at=old)
    held = ready_order(a, ready_at=old)
    OrderOffer.objects.create(order=held, rider_id=a["riders"][0]["id"], expires_at=timezone.now() + timedelta(seconds=20))

    run_dispatch_sweep()

    offer.refresh_from_db()
    assert offer.status == OfferStatus.EXPIRED
    sent = {c.args[0] for c in no_queue.delay.call_args_list}
    assert sent == {str(lapsed.id), str(forgotten.id)}

    # Running out of quick retries is not the end of the order
    RiderProfile.objects.update(active_order_count=2)
    last = run_dispatch_order(str(forgotten.id), attempt=settings.DISPATCH_MAX_ATTEMPTS)
    assert last["action"] == "left_for_sweep"
    no_queue.apply_async.assert_not_called()


def test_abandoned_order_stops_taking_riders_and_is_flagged_to_ops(
    api_client, eval_enabled, no_queue
):
    a = _create_actors(api_client, riders=1)
    order = ready_order(a, ready_at=timezone.now() - timedelta(minutes=11))
    assert run_dispatch_sweep()["orders_redispatched"] == 0
    assert run_dispatch_order(str(order.id))["action"] == "escalated_to_ops"
    assert not OrderOffer.objects.exists()

    report = api_client.get(
        "/api/support/delays", HTTP_AUTHORIZATION=f"Bearer {admin_token()}"
    ).json()
    assert "operations team" in report["orders"][0]["reason"]


def test_parallel_dispatch_never_over_offers_a_rider(api_client, eval_enabled, no_queue):
    a = _create_actors(api_client, riders=2, capacity=2)
    orders = [ready_order(a) for _ in range(8)]

    def dispatch(order):
        close_old_connections()
        try:
            return run_dispatch_order(str(order.id))["action"]
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=8) as pool:
        actions = list(pool.map(dispatch, orders))
    assert actions.count("offer_created") == 4, actions
    for rider in a["riders"]:
        assert OrderOffer.objects.filter(rider_id=rider["id"]).count() == 2


def test_spare_capacity_is_used_when_nobody_is_idle(api_client, eval_enabled, no_queue):
    a = _create_actors(api_client, riders=1, capacity=2)
    rider_id = a["riders"][0]["id"]
    ready_order(a, rider_id=rider_id, dropoff_lat=13.02)  # far north
    RiderProfile.objects.filter(id=rider_id).update(active_order_count=1)
    south = ready_order(a, dropoff_lat=12.92)  # opposite way: not a batch, still carryable
    out = run_dispatch_order(str(south.id))
    assert (out["action"], out["batched"]) == ("offer_created", False)


def test_free_rider_found_behind_a_crowd_of_busy_ones(api_client, eval_enabled, no_queue):
    a = _create_actors(api_client, riders=130, capacity=1)
    RiderProfile.objects.update(active_order_count=1)
    free = a["riders"][0]["id"]
    RiderProfile.objects.filter(id=free).update(active_order_count=0)
    get_redis().geoadd(RedisKeys.RIDERS_GEO, (77.5946, 12.9916, free))  # ~2 km out
    get_redis().geoadd(RedisKeys.RIDERS_GEO, (77.5946, 12.9716, "not-a-uuid"))
    get_redis().set(RedisKeys.rider_online("not-a-uuid"), "1", ex=30)
    assert run_dispatch_order(str(ready_order(a).id))["rider_id"] == free


def test_full_rider_accepting_frees_the_order_at_once(api_client, eval_enabled, no_queue):
    a = _create_actors(api_client, riders=1, capacity=1)
    rider_id = a["riders"][0]["id"]
    order = ready_order(a)
    offer = OrderOffer.objects.create(order=order, rider_id=rider_id, expires_at=timezone.now() + timedelta(seconds=30))
    RiderProfile.objects.filter(id=rider_id).update(active_order_count=1)
    with pytest.raises(APIError) as exc:
        accept_offer(rider_id, str(offer.id))
    assert exc.value.code == "CAPACITY_EXCEEDED"
    offer.refresh_from_db()
    assert offer.status == OfferStatus.SUPERSEDED
    no_queue.delay.assert_called_once()


# --- Tracking --------------------------------------------------------------------------


async def _frames(order: Order, claims: dict, count: int, before_snapshot=None) -> list[str]:
    from tracking import views

    real = views.load_snapshot

    async def snapshot(*args):
        data = await real(*args)
        if before_snapshot:
            before_snapshot()
        return data

    out = []
    with patch.object(views, "load_snapshot", snapshot):
        stream = views._sse_event_stream(str(order.id), claims)
        async for frame in stream:
            out.append(frame.split("\n")[0])
            if len(out) >= count:
                break
        await stream.aclose()
    return out


def test_event_published_during_connect_is_not_lost_and_stream_ends(api_client, eval_enabled):
    from asgiref.sync import async_to_sync

    from core.redis_client import publish_tracking_event

    a = _create_actors(api_client, riders=0)
    order = ready_order(a)
    claims = {"role": "customer", "sub": a["customers"][0]["id"]}
    publish = lambda: publish_tracking_event(str(order.id), "status_update", {"status": "DELIVERED"})  # noqa: E731
    frames = async_to_sync(_frames)(order, claims, 9, publish)
    assert frames == ["event: snapshot", "event: status_update", "event: end"]


# --- Support ---------------------------------------------------------------------------


def test_llm_answers_are_checked_against_the_database():
    reached = {"PLACED", "ACCEPTED"}
    assert _is_grounded("Your order was accepted and is cooking.", "ACCEPTED", reached)
    assert not _is_grounded("Accepted, and now delivered!", "ACCEPTED", reached)
    assert not _is_grounded("It is on its way.", "ACCEPTED", reached)


def test_invented_status_is_discarded(api_client, eval_enabled, settings):
    settings.GEMINI_API_KEY = "x"
    a = _create_actors(api_client, riders=0)
    ready_order(a)
    with patch("support.services._run_gemini", return_value="Good news, it was delivered!"):
        r = json_post(api_client, "/api/support/ask", {"question": "Where is my order?"}, auth(a["customers"][0]["token"]))
    data = r.json()
    assert data["order_status"] == "READY"
    assert "READY" in data["answer"] and "delivered" not in data["answer"].lower()


def test_slow_llm_falls_back_in_time(api_client, eval_enabled, settings):
    settings.GEMINI_API_KEY = "x"
    a = _create_actors(api_client, riders=0)
    ready_order(a)
    with (
        patch("support.services.LLM_DEADLINE_SECONDS", 0.2),
        patch("support.services._run_gemini", side_effect=lambda *_: time.sleep(1)),
    ):
        start = time.monotonic()
        r = json_post(api_client, "/api/support/ask", {"message": "Where is my order?"}, auth(a["customers"][0]["token"]))
        assert time.monotonic() - start < 0.9
    assert "READY" in r.json()["answer"]


def test_support_explains_a_late_delivered_order_and_ops_sees_open_ones(api_client, eval_enabled):
    a = _create_actors(api_client, riders=1)
    now = timezone.now()
    order = ready_order(a, status=OrderStatus.DELIVERED, accepted_at=now - timedelta(minutes=70),
                        ready_at=now - timedelta(minutes=20), picked_up_at=now - timedelta(minutes=15),
                        delivered_at=now)
    OrderEvent.objects.create(order=order, to_status="DELIVERED")
    r = json_post(api_client, "/api/support/ask", {"order_id": str(order.id), "question": "Why was it late?"},
                  auth(a["customers"][0]["token"])).json()
    assert r["delay_classification"] == "RESTAURANT_PREP_DELAY"
    assert "50.0 minutes" in r["answer"]

    waiting = ready_order(a)
    url = "/api/support/delays"
    assert api_client.get(url, HTTP_AUTHORIZATION=f"Bearer {a['customers'][0]['token']}").status_code == 403
    report = api_client.get(url, HTTP_AUTHORIZATION=f"Bearer {admin_token()}").json()
    assert report["late_now"] == {"NO_RIDERS_AVAILABLE": 1}
    assert report["orders"][0]["order_id"] == str(waiting.id)
    assert report["logged"] == {"RESTAURANT_PREP_DELAY": 1}
