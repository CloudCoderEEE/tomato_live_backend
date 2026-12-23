from datetime import datetime, timezone
from typing import Any

from django.conf import settings

from accounts.models import RiderProfile
from core.exceptions import APIError
from core.geo import calculate_eta_seconds
from core.redis_client import RedisKeys, get_redis, publish_tracking_event
from orders.models import Order, OrderStatus


def update_rider_location(rider_id: str, lat: float, lng: float) -> dict[str, Any]:
    if not RiderProfile.objects.filter(id=rider_id).exists():
        raise APIError(404, "RIDER_NOT_FOUND", f"Rider {rider_id} not found")

    now_iso = datetime.now(timezone.utc).isoformat()
    ttl = settings.RIDER_ONLINE_TTL_SECONDS
    meta_ttl = max(ttl * 5, 300)

    # Single Redis pipeline for high-frequency 5s GPS pings
    r = get_redis()
    pipe = r.pipeline()
    pipe.geoadd(RedisKeys.RIDERS_GEO, (lng, lat, str(rider_id)))
    pipe.set(RedisKeys.rider_online(str(rider_id)), "1", ex=ttl)
    pipe.hset(
        RedisKeys.rider_meta(str(rider_id)),
        mapping={"lat": str(lat), "lng": str(lng), "updated_at": now_iso},
    )
    pipe.expire(RedisKeys.rider_meta(str(rider_id)), meta_ttl)
    pipe.execute()

    # Persist last known coordinates in Postgres
    RiderProfile.objects.filter(id=rider_id).update(last_lat=lat, last_lng=lng)

    # Fan out location + recalculated ETA to active assigned orders
    active_orders = list(
        Order.objects.select_related("restaurant").filter(
            rider_id=rider_id,
            status__in=[OrderStatus.READY, OrderStatus.PICKED_UP],
        )
    )
    for order in active_orders:
        eta_seconds = calculate_eta_seconds(
            status=order.status,
            restaurant_lat=order.restaurant.lat,
            restaurant_lng=order.restaurant.lng,
            dropoff_lat=order.dropoff_lat,
            dropoff_lng=order.dropoff_lng,
            rider_lat=lat,
            rider_lng=lng,
        )
        Order.objects.filter(id=order.id).update(eta_seconds=eta_seconds)
        publish_tracking_event(
            str(order.id),
            "location_update",
            {
                "order_id": str(order.id),
                "rider_id": str(rider_id),
                "rider_location": {"lat": lat, "lng": lng},
                "eta_seconds": eta_seconds,
                "updated_at": now_iso,
            },
        )
        publish_tracking_event(
            str(order.id),
            "eta_update",
            {
                "order_id": str(order.id),
                "status": order.status,
                "eta_seconds": eta_seconds,
                "updated_at": now_iso,
            },
        )

    return {
        "rider_id": str(rider_id),
        "lat": lat,
        "lng": lng,
        "online_ttl_seconds": ttl,
        "updated_at": now_iso,
        "active_orders_notified": len(active_orders),
    }
