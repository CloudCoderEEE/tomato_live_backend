from decimal import Decimal
from typing import Any

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F
from django.db.models.functions import Greatest
from django.utils import timezone

from accounts.models import RestaurantProfile, RiderProfile
from core.exceptions import APIError, INVALID_ID_ERRORS
from core.geo import calculate_eta_seconds, compute_surge_multiplier
from core.redis_client import (
    ACTIVE_ORDER_CACHE_TTL_SECONDS,
    RedisKeys,
    get_redis,
    publish_tracking_event,
)
from orders.models import Order, OrderEvent, OrderStatus, PaymentStatus
from orders.schemas import OrderCreateIn
from orders.state_machine import validate_order_transition


def get_rider_live_location(rider_id: str | None) -> dict[str, float] | None:
    if not rider_id:
        return None
    try:
        meta = get_redis().hgetall(RedisKeys.rider_meta(str(rider_id)))
        if meta and meta.get("lat") is not None and meta.get("lng") is not None:
            return {"lat": float(meta["lat"]), "lng": float(meta["lng"])}
    except Exception:
        pass
    try:
        rider = RiderProfile.objects.only("last_lat", "last_lng").get(id=rider_id)
        if rider.last_lat is not None and rider.last_lng is not None:
            return {"lat": rider.last_lat, "lng": rider.last_lng}
    except Exception:
        pass
    return None


def is_rider_online(rider_id: Any) -> bool | None:
    """False once the rider has been silent for 60s, i.e. rider_location is only last-known."""
    if not rider_id:
        return None
    try:
        return bool(get_redis().exists(RedisKeys.rider_online(str(rider_id))))
    except Exception:
        return None


def prep_elapsed_seconds(order: Order) -> float:
    if order.status != OrderStatus.ACCEPTED or not order.accepted_at:
        return 0.0
    return (timezone.now() - order.accepted_at).total_seconds()


def serialize_order(
    order: Order,
    *,
    include_live_location: bool = False,
    rider_location_override: dict[str, float] | None = None,
) -> dict[str, Any]:
    rider_location = rider_location_override
    eta_seconds = order.eta_seconds

    if include_live_location and order.rider_id and rider_location is None:
        rider_location = get_rider_live_location(str(order.rider_id))

    if include_live_location:
        rest = order.restaurant
        eta_seconds = calculate_eta_seconds(
            status=order.status,
            restaurant_lat=rest.lat,
            restaurant_lng=rest.lng,
            dropoff_lat=order.dropoff_lat,
            dropoff_lng=order.dropoff_lng,
            rider_lat=rider_location["lat"] if rider_location else None,
            rider_lng=rider_location["lng"] if rider_location else None,
            prep_elapsed_seconds=prep_elapsed_seconds(order),
        )

    return {
        "id": str(order.id),
        "status": order.status,
        "total": float(order.total),
        "restaurant_id": str(order.restaurant_id),
        "customer_id": str(order.customer_id),
        "rider_id": str(order.rider_id) if order.rider_id else None,
        "payment_status": order.payment_status,
        "eta_seconds": eta_seconds,
        "surge_multiplier": order.surge_multiplier,
        "batched": order.batched,
        "items": order.items,
        "dropoff_location": {"lat": order.dropoff_lat, "lng": order.dropoff_lng},
        "delivery_address": order.delivery_address,
        "rider_location": rider_location,
        "rider_online": is_rider_online(order.rider_id) if include_live_location else None,
        "cancel_reason": order.cancel_reason,
        "created_at": order.created_at.isoformat(),
        "updated_at": order.updated_at.isoformat(),
        "accepted_at": order.accepted_at.isoformat() if order.accepted_at else None,
        "ready_at": order.ready_at.isoformat() if order.ready_at else None,
        "picked_up_at": order.picked_up_at.isoformat() if order.picked_up_at else None,
        "delivered_at": order.delivered_at.isoformat() if order.delivered_at else None,
        "cancelled_at": order.cancelled_at.isoformat() if order.cancelled_at else None,
    }


