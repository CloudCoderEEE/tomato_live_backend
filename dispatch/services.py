import uuid
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Prefetch, Q
from django.utils import timezone

from accounts.models import RiderProfile
from core.exceptions import APIError, INVALID_ID_ERRORS
from core.geo import calculate_batch_detour_km, calculate_eta_seconds
from core.redis_client import (
    ACTIVE_ORDER_CACHE_TTL_SECONDS,
    RedisKeys,
    get_redis,
    publish_tracking_event,
)
from dispatch.models import OfferStatus, OrderOffer
from orders.models import Order, OrderEvent, OrderStatus
from orders.services import compute_zone_surge, get_rider_live_location

CANDIDATE_CHUNK = 100
SWEEP_LIMIT = 200


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
        return True
    except ValueError:
        return False


def _live_pending(now) -> Q:
    return Q(status=OfferStatus.PENDING, expires_at__gt=now)


def _find_candidates(order: Order, previously_offered: dict[str, Any], surge: float) -> list[dict]:
    """
    Rank riders who could take this order, best first.

    Preference order: riders not asked yet, then riders whose earlier offer lapsed
    (longest ago first). Within each group an idle rider or a route-compatible batch
    beats a rider who merely has spare capacity, and nearer beats further.
    """
    now = timezone.now()
    r = get_redis()
    rest = order.restaurant
    reject_cutoff = now - timedelta(seconds=settings.REJECT_COOLDOWN_SECONDS)
    max_detour = settings.BATCH_MAX_DETOUR_KM * surge  # busier zone -> batch harder
    seen: set[str] = set()
    found: list[dict[str, Any]] = []

    for radius_km in settings.DISPATCH_RADII_KM:
        ring = r.geosearch(
            RedisKeys.RIDERS_GEO,
            longitude=rest.lng,
            latitude=rest.lat,
            radius=radius_km,
            unit="km",
            withdist=True,
            sort="ASC",
        ) or []
        ring = [(str(m), float(d)) for m, d in ring if str(m) not in seen and _is_uuid(str(m))]
        seen.update(rid for rid, _ in ring)

        # Walk outwards in chunks, so a crowd of busy riders can never hide a free one
        for i in range(0, len(ring), CANDIDATE_CHUNK):
            chunk = ring[i : i + CANDIDATE_CHUNK]
            flags = r.mget([RedisKeys.rider_online(rid) for rid, _ in chunk])
            distances = {rid: dist for (rid, dist), flag in zip(chunk, flags) if flag}
            if not distances:
                continue
            riders = RiderProfile.objects.filter(
                id__in=list(distances), active_order_count__lt=F("capacity")
            ).prefetch_related(
                # Only live rows: a rider's full history grows without bound
                Prefetch(
                    "orders",
                    queryset=Order.objects.filter(
                        status__in=(OrderStatus.READY, OrderStatus.PICKED_UP)
                    ).select_related("restaurant"),
                    to_attr="active_orders",
                ),
                Prefetch(
                    "offers",
                    queryset=OrderOffer.objects.filter(_live_pending(now)),
                    to_attr="pending_offers",
                ),
            )
            for rider in riders:
                rid = str(rider.id)
                if rider.active_order_count + len(rider.pending_offers) >= rider.capacity:
                    continue
                last = previously_offered.get(rid)
                if last and last["rejected"] and last["at"] > reject_cutoff:
                    continue

                dist_km = distances[rid]
                tier, score, batched, detour = 0, dist_km, False, None
                if rider.active_order_count > 0:
                    tier, score = 1, dist_km
                    if (
                        settings.ENABLE_BATCHING
                        and rider.active_order_count == 1
                        and len(rider.active_orders) == 1
                    ):
                        current = rider.active_orders[0]
                        check = calculate_batch_detour_km(
                            current.restaurant.lat,
                            current.restaurant.lng,
                            current.dropoff_lat,
                            current.dropoff_lng,
                            rest.lat,
                            rest.lng,
                            order.dropoff_lat,
                            order.dropoff_lng,
                            max_detour_km=max_detour,
                        )
                        if check["compatible"]:
                            detour = float(check["detour_km"])
                            tier, batched = 0, True
                            score = dist_km + detour * 0.5 + 0.35
                found.append(
                    {
                        "rider_id": rid,
                        "distance_km": dist_km,
                        "batched": batched,
                        "detour_km": detour,
                        "rank": (
                            1 if last else 0,
                            last["at"].timestamp() if last else 0.0,
                            tier,
                            score,
                        ),
                    }
                )
            if any(c["rank"][0] == 0 and c["rank"][2] == 0 for c in found):
                return sorted(found, key=lambda c: c["rank"])

    return sorted(found, key=lambda c: c["rank"])


