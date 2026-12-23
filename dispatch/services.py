from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from accounts.models import RiderProfile
from core.exceptions import APIError
from core.geo import (
    calculate_batch_detour_km,
    calculate_eta_seconds,
    compute_surge_multiplier,
)
from core.redis_client import (
    ACTIVE_ORDER_CACHE_TTL_SECONDS,
    RedisKeys,
    get_redis,
    publish_tracking_event,
)
from dispatch.models import OfferStatus, OrderOffer
from orders.models import Order, OrderEvent, OrderStatus
from orders.services import get_rider_live_location


def run_dispatch_order(
    order_id: str,
    attempt: int = 1,
    excluded_rider_ids: list[str] | None = None,
) -> dict[str, Any]:
    """
    Core asynchronous dispatch logic executed inside the Celery worker.
    1. Expands Redis GEOSEARCH radius (3km -> 6km -> 12km) around restaurant.
    2. Filters riders with active 60s online TTL key in Redis.
    3. Checks capacity in Postgres (and supports route-compatible batching for cap >= 2).
    4. Creates OrderOffer (30s expiry) and schedules handle_offer_timeout Celery task.
    """
    from dispatch.tasks import dispatch_order, handle_offer_timeout

    try:
        order = (
            Order.objects.select_related("restaurant")
            .prefetch_related("offers")
            .get(id=order_id)
        )
    except (Order.DoesNotExist, ValueError):
        return {"action": "order_not_found"}

    if order.status != OrderStatus.READY or order.rider_id is not None:
        return {"action": "order_not_dispatchable"}

    now = timezone.now()
    existing_offers = list(order.offers.all())

    # Do not create duplicate active PENDING offers for the same order
    for off in existing_offers:
        if off.status == OfferStatus.PENDING and off.expires_at > now:
            return {"action": "offer_already_pending", "offer_id": str(off.id)}

    excluded = set(str(x) for x in (excluded_rider_ids or []))
    for off in existing_offers:
        excluded.add(str(off.rider_id))

    r = get_redis()
    rest_lat = order.restaurant.lat
    rest_lng = order.restaurant.lng

    best_candidate: dict[str, Any] | None = None
    online_in_zone = 0

    for radius_km in settings.DISPATCH_RADII_KM:
        raw_results = r.geosearch(
            RedisKeys.RIDERS_GEO,
            longitude=rest_lng,
            latitude=rest_lat,
            radius=radius_km,
            unit="km",
            withdist=True,
            sort="ASC",
            count=100,
        ) or []

        if not raw_results:
            continue

        dist_map: dict[str, float] = {}
        rider_ids: list[str] = []
        for entry in raw_results:
            rid = str(entry[0])
            dist = float(entry[1])
            rider_ids.append(rid)
            dist_map[rid] = dist

        # Batch verify 60s online heartbeat key in Redis
        online_flags = r.mget([RedisKeys.rider_online(rid) for rid in rider_ids])
        online_ids = [rid for rid, flag in zip(rider_ids, online_flags) if flag]
        online_in_zone = max(online_in_zone, len(online_ids))

        eligible_ids = [rid for rid in online_ids if rid not in excluded]
        if not eligible_ids:
            continue

        riders = list(
            RiderProfile.objects.filter(id__in=eligible_ids).prefetch_related(
                "orders__restaurant", "offers"
            )
        )

        candidates: list[dict[str, Any]] = []
        for rider in riders:
            active_pending = sum(
                1
                for o in rider.offers.all()
                if o.status == OfferStatus.PENDING and o.expires_at > now
            )
            if rider.active_order_count >= rider.capacity:
                continue
            if rider.active_order_count + active_pending >= rider.capacity:
                continue

            dist_km = dist_map.get(str(rider.id), 999.0)

            if rider.active_order_count == 0:
                candidates.append(
                    {
                        "rider_id": str(rider.id),
                        "distance_km": dist_km,
                        "batched": False,
                        "detour_km": None,
                        "score": dist_km,
                    }
                )
            elif (
                settings.ENABLE_BATCHING
                and rider.active_order_count == 1
                and rider.capacity >= 2
            ):
                active_orders = [
                    o
                    for o in rider.orders.all()
                    if o.status in (OrderStatus.READY, OrderStatus.PICKED_UP)
                ]
                if len(active_orders) == 1:
                    existing = active_orders[0]
                    check = calculate_batch_detour_km(
                        existing.restaurant.lat,
                        existing.restaurant.lng,
                        existing.dropoff_lat,
                        existing.dropoff_lng,
                        rest_lat,
                        rest_lng,
                        order.dropoff_lat,
                        order.dropoff_lng,
                    )
                    if check["compatible"]:
                        detour = float(check["detour_km"])
                        candidates.append(
                            {
                                "rider_id": str(rider.id),
                                "distance_km": dist_km,
                                "batched": True,
                                "detour_km": detour,
                                "score": dist_km + detour * 0.5 + 0.35,
                            }
                        )

        if candidates:
            candidates.sort(key=lambda c: c["score"])
            best_candidate = candidates[0]
            break

    # Bonus: Zone surge multiplier
    try:
        ready_nearby = r.geosearch(
            RedisKeys.READY_ORDERS_GEO,
            longitude=rest_lng,
            latitude=rest_lat,
            radius=settings.SURGE_RADIUS_KM,
            unit="km",
        ) or []
        surge_mult = compute_surge_multiplier(len(ready_nearby), online_in_zone)
    except Exception:
        surge_mult = 1.0

    if best_candidate is None:
        if attempt < settings.DISPATCH_MAX_ATTEMPTS:
            next_excluded = [] if attempt % 5 == 0 else list(excluded)
            wait_s = (now - order.ready_at).total_seconds() if order.ready_at else 0.0
            priority = 1 if (surge_mult >= 1.35 or wait_s > 60) else 5
            dispatch_order.apply_async(
                args=[str(order.id)],
                kwargs={"attempt": attempt + 1, "excluded_rider_ids": next_excluded},
                countdown=settings.DISPATCH_RETRY_DELAY_SECONDS,
                priority=priority,
            )
            return {"action": "requeued_no_riders", "attempt": attempt + 1}
        return {"action": "exhausted_no_riders"}

    expires_at = timezone.now() + timedelta(seconds=settings.OFFER_TIMEOUT_SECONDS)

    with transaction.atomic():
        locked_order = Order.objects.select_for_update().get(id=order_id)
        if locked_order.status != OrderStatus.READY or locked_order.rider_id is not None:
            return {"action": "order_claimed_concurrently"}

        if OrderOffer.objects.filter(
            order=locked_order,
            status=OfferStatus.PENDING,
            expires_at__gt=timezone.now(),
        ).exists():
            return {"action": "offer_already_pending"}

        locked_order.surge_multiplier = surge_mult
        locked_order.save(update_fields=["surge_multiplier", "updated_at"])

        offer = OrderOffer.objects.create(
            order=locked_order,
            rider_id=best_candidate["rider_id"],
            status=OfferStatus.PENDING,
            batched=best_candidate["batched"],
            distance_km=best_candidate["distance_km"],
            detour_km=best_candidate["detour_km"],
            expires_at=expires_at,
        )

        offer_id_str = str(offer.id)

        def _schedule_timeout() -> None:
            handle_offer_timeout.apply_async(
                args=[offer_id_str],
                countdown=settings.OFFER_TIMEOUT_SECONDS,
            )

        transaction.on_commit(_schedule_timeout)

    return {
        "action": "offer_created",
        "offer_id": str(offer.id),
        "rider_id": best_candidate["rider_id"],
        "batched": best_candidate["batched"],
        "surge_multiplier": surge_mult,
    }