def compute_zone_surge(lat: float, lng: float) -> float:
    """Compute real-time surge multiplier from demand/supply in a 5km Redis GEO zone."""
    try:
        r = get_redis()
        radius = settings.SURGE_RADIUS_KM
        nearby_riders = r.geosearch(
            RedisKeys.RIDERS_GEO,
            longitude=lng,
            latitude=lat,
            radius=radius,
            unit="km",
        ) or []
        ready_orders = r.geosearch(
            RedisKeys.READY_ORDERS_GEO,
            longitude=lng,
            latitude=lat,
            radius=radius,
            unit="km",
        ) or []

        online_rider_ids: list[str] = []
        if nearby_riders:
            flags = r.mget([RedisKeys.rider_online(str(rid)) for rid in nearby_riders])
            online_rider_ids = [
                str(rid) for rid, flag in zip(nearby_riders, flags) if flag
            ]

        free_online = 0
        if online_rider_ids:
            free_online = RiderProfile.objects.filter(
                id__in=online_rider_ids, active_order_count=0
            ).count()

        return compute_surge_multiplier(len(ready_orders), free_online or len(online_rider_ids))
    except Exception:
        return 1.0


def create_order(
    customer_id: str,
    idempotency_key: str,
    payload: OrderCreateIn,
) -> tuple[dict[str, Any], bool]:
    # Fast-path idempotency check
    existing = (
        Order.objects.select_related("restaurant")
        .filter(idempotency_key=idempotency_key, customer_id=customer_id)
        .first()
    )
    if existing:
        return serialize_order(existing, include_live_location=False), True

    try:
        restaurant = RestaurantProfile.objects.get(id=payload.restaurant_id)
    except (RestaurantProfile.DoesNotExist, *INVALID_ID_ERRORS) as exc:
        raise APIError(
            404, "RESTAURANT_NOT_FOUND", f"Restaurant {payload.restaurant_id} not found"
        ) from exc

    items_total = (
        sum(
            (Decimal(str(item.unit_price)) * item.quantity for item in payload.items),
            Decimal("0.00"),
        ).quantize(Decimal("0.01"))
        if payload.items
        else Decimal("0.00")
    )
    if payload.total is not None and payload.total > 0:
        total_decimal = Decimal(str(payload.total)).quantize(Decimal("0.01"))
    elif items_total > 0:
        total_decimal = items_total
    else:
        raise APIError(
            400, "INVALID_ORDER_TOTAL", "Provide either non-empty items or a positive total"
        )

    if total_decimal <= 0:
        raise APIError(400, "INVALID_ORDER_TOTAL", "Order total must be greater than zero")

    if payload.delivery_location is not None:
        dropoff_lat = payload.delivery_location.lat
        dropoff_lng = payload.delivery_location.lng
    else:
        raw_lat = (
            payload.dropoff_lat if payload.dropoff_lat is not None else payload.delivery_lat
        )
        raw_lng = (
            payload.dropoff_lng if payload.dropoff_lng is not None else payload.delivery_lng
        )
        dropoff_lat = raw_lat if raw_lat is not None else round(restaurant.lat + 0.012, 6)
        dropoff_lng = raw_lng if raw_lng is not None else round(restaurant.lng + 0.012, 6)

    eta = calculate_eta_seconds(
        status=OrderStatus.PLACED,
        restaurant_lat=restaurant.lat,
        restaurant_lng=restaurant.lng,
        dropoff_lat=dropoff_lat,
        dropoff_lng=dropoff_lng,
    )
    surge = compute_zone_surge(restaurant.lat, restaurant.lng)
    items_json = [item.model_dump() for item in payload.items]

    try:
        with transaction.atomic():
            order = Order.objects.create(
                customer_id=customer_id,
                restaurant=restaurant,
                idempotency_key=idempotency_key,
                status=OrderStatus.PLACED,
                payment_status=PaymentStatus.PENDING,
                total=total_decimal,
                items=items_json,
                dropoff_lat=dropoff_lat,
                dropoff_lng=dropoff_lng,
                delivery_address=payload.delivery_address,
                eta_seconds=eta,
                surge_multiplier=surge,
            )
            OrderEvent.objects.create(
                order=order,
                from_status=None,
                to_status=OrderStatus.PLACED,
                actor_id=str(customer_id),
                actor_role="customer",
                metadata={"total": float(total_decimal), "surge_multiplier": surge},
            )
        return serialize_order(order, include_live_location=False), False
    except IntegrityError:
        # Handle concurrent duplicate creation cleanly via UniqueConstraint
        winner = Order.objects.select_related("restaurant").get(
            idempotency_key=idempotency_key,
            customer_id=customer_id,
        )
        return serialize_order(winner, include_live_location=False), True