def _try_create_offer(order_id: str, candidate: dict[str, Any], surge: float) -> dict[str, Any]:
    """
    Offer the order to one candidate, re-checking everything under row locks
    (Order -> RiderProfile, the same order accept_offer uses). One transaction per
    candidate, so a dispatcher never holds two rider locks at once.
    """
    from dispatch.tasks import handle_offer_timeout

    with transaction.atomic():
        order = Order.objects.select_for_update().get(id=order_id)
        if order.status != OrderStatus.READY or order.rider_id is not None:
            return {"action": "order_claimed_concurrently"}

        now = timezone.now()
        if OrderOffer.objects.filter(_live_pending(now), order=order).exists():
            return {"action": "offer_already_pending"}

        rider = RiderProfile.objects.select_for_update().get(id=candidate["rider_id"])
        pending = OrderOffer.objects.filter(_live_pending(now), rider=rider).count()
        if rider.active_order_count + pending >= rider.capacity:
            return {"action": "rider_full"}

        order.surge_multiplier = surge
        order.save(update_fields=["surge_multiplier", "updated_at"])
        offer = OrderOffer.objects.create(
            order=order,
            rider=rider,
            status=OfferStatus.PENDING,
            batched=candidate["batched"],
            distance_km=candidate["distance_km"],
            detour_km=candidate["detour_km"],
            expires_at=now + timedelta(seconds=settings.OFFER_TIMEOUT_SECONDS),
        )
        offer_id = str(offer.id)
        transaction.on_commit(
            lambda: handle_offer_timeout.apply_async(
                args=[offer_id], countdown=settings.OFFER_TIMEOUT_SECONDS
            )
        )
    return {
        "action": "offer_created",
        "offer_id": offer_id,
        "rider_id": candidate["rider_id"],
        "batched": candidate["batched"],
        "surge_multiplier": surge,
    }


def run_dispatch_order(
    order_id: str,
    attempt: int = 1,
    excluded_rider_ids: list[str] | None = None,
) -> dict[str, Any]:
    """
    Find the best rider for a READY order and offer it to them (runs in Celery).

    excluded_rider_ids are riders already asked; they are only asked again when nobody
    else can take the order. When no rider is found the task retries quickly up to
    DISPATCH_MAX_ATTEMPTS, after which run_dispatch_sweep keeps the order alive.
    """
    from dispatch.tasks import dispatch_order

    try:
        order = Order.objects.select_related("restaurant").get(id=order_id)
    except (Order.DoesNotExist, *INVALID_ID_ERRORS):
        return {"action": "order_not_found"}

    if order.status != OrderStatus.READY or order.rider_id is not None:
        return {"action": "order_not_dispatchable"}

    now = timezone.now()
    max_wait = timedelta(seconds=settings.DISPATCH_MAX_WAIT_SECONDS)
    if order.ready_at and now - order.ready_at > max_wait:
        return {"action": "escalated_to_ops"}

    offers = list(order.offers.order_by("created_at"))
    for off in offers:
        if off.status == OfferStatus.PENDING and off.expires_at > now:
            return {"action": "offer_already_pending", "offer_id": str(off.id)}

    previously_offered: dict[str, Any] = {
        str(rid): {"at": order.ready_at or now, "rejected": False}
        for rid in (excluded_rider_ids or [])
    }
    for off in offers:
        previously_offered[str(off.rider_id)] = {
            "at": off.created_at,
            "rejected": off.status == OfferStatus.REJECTED,
        }

    surge = compute_zone_surge(order.restaurant.lat, order.restaurant.lng)
    for candidate in _find_candidates(order, previously_offered, surge):
        outcome = _try_create_offer(order_id, candidate, surge)
        if outcome["action"] != "rider_full":
            return outcome

    if attempt < settings.DISPATCH_MAX_ATTEMPTS:
        dispatch_order.apply_async(
            args=[str(order.id)],
            kwargs={"attempt": attempt + 1},
            countdown=settings.DISPATCH_RETRY_DELAY_SECONDS,
        )
        return {"action": "requeued_no_riders", "attempt": attempt + 1}
    return {"action": "left_for_sweep"}