def run_offer_timeout(offer_id: str) -> dict[str, Any]:
    """
    Executed after 30s countdown by Celery.
    Marks PENDING offer as EXPIRED and re-enqueues dispatch_order excluding prior riders.
    """
    from dispatch.tasks import dispatch_order

    try:
        peek = OrderOffer.objects.only("id", "order_id", "rider_id").get(id=offer_id)
    except (OrderOffer.DoesNotExist, ValueError):
        return {"action": "offer_not_found"}

    with transaction.atomic():
        # Deterministic lock order: Order -> OrderOffer
        order = Order.objects.select_for_update().get(id=peek.order_id)
        offer = OrderOffer.objects.select_for_update().get(id=offer_id)

        if offer.status != OfferStatus.PENDING:
            return {"action": "already_resolved", "status": offer.status}

        offer.status = OfferStatus.EXPIRED
        offer.responded_at = timezone.now()
        offer.save(update_fields=["status", "responded_at", "updated_at"])

        if order.status == OrderStatus.READY and order.rider_id is None:
            prior_riders = list(
                OrderOffer.objects.filter(order=order).values_list("rider_id", flat=True)
            )
            excluded = list({str(r) for r in prior_riders} | {str(offer.rider_id)})
            oid = str(order.id)

            def _redispatch() -> None:
                dispatch_order.delay(
                    oid,
                    attempt=len(excluded) + 1,
                    excluded_rider_ids=excluded,
                )

            transaction.on_commit(_redispatch)
            return {"action": "expired_and_redispatched", "excluded_count": len(excluded)}

    return {"action": "expired_only"}


