import asyncio
import json
import time
from typing import AsyncIterator

from asgiref.sync import sync_to_async
from django.http import HttpRequest, JsonResponse, StreamingHttpResponse

from core.auth import decode_jwt_token, extract_bearer_or_query_token
from core.exceptions import APIError, error_payload
from core.redis_client import RedisKeys, format_sse_frame, get_async_redis
from orders.services import get_authorized_order

KEEPALIVE_SECONDS = 15.0


async def _sse_event_stream(order_id: str, snapshot: dict) -> AsyncIterator[str]:
    # 1. Immediately emit initial order snapshot
    yield format_sse_frame(
        "snapshot",
        {
            "order_id": snapshot["id"],
            "status": snapshot["status"],
            "payment_status": snapshot["payment_status"],
            "rider_id": snapshot["rider_id"],
            "rider_location": snapshot["rider_location"],
            "eta_seconds": snapshot["eta_seconds"],
            "surge_multiplier": snapshot["surge_multiplier"],
            "batched": snapshot["batched"],
            "updated_at": snapshot["updated_at"],
        },
    )

    redis_client = get_async_redis()
    pubsub = redis_client.pubsub(ignore_subscribe_messages=True)
    channel = RedisKeys.order_track_channel(order_id)
    await pubsub.subscribe(channel)
    last_ping = time.monotonic()

    try:
        while True:
            message = await pubsub.get_message(timeout=1.0)
            if message and message.get("type") == "message":
                raw_data = message.get("data", "")
                try:
                    envelope = json.loads(raw_data)
                    event_type = envelope.get("type", "status_update")
                    event_data = envelope.get("data", {})
                    yield format_sse_frame(event_type, event_data)
                except Exception:
                    yield format_sse_frame("status_update", {"raw": str(raw_data)})
                last_ping = time.monotonic()
            elif time.monotonic() - last_ping >= KEEPALIVE_SECONDS:
                yield ": ping\n\n"
                last_ping = time.monotonic()
            await asyncio.sleep(0.05)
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
        snapshot = await sync_to_async(get_authorized_order, thread_sensitive=True)(
            order_id, claims, include_live_location=True
        )
    except APIError as exc:
        return JsonResponse(
            error_payload(exc.code, exc.message, exc.details),
            status=exc.status_code,
        )

    response = StreamingHttpResponse(
        _sse_event_stream(str(order_id), snapshot),
        content_type="text/event-stream; charset=utf-8",
    )
    response["Cache-Control"] = "no-cache"
    response["Connection"] = "keep-alive"
    response["X-Accel-Buffering"] = "no"
    return response
