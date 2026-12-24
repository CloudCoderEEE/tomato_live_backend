import json
from datetime import datetime, timezone
from typing import Any

from django.conf import settings

from core.geo import calculate_eta_seconds
from core.redis_client import (
    ACTIVE_ORDER_CACHE_TTL_SECONDS,
    RedisKeys,
    get_redis,
)
from orders.models import OrderStatus


def update_rider_location(rider_id: str, lat: float, lng: float) -> dict[str, Any]:
    """
    Zero-DB-read / zero-DB-write hot path for high-frequency 5s rider GPS pings.
    All geo indexing, online TTL renewal, active-order lookup, ETA caching,
    and Pub/Sub tracking fan-out execute purely via Redis pipelines.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    rid = str(rider_id)
    ttl = settings.RIDER_ONLINE_TTL_SECONDS
    meta_ttl = max(ttl * 5, 300)

    r = get_redis()

    # Pipeline 1: update geo/online/meta and fetch rider's active order IDs
    pipe = r.pipeline()
    pipe.geoadd(RedisKeys.RIDERS_GEO, (lng, lat, rid))
    pipe.set(RedisKeys.rider_online(rid), "1", ex=ttl)
    pipe.hset(
        RedisKeys.rider_meta(rid),
        mapping={"lat": str(lat), "lng": str(lng), "updated_at": now_iso},
    )
    pipe.expire(RedisKeys.rider_meta(rid), meta_ttl)
    pipe.smembers(RedisKeys.rider_active_orders(rid))
    results = pipe.execute()

    active_order_ids = sorted(str(oid) for oid in (results[4] or ()))
    notified_count = 0

    if active_order_ids:
        # Pipeline 2: read cached restaurant/dropoff coords for active orders
        coords_pipe = r.pipeline()
        for oid in active_order_ids:
            coords_pipe.hgetall(RedisKeys.order_coords(oid))
        coords_list = coords_pipe.execute()

        # Pipeline 3: update cached ETA and publish location/ETA updates purely in Redis
        fanout_pipe = r.pipeline()
        stale_oids: list[str] = []
        for oid, coords in zip(active_order_ids, coords_list):
            if not coords:
                stale_oids.append(oid)
                continue
            status = coords.get("status", "")
            if status not in (OrderStatus.READY, OrderStatus.PICKED_UP):
                stale_oids.append(oid)
                continue
            try:
                rest_lat = float(coords["restaurant_lat"])
                rest_lng = float(coords["restaurant_lng"])
                dropoff_lat = float(coords["dropoff_lat"])
                dropoff_lng = float(coords["dropoff_lng"])
            except (KeyError, TypeError, ValueError):
                stale_oids.append(oid)
                continue

            eta_seconds = calculate_eta_seconds(
                status=status,
                restaurant_lat=rest_lat,
                restaurant_lng=rest_lng,
                dropoff_lat=dropoff_lat,
                dropoff_lng=dropoff_lng,
                rider_lat=lat,
                rider_lng=lng,
            )
            order_coords_key = RedisKeys.order_coords(oid)
            fanout_pipe.hset(
                order_coords_key,
                mapping={"eta_seconds": str(eta_seconds), "updated_at": now_iso},
            )
            fanout_pipe.expire(order_coords_key, ACTIVE_ORDER_CACHE_TTL_SECONDS)

            channel = RedisKeys.order_track_channel(oid)
            loc_envelope = {
                "type": "location_update",
                "timestamp": now_iso,
                "data": {
                    "order_id": oid,
                    "status": status,
                    "rider_id": rid,
                    "rider_location": {"lat": lat, "lng": lng},
                    "eta_seconds": eta_seconds,
                    "updated_at": now_iso,
                },
            }
            eta_envelope = {
                "type": "eta_update",
                "timestamp": now_iso,
                "data": {
                    "order_id": oid,
                    "status": status,
                    "eta_seconds": eta_seconds,
                    "updated_at": now_iso,
                },
            }
            fanout_pipe.publish(channel, json.dumps(loc_envelope, default=str))
            fanout_pipe.publish(channel, json.dumps(eta_envelope, default=str))
            notified_count += 1

        if stale_oids:
            fanout_pipe.srem(RedisKeys.rider_active_orders(rid), *stale_oids)

        if notified_count > 0 or stale_oids:
            fanout_pipe.execute()

    return {
        "rider_id": rid,
        "lat": lat,
        "lng": lng,
        "online_ttl_seconds": ttl,
        "updated_at": now_iso,
        "active_orders_notified": notified_count,
    }
