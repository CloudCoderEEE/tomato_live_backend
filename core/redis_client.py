import json
import logging
from datetime import datetime, timezone
from typing import Any

import redis
import redis.asyncio as aioredis
from django.conf import settings

logger = logging.getLogger(__name__)

_sync_client: redis.Redis | None = None
_async_pool: aioredis.ConnectionPool | None = None


ACTIVE_ORDER_CACHE_TTL_SECONDS = 86_400


class RedisKeys:
    RIDERS_GEO = "riders:geo"
    READY_ORDERS_GEO = "orders:ready:geo"
    WORKER_HEARTBEAT = "health:worker"

    @staticmethod
    def rider_online(rider_id: str) -> str:
        return f"rider:online:{rider_id}"

    @staticmethod
    def rider_meta(rider_id: str) -> str:
        return f"rider:meta:{rider_id}"

    @staticmethod
    def rider_active_orders(rider_id: str) -> str:
        return f"rider:active_orders:{rider_id}"

    @staticmethod
    def order_coords(order_id: str) -> str:
        return f"order:coords:{order_id}"

    @staticmethod
    def order_track_channel(order_id: str) -> str:
        return f"order:track:{order_id}"

    @staticmethod
    def rate_limit(bucket: str) -> str:
        return f"rl:{bucket}"


def get_redis() -> redis.Redis:
    global _sync_client
    if _sync_client is None:
        _sync_client = redis.Redis.from_url(
            settings.REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=3,
            socket_timeout=5,
            health_check_interval=30,
        )
    return _sync_client


def reset_redis_clients() -> None:
    """Reset cached Redis clients (useful in tests or after URL changes)."""
    global _sync_client, _async_pool
    if _sync_client is not None:
        try:
            _sync_client.close()
        except Exception:
            pass
        _sync_client = None
    _async_pool = None


def get_async_redis() -> aioredis.Redis:
    """Return an async Redis client bound to a fresh/shared connection pool."""
    return aioredis.Redis.from_url(
        settings.REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=3,
        health_check_interval=30,
    )


def publish_tracking_event(
    order_id: str,
    event_type: str,
    data: dict[str, Any],
) -> None:
    """Publish a structured SSE event to Redis Pub/Sub channel order:track:<order_id>."""
    try:
        envelope = {
            "type": event_type,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "data": data,
        }
        get_redis().publish(
            RedisKeys.order_track_channel(str(order_id)),
            json.dumps(envelope, default=str),
        )
    except Exception as exc:
        logger.warning("Failed to publish tracking event %s for order %s: %s", event_type, order_id, exc)


def format_sse_frame(event: str, payload: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, default=str)}\n\n"