def get_authorized_order(
    order_id: str,
    claims: dict[str, Any],
    *,
    include_live_location: bool = True,
) -> dict[str, Any]:
    try:
        order = Order.objects.select_related("restaurant", "rider").get(id=order_id)
    except (Order.DoesNotExist, *INVALID_ID_ERRORS) as exc:
        raise APIError(404, "ORDER_NOT_FOUND", f"Order {order_id} not found") from exc

    role = claims.get("role")
    sub = str(claims.get("sub", ""))
    actor_id = str(claims.get("actor_id", ""))

    allowed = (
        role == "admin"
        or (role == "customer" and str(order.customer_id) == sub)
        or (
            role == "restaurant"
            and (str(order.restaurant.user_id) == sub or str(order.restaurant_id) == actor_id)
        )
        or (role == "rider" and order.rider_id is not None and str(order.rider_id) == actor_id)
    )
    if not allowed:
        raise APIError(403, "FORBIDDEN", "You are not authorized to view this order")

    return serialize_order(order, include_live_location=include_live_location)


def transition_order_status(
    order_id: str,
    next_status: str,
    claims: dict[str, Any],
    reason: str | None = None,
) -> dict[str, Any]:
    from dispatch.models import OfferStatus, OrderOffer
    from dispatch.tasks import dispatch_order

    role = str(claims.get("role", ""))
    sub = str(claims.get("sub", ""))
    actor_id = str(claims.get("actor_id", ""))
    next_status = next_status.strip().upper()
    now = timezone.now()

    with transaction.atomic():
        try:
            order = (
                # of=self: do not also lock the restaurant row and serialize its orders
                Order.objects.select_for_update(of=("self",))
                .select_related("restaurant")
                .get(id=order_id)
            )
        except (Order.DoesNotExist, *INVALID_ID_ERRORS) as exc:
            raise APIError(404, "ORDER_NOT_FOUND", f"Order {order_id} not found") from exc

        is_restaurant_owner = (
            str(order.restaurant.user_id) == sub or str(order.restaurant_id) == actor_id
        )
        is_order_customer = str(order.customer_id) == sub
        is_assigned_rider = order.rider_id is not None and str(order.rider_id) == actor_id

        validate_order_transition(
            current_status=order.status,
            next_status=next_status,
            payment_status=order.payment_status,
            actor_role=role,
            is_restaurant_owner=is_restaurant_owner,
            is_order_customer=is_order_customer,
            is_assigned_rider=is_assigned_rider,
            has_rider=order.rider_id is not None,
        )

        prev_status = order.status
        rider_id_for_release = order.rider_id

        # Deterministic lock order (Order -> RiderProfile) when decrementing capacity
        if rider_id_for_release is not None and next_status in (
            OrderStatus.DELIVERED,
            OrderStatus.CANCELLED,
        ):
            RiderProfile.objects.select_for_update().filter(id=rider_id_for_release).update(
                active_order_count=Greatest(F("active_order_count") - 1, 0),
                updated_at=now,
            )

        if next_status == OrderStatus.CANCELLED:
            OrderOffer.objects.filter(
                order=order, status=OfferStatus.PENDING
            ).update(status=OfferStatus.CANCELLED, responded_at=now)

        eta = calculate_eta_seconds(
            status=next_status,
            restaurant_lat=order.restaurant.lat,
            restaurant_lng=order.restaurant.lng,
            dropoff_lat=order.dropoff_lat,
            dropoff_lng=order.dropoff_lng,
        )

        order.status = next_status
        order.eta_seconds = eta
        if next_status == OrderStatus.ACCEPTED:
            order.accepted_at = now
        elif next_status == OrderStatus.READY:
            order.ready_at = now
        elif next_status == OrderStatus.PICKED_UP:
            order.picked_up_at = now
        elif next_status == OrderStatus.DELIVERED:
            order.delivered_at = now
        elif next_status == OrderStatus.CANCELLED:
            order.cancelled_at = now
            order.cancel_reason = reason

        order.save()

        OrderEvent.objects.create(
            order=order,
            from_status=prev_status,
            to_status=next_status,
            actor_id=sub,
            actor_role=role,
            metadata={"reason": reason} if reason else {},
        )

        if next_status == OrderStatus.READY:
            rest_lat, rest_lng = order.restaurant.lat, order.restaurant.lng
            oid = str(order.id)

            def _on_ready_commit() -> None:
                try:
                    get_redis().geoadd(RedisKeys.READY_ORDERS_GEO, (rest_lng, rest_lat, oid))
                except Exception:
                    pass
                # CRITICAL: Dispatch runs asynchronously in Celery, NEVER inline
                dispatch_order.delay(oid)

            transaction.on_commit(_on_ready_commit)

        elif next_status == OrderStatus.PICKED_UP:
            oid = str(order.id)
            rid = str(order.rider_id) if order.rider_id else None
            rest_lat, rest_lng = order.restaurant.lat, order.restaurant.lng
            dropoff_lat, dropoff_lng = order.dropoff_lat, order.dropoff_lng
            now_iso = now.isoformat()

            def _on_picked_up_commit() -> None:
                try:
                    pipe = get_redis().pipeline()
                    pipe.zrem(RedisKeys.READY_ORDERS_GEO, oid)
                    if rid:
                        active_orders_key = RedisKeys.rider_active_orders(rid)
                        pipe.sadd(active_orders_key, oid)
                        pipe.expire(active_orders_key, ACTIVE_ORDER_CACHE_TTL_SECONDS)
                        order_coords_key = RedisKeys.order_coords(oid)
                        pipe.hset(
                            order_coords_key,
                            mapping={
                                "status": OrderStatus.PICKED_UP,
                                "restaurant_lat": str(rest_lat),
                                "restaurant_lng": str(rest_lng),
                                "dropoff_lat": str(dropoff_lat),
                                "dropoff_lng": str(dropoff_lng),
                                "rider_id": rid,
                                "eta_seconds": str(eta),
                                "updated_at": now_iso,
                            },
                        )
                        pipe.expire(order_coords_key, ACTIVE_ORDER_CACHE_TTL_SECONDS)
                    pipe.execute()
                except Exception:
                    pass

            transaction.on_commit(_on_picked_up_commit)

        elif next_status in (OrderStatus.DELIVERED, OrderStatus.CANCELLED):
            oid = str(order.id)
            release_rid = str(rider_id_for_release) if rider_id_for_release is not None else None

            def _remove_active_order_cache() -> None:
                try:
                    pipe = get_redis().pipeline()
                    pipe.zrem(RedisKeys.READY_ORDERS_GEO, oid)
                    if release_rid:
                        pipe.srem(RedisKeys.rider_active_orders(release_rid), oid)
                    pipe.delete(RedisKeys.order_coords(oid))
                    pipe.execute()
                except Exception:
                    pass

            transaction.on_commit(_remove_active_order_cache)

        serialized = serialize_order(
            order,
            include_live_location=False,
            rider_location_override=get_rider_live_location(
                str(order.rider_id) if order.rider_id else None
            ),
        )

        def _publish_status() -> None:
            publish_tracking_event(
                str(order.id),
                "status_update",
                {
                    "order_id": str(order.id),
                    "status": serialized["status"],
                    "payment_status": serialized["payment_status"],
                    "rider_id": serialized["rider_id"],
                    "rider_location": serialized["rider_location"],
                    "eta_seconds": serialized["eta_seconds"],
                    "surge_multiplier": serialized["surge_multiplier"],
                    "batched": serialized["batched"],
                    "updated_at": serialized["updated_at"],
                },
            )

        transaction.on_commit(_publish_status)

    return serialized