def run_dispatch_sweep() -> dict[str, int]:
    """
    Safety net (Celery Beat). Postgres, not the queue, is the source of truth, so orders
    survive lost tasks, worker restarts and long rider shortages: lapsed offers are
    expired, and every READY order without a rider or a live offer is dispatched again,
    longest-waiting first. Orders older than DISPATCH_MAX_WAIT_SECONDS are left to ops
    (GET /api/support/delays), so abandoned ones do not take riders from fresh ones.
    """
    from dispatch.tasks import dispatch_order

    now = timezone.now()
    lapsed = OrderOffer.objects.filter(
        status=OfferStatus.PENDING, expires_at__lt=now - timedelta(seconds=5)
    ).order_by("expires_at")
    expired = 0
    for offer_id in list(lapsed.values_list("id", flat=True)[:SWEEP_LIMIT]):
        if run_offer_timeout(str(offer_id))["action"] != "already_resolved":
            expired += 1

    live = OrderOffer.objects.filter(_live_pending(now), order=OuterRef("pk"))
    waiting = Order.objects.filter(
        ~Exists(live),
        status=OrderStatus.READY,
        rider__isnull=True,
        ready_at__lt=now - timedelta(seconds=5),
        ready_at__gte=now - timedelta(seconds=settings.DISPATCH_MAX_WAIT_SECONDS),
    ).order_by("ready_at")
    ids = [str(i) for i in waiting.values_list("id", flat=True)[:SWEEP_LIMIT]]
    for oid in ids:
        # attempt=MAX: one try, no retry chain; the next sweep is the retry
        dispatch_order.delay(oid, attempt=settings.DISPATCH_MAX_ATTEMPTS)
    return {"offers_expired": expired, "orders_redispatched": len(ids)}


def _redispatch_on_commit(order: Order) -> int:
    """Move the order on to the next rider once the current transaction commits."""
    from dispatch.tasks import dispatch_order

    asked = sorted(
        {str(r) for r in OrderOffer.objects.filter(order=order).values_list("rider_id", flat=True)}
    )
    oid = str(order.id)
    transaction.on_commit(
        lambda: dispatch_order.delay(oid, attempt=len(asked) + 1, excluded_rider_ids=asked)
    )
    return len(asked)


def run_offer_timeout(offer_id: str) -> dict[str, Any]:
    """
    Executed after 30s countdown by Celery.
    Marks PENDING offer as EXPIRED and re-enqueues dispatch_order excluding prior riders.
    """
    try:
        peek = OrderOffer.objects.only("id", "order_id", "rider_id").get(id=offer_id)
    except (OrderOffer.DoesNotExist, *INVALID_ID_ERRORS):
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
            return {
                "action": "expired_and_redispatched",
                "excluded_count": _redispatch_on_commit(order),
            }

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
    except (OrderOffer.DoesNotExist, *INVALID_ID_ERRORS) as exc:
        raise APIError(404, "OFFER_NOT_FOUND", f"Offer {offer_id} not found") from exc

    if str(peek.rider_id) != str(rider_id):
        raise APIError(403, "FORBIDDEN", "This offer does not belong to the specified rider")

    conflict: APIError | None = None
    result: dict[str, Any] = {}

    with transaction.atomic():
        # 1. Lock ORDER
        order = (
            Order.objects.select_for_update(of=("self",))
            .select_related("restaurant")
            .get(id=peek.order_id)
        )
        # 2. Lock RIDER
        rider = RiderProfile.objects.select_for_update().get(id=rider_id)
        # 3. Lock OFFER
        offer = OrderOffer.objects.select_for_update().get(id=offer_id)
        # Read the clock only now: waiting for the locks may have outlived the offer
        now = timezone.now()

        if str(offer.rider_id) != str(rider_id):
            conflict = APIError(403, "FORBIDDEN", "Offer does not belong to this rider")
        elif offer.status != OfferStatus.PENDING:
            code = "OFFER_EXPIRED" if offer.status == OfferStatus.EXPIRED else "OFFER_NOT_PENDING"
            conflict = APIError(409, code, f"Offer is already {offer.status}")
        elif now > offer.expires_at:
            offer.status = OfferStatus.EXPIRED
            offer.responded_at = now
            offer.save(update_fields=["status", "responded_at", "updated_at"])
            has_other_pending = (
                OrderOffer.objects.filter(order=order, status=OfferStatus.PENDING)
                .exclude(id=offer.id)
                .exists()
            )
            if (
                order.rider_id is None
                and order.status == OrderStatus.READY
                and not has_other_pending
            ):
                _redispatch_on_commit(order)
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
            # This rider cannot take it, so do not make the food wait out the 30 seconds
            offer.status = OfferStatus.SUPERSEDED
            offer.responded_at = now
            offer.save(update_fields=["status", "responded_at", "updated_at"])
            _redispatch_on_commit(order)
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
    try:
        peek = OrderOffer.objects.only("id", "order_id", "rider_id").get(id=offer_id)
    except (OrderOffer.DoesNotExist, *INVALID_ID_ERRORS) as exc:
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
            _redispatch_on_commit(order)

    return {"offer_id": str(offer_id), "order_id": str(peek.order_id), "status": OfferStatus.REJECTED}
