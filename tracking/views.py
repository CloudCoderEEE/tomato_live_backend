import asyncio
import json
import time
from typing import AsyncIterator

from asgiref.sync import sync_to_async
from django.db import close_old_connections
from django.http import HttpRequest, JsonResponse, StreamingHttpResponse

from core.auth import decode_jwt_token, extract_bearer_or_query_token
from core.exceptions import APIError, error_payload
from core.redis_client import RedisKeys, format_sse_frame, get_async_redis
from orders.services import get_authorized_order

KEEPALIVE_SECONDS = 15.0
TERMINAL_STATUSES = ("DELIVERED", "CANCELLED")


def _load_snapshot(order_id: str, claims: dict) -> dict:
    """Read the order, then hand the DB connection back to the pool straight away.

    Django only releases it when the response finishes, and an SSE response lasts for the
    whole delivery: without this a couple of dozen open trackers would drain the pool.
    """
    try:
        return get_authorized_order(order_id, claims, include_live_location=True)
    finally:
        close_old_connections()


load_snapshot = sync_to_async(_load_snapshot, thread_sensitive=True)


async def _sse_event_stream(order_id: str, claims: dict) -> AsyncIterator[str]:
    redis_client = get_async_redis()
    pubsub = redis_client.pubsub()
    channel = RedisKeys.order_track_channel(order_id)
    last_ping = time.monotonic()

    try:
        # Subscribe (and wait for the confirmation) BEFORE reading the snapshot, so an event
        # published in between is queued for us instead of lost
        await pubsub.subscribe(channel)
        await pubsub.get_message(timeout=5.0)
        snapshot = await load_snapshot(order_id, claims)
        yield format_sse_frame(
            "snapshot",
            {
                "order_id": snapshot["id"],
                **{
                    key: snapshot[key]
                    for key in (
                        "status",
                        "payment_status",
                        "rider_id",
                        "rider_location",
                        "rider_online",
                        "eta_seconds",
                        "surge_multiplier",
                        "batched",
                        "updated_at",
                    )
                },
            },
        )
        finished = snapshot["status"] in TERMINAL_STATUSES

        while not finished:
            message = await pubsub.get_message(timeout=1.0)
            if message and message.get("type") == "message":
                raw_data = message.get("data", "")
                try:
                    envelope = json.loads(raw_data)
                    event_type = envelope.get("type", "status_update")
                    event_data = envelope.get("data", {})
                    yield format_sse_frame(event_type, event_data)
                    finished = event_data.get("status") in TERMINAL_STATUSES
                except Exception:
                    yield format_sse_frame("status_update", {"raw": str(raw_data)})
                last_ping = time.monotonic()
            elif time.monotonic() - last_ping >= KEEPALIVE_SECONDS:
                yield ": ping\n\n"
                last_ping = time.monotonic()
        yield format_sse_frame("end", {"order_id": order_id})
    except (asyncio.CancelledError, GeneratorExit):
        pass
    finally:
        try:
            await pubsub.unsubscribe(channel)
            await pubsub.aclose()
        except Exception:
            pass
        try:
            await redis_client.aclose()
        except Exception:
            pass


async def track_order_sse(request: HttpRequest, order_id: str):
    """
    Async SSE endpoint: GET /api/orders/:id/track
    Supports Authorization: Bearer <token> header or ?token=<jwt> query param.
    Runs non-blocking on Uvicorn ASGI using redis.asyncio Pub/Sub.
    """
    if request.method != "GET":
        return JsonResponse(
            error_payload("METHOD_NOT_ALLOWED", "Only GET is supported on this endpoint"),
            status=405,
        )

    try:
        token = extract_bearer_or_query_token(request)
        claims = decode_jwt_token(token)
        # Authorize before the stream starts; the stored id is the canonical channel name
        order_id = (await load_snapshot(order_id, claims))["id"]
    except APIError as exc:
        return JsonResponse(
            error_payload(exc.code, exc.message, exc.details),
            status=exc.status_code,
        )

    response = StreamingHttpResponse(
        _sse_event_stream(order_id, claims),
        content_type="text/event-stream; charset=utf-8",
    )
    response["Cache-Control"] = "no-cache"
    response["Connection"] = "keep-alive"
    response["X-Accel-Buffering"] = "no"
    return response