def get_active_offers_for_rider(rider_id: str) -> dict[str, Any]:
    now = timezone.now()
    offers = (
        OrderOffer.objects.filter(
            rider_id=rider_id,
            status=OfferStatus.PENDING,
            expires_at__gt=now,
            order__status=OrderStatus.READY,
            order__rider__isnull=True,
        )
        .order_by("created_at")
    )
    return {
        "offers": [
            {
                "offer_id": str(o.id),
                "order_id": str(o.order_id),
                "batched": o.batched,
                "distance_km": o.distance_km,
                "expires_at": o.expires_at.isoformat(),
            }
            for o in offers
        ]
    }


def accept_offer(rider_id: str, offer_id: str) -> dict[str, Any]:
    """
    Concurrency-safe offer accept guaranteeing ZERO double assignments and
    ZERO capacity overflows under heavy parallel load.

    Deterministic lock order inside transaction.atomic():
        1. Order.objects.select_for_update()
        2. RiderProfile.objects.select_for_update()
        3. OrderOffer.objects.select_for_update()

    NOTE: Status mutations like EXPIRED/SUPERSEDED are saved and COMMITTED
    before raising APIError(409) outside the atomic block.
    """
    try:
        peek = OrderOffer.objects.only("id", "order_id", "rider_id").get(id=offer_id)
    except (OrderOffer.DoesNotExist, ValueError) as exc:
        raise APIError(404, "OFFER_NOT_FOUND", f"Offer {offer_id} not found") from exc

    if str(peek.rider_id) != str(rider_id):
        raise APIError(403, "FORBIDDEN", "This offer does not belong to the specified rider")

    conflict: APIError | None = None
    result: dict[str, Any] = {}
    now = timezone.now()

    with transaction.atomic():
        # 1. Lock ORDER
        order = (
            Order.objects.select_for_update()
            .select_related("restaurant")
            .get(id=peek.order_id)
        )
        # 2. Lock RIDER
        rider = RiderProfile.objects.select_for_update().get(id=rider_id)
        # 3. Lock OFFER
        offer = OrderOffer.objects.select_for_update().get(id=offer_id)

        if str(offer.rider_id) != str(rider_id):
            conflict = APIError(403, "FORBIDDEN", "Offer does not belong to this rider")
        elif offer.status != OfferStatus.PENDING:
            code = "OFFER_EXPIRED" if offer.status == OfferStatus.EXPIRED else "OFFER_NOT_PENDING"
            conflict = APIError(409, code, f"Offer is already {offer.status}")
        elif now > offer.expires_at:
            offer.status = OfferStatus.EXPIRED
            offer.responded_at = now
            offer.save(update_fields=["status", "responded_at", "updated_at"])
            conflict = APIError(
                409,
                "OFFER_EXPIRED",
                "Offer has expired after the 30-second acceptance window",
            )
        elif order.rider_id is not None or order.status != OrderStatus.READY:
            offer.status = OfferStatus.SUPERSEDED
            offer.responded_at = now
            offer.save(update_fields=["status", "responded_at", "updated_at"])
            msg = (
                "Order has already been assigned to another rider"
                if order.rider_id is not None
                else f"Order is no longer READY (current status: {order.status})"
            )
            conflict = APIError(409, "ORDER_ALREADY_ASSIGNED", msg)
        elif rider.active_order_count >= rider.capacity:
            conflict = APIError(
                409,
                "CAPACITY_EXCEEDED",
                f"Rider is at full capacity ({rider.active_order_count}/{rider.capacity})",
            )
        else:
            live_loc = get_rider_live_location(str(rider.id))
            eta_seconds = calculate_eta_seconds(
                status=OrderStatus.READY,
                restaurant_lat=order.restaurant.lat,
                restaurant_lng=order.restaurant.lng,
                dropoff_lat=order.dropoff_lat,
                dropoff_lng=order.dropoff_lng,
                rider_lat=live_loc["lat"] if live_loc else None,
                rider_lng=live_loc["lng"] if live_loc else None,
            )

            # Atomically assign order, increment rider count, accept offer, cancel peer offers
            order.rider = rider
            order.batched = offer.batched
            order.eta_seconds = eta_seconds
            order.save(update_fields=["rider", "batched", "eta_seconds", "updated_at"])

            RiderProfile.objects.filter(id=rider.id).update(
                active_order_count=F("active_order_count") + 1,
                updated_at=now,
            )
            new_active_count = rider.active_order_count + 1

            offer.status = OfferStatus.ACCEPTED
            offer.responded_at = now
            offer.save(update_fields=["status", "responded_at", "updated_at"])

            OrderOffer.objects.filter(
                order=order, status=OfferStatus.PENDING
            ).exclude(id=offer.id).update(
                status=OfferStatus.CANCELLED,
                responded_at=now,
            )

            OrderEvent.objects.create(
                order=order,
                from_status=OrderStatus.READY,
                to_status=OrderStatus.READY,
                actor_id=str(rider.id),
                actor_role="rider",
                metadata={
                    "event": "rider_assigned",
                    "offer_id": str(offer.id),
                    "rider_id": str(rider.id),
                    "batched": offer.batched,
                },
            )

            result = {
                "offer_id": str(offer.id),
                "order_id": str(order.id),
                "rider_id": str(rider.id),
                "status": OfferStatus.ACCEPTED,
                "batched": offer.batched,
                "eta_seconds": eta_seconds,
                "active_order_count": new_active_count,
            }

            oid = str(order.id)
            rid = str(rider.id)
            batched = offer.batched
            now_iso = now.isoformat()
            rest_lat = order.restaurant.lat
            rest_lng = order.restaurant.lng
            dropoff_lat = order.dropoff_lat
            dropoff_lng = order.dropoff_lng

            def _after_accept() -> None:
                try:
                    r = get_redis()
                    pipe = r.pipeline()
                    pipe.zrem(RedisKeys.READY_ORDERS_GEO, oid)
                    active_orders_key = RedisKeys.rider_active_orders(rid)
                    pipe.sadd(active_orders_key, oid)
                    pipe.expire(active_orders_key, ACTIVE_ORDER_CACHE_TTL_SECONDS)
                    order_coords_key = RedisKeys.order_coords(oid)
                    pipe.hset(
                        order_coords_key,
                        mapping={
                            "status": OrderStatus.READY,
                            "restaurant_lat": str(rest_lat),
                            "restaurant_lng": str(rest_lng),
                            "dropoff_lat": str(dropoff_lat),
                            "dropoff_lng": str(dropoff_lng),
                            "rider_id": rid,
                            "eta_seconds": str(eta_seconds),
                            "updated_at": now_iso,
                        },
                    )
                    pipe.expire(order_coords_key, ACTIVE_ORDER_CACHE_TTL_SECONDS)
                    pipe.execute()
                except Exception:
                    pass
                publish_tracking_event(
                    oid,
                    "status_update",
                    {
                        "order_id": oid,
                        "status": OrderStatus.READY,
                        "rider_id": rid,
                        "rider_location": live_loc,
                        "eta_seconds": eta_seconds,
                        "batched": batched,
                        "updated_at": now_iso,
                    },
                )
                publish_tracking_event(
                    oid,
                    "eta_update",
                    {
                        "order_id": oid,
                        "status": OrderStatus.READY,
                        "eta_seconds": eta_seconds,
                        "updated_at": now_iso,
                    },
                )

            transaction.on_commit(_after_accept)

    if conflict is not None:
        raise conflict
    return result


def reject_offer(rider_id: str, offer_id: str) -> dict[str, Any]:
    from dispatch.tasks import dispatch_order

    try:
        peek = OrderOffer.objects.only("id", "order_id", "rider_id").get(id=offer_id)
    except (OrderOffer.DoesNotExist, ValueError) as exc:
        raise APIError(404, "OFFER_NOT_FOUND", f"Offer {offer_id} not found") from exc

    if str(peek.rider_id) != str(rider_id):
        raise APIError(403, "FORBIDDEN", "This offer does not belong to the specified rider")

    now = timezone.now()
    with transaction.atomic():
        order = Order.objects.select_for_update().get(id=peek.order_id)
        offer = OrderOffer.objects.select_for_update().get(id=offer_id)

        if offer.status != OfferStatus.PENDING:
            raise APIError(409, "OFFER_NOT_PENDING", f"Offer is already {offer.status}")

        offer.status = OfferStatus.REJECTED
        offer.responded_at = now
        offer.save(update_fields=["status", "responded_at", "updated_at"])

        if order.status == OrderStatus.READY and order.rider_id is None:
            prior = list(
                OrderOffer.objects.filter(order=order).values_list("rider_id", flat=True)
            )
            excluded = list({str(r) for r in prior} | {str(rider_id)})
            oid = str(order.id)

            def _redispatch() -> None:
                dispatch_order.delay(
                    oid,
                    attempt=len(excluded) + 1,
                    excluded_rider_ids=excluded,
                )

            transaction.on_commit(_redispatch)

    return {"offer_id": str(offer_id), "order_id": str(peek.order_id), "status": OfferStatus.REJECTED}
