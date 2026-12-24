from collections import Counter
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.db.models import Count
from django.utils import timezone

from core.geo import calculate_eta_seconds, haversine_km
from core.redis_client import RedisKeys, get_redis
from dispatch.models import OfferStatus
from orders.models import Order, OrderStatus, PaymentStatus
from orders.services import get_rider_live_location, prep_elapsed_seconds
from support.models import DelayClassification, DelayReasonCode

# Normal minutes per stage; beyond these the stage counts as late
ACCEPT_LIMIT_MIN = 5.0
PREP_LIMIT_MIN = 15.0
PICKUP_LIMIT_MIN = 12.0
TRANSIT_LIMIT_MIN = 25.0
OPS_ORDER_LIMIT = 500


def get_order_details(order_id: str) -> dict[str, Any]:
    """Tool 1: Fetch authoritative order details from PostgreSQL."""
    order = Order.objects.select_related("restaurant").get(id=order_id)
    return {
        "order_id": str(order.id),
        "status": order.status,
        "payment_status": order.payment_status,
        "total": float(order.total),
        "restaurant_name": order.restaurant.name,
        "restaurant_location": {"lat": order.restaurant.lat, "lng": order.restaurant.lng},
        "dropoff_location": {"lat": order.dropoff_lat, "lng": order.dropoff_lng},
        "rider_id": str(order.rider_id) if order.rider_id else None,
        "surge_multiplier": order.surge_multiplier,
        "batched": order.batched,
        "created_at": order.created_at.isoformat(),
        "accepted_at": order.accepted_at.isoformat() if order.accepted_at else None,
        "ready_at": order.ready_at.isoformat() if order.ready_at else None,
        "picked_up_at": order.picked_up_at.isoformat() if order.picked_up_at else None,
        "delivered_at": order.delivered_at.isoformat() if order.delivered_at else None,
        "cancelled_at": order.cancelled_at.isoformat() if order.cancelled_at else None,
        "cancel_reason": order.cancel_reason,
    }


def get_rider_live_location_and_eta(order_id: str) -> dict[str, Any]:
    """Tool 2: Fetch rider online TTL heartbeat, live Redis GPS coordinates, and calculated ETA."""
    order = Order.objects.select_related("restaurant", "rider").get(id=order_id)
    rider_location: dict[str, float] | None = None
    rider_online = False

    if order.rider_id:
        rider_location = get_rider_live_location(str(order.rider_id))
        try:
            rider_online = bool(get_redis().exists(RedisKeys.rider_online(str(order.rider_id))))
        except Exception:
            rider_online = False

    eta_seconds = calculate_eta_seconds(
        status=order.status,
        restaurant_lat=order.restaurant.lat,
        restaurant_lng=order.restaurant.lng,
        dropoff_lat=order.dropoff_lat,
        dropoff_lng=order.dropoff_lng,
        rider_lat=rider_location["lat"] if rider_location else None,
        rider_lng=rider_location["lng"] if rider_location else None,
        prep_elapsed_seconds=prep_elapsed_seconds(order),
    )

    dist_rest = (
        round(
            haversine_km(
                rider_location["lat"],
                rider_location["lng"],
                order.restaurant.lat,
                order.restaurant.lng,
            ),
            2,
        )
        if rider_location
        else None
    )
    dist_drop = (
        round(
            haversine_km(
                rider_location["lat"],
                rider_location["lng"],
                order.dropoff_lat,
                order.dropoff_lng,
            ),
            2,
        )
        if rider_location
        else None
    )

    return {
        "order_id": str(order.id),
        "status": order.status,
        "rider_id": str(order.rider_id) if order.rider_id else None,
        "rider_name": order.rider.name if order.rider else None,
        "rider_online": rider_online,
        "rider_location": rider_location,
        "eta_seconds": eta_seconds,
        "distance_to_restaurant_km": dist_rest,
        "distance_to_customer_km": dist_drop,
    }


def get_order_timeline_and_offers(order_id: str) -> dict[str, Any]:
    """Tool 3: Fetch full order transition history and dispatch offer records."""
    order = Order.objects.prefetch_related("events", "offers").get(id=order_id)
    events = [
        {
            "from_status": ev.from_status,
            "to_status": ev.to_status,
            "actor_role": ev.actor_role,
            "created_at": ev.created_at.isoformat(),
            "metadata": ev.metadata,
        }
        for ev in order.events.all()
    ]
    offers_qs = list(order.offers.all().order_by("created_at"))
    offers = [
        {
            "offer_id": str(o.id),
            "rider_id": str(o.rider_id),
            "status": o.status,
            "batched": o.batched,
            "distance_km": o.distance_km,
            "expires_at": o.expires_at.isoformat(),
            "responded_at": o.responded_at.isoformat() if o.responded_at else None,
            "created_at": o.created_at.isoformat(),
        }
        for o in offers_qs
    ]
    summary = {
        "total": len(offers_qs),
        "pending": sum(1 for o in offers_qs if o.status == OfferStatus.PENDING),
        "accepted": sum(1 for o in offers_qs if o.status == OfferStatus.ACCEPTED),
        "expired": sum(1 for o in offers_qs if o.status == OfferStatus.EXPIRED),
        "rejected": sum(1 for o in offers_qs if o.status == OfferStatus.REJECTED),
        "cancelled": sum(1 for o in offers_qs if o.status == OfferStatus.CANCELLED),
        "superseded": sum(1 for o in offers_qs if o.status == OfferStatus.SUPERSEDED),
    }
    return {
        "order_id": str(order.id),
        "events": events,
        "offers": offers,
        "offer_summary": summary,
    }


def _minutes(start: datetime | None, end: datetime | None) -> float:
    return max(0.0, (end - start).total_seconds() / 60.0) if start and end else 0.0


def assess_delay(order: Order) -> dict[str, Any]:
    """Classify why an order is (or was) late, from its timestamps and offers. No writes."""
    now = timezone.now()
    offers = list(order.offers.all())
    expired = sum(1 for o in offers if o.status == OfferStatus.EXPIRED)
    rejected = sum(1 for o in offers if o.status == OfferStatus.REJECTED)
    pending = sum(1 for o in offers if o.status == OfferStatus.PENDING and o.expires_at > now)

    # Each stage runs until the next one starts, or until now / the end of the order
    end = order.delivered_at or order.cancelled_at or now
    to_accept = _minutes(order.created_at, order.accepted_at or end)
    to_cook = _minutes(order.accepted_at, order.ready_at or end)
    to_pick_up = _minutes(order.ready_at, order.picked_up_at or end)
    to_deliver = _minutes(order.picked_up_at, end)

    code, reason = DelayReasonCode.ON_TIME, "Every stage so far is within its normal time."
    if order.status == OrderStatus.CANCELLED:
        code = DelayReasonCode.ORDER_CANCELLED
        reason = "The order was cancelled" + (
            f": {order.cancel_reason}." if order.cancel_reason else "."
        )
    elif order.status == OrderStatus.PLACED and order.payment_status != PaymentStatus.PAID:
        code = DelayReasonCode.PAYMENT_PENDING
        reason = (
            f"The restaurant cannot accept the order while its payment is {order.payment_status}."
        )
    elif (
        order.status == OrderStatus.READY
        and order.rider_id is None
        and not pending
        and to_pick_up * 60 > settings.DISPATCH_MAX_WAIT_SECONDS
    ):
        code = DelayReasonCode.OFFER_TIMEOUTS if expired else DelayReasonCode.NO_RIDERS_AVAILABLE
        reason = (
            f"No rider accepted the order in {to_pick_up:.1f} minutes ({expired} offer(s) lapsed); "
            "automatic dispatch has stopped and our operations team needs to step in."
        )
    elif order.status == OrderStatus.READY and order.rider_id is None and expired:
        code = DelayReasonCode.OFFER_TIMEOUTS
        reason = (
            f"{expired} rider offer(s) lapsed without an answer ({rejected} declined); "
            "the order is being offered to other riders."
        )
    elif order.status == OrderStatus.READY and order.rider_id is None and not pending:
        code = DelayReasonCode.NO_RIDERS_AVAILABLE
        reason = f"No rider has been available in the {to_pick_up:.1f} minutes since it was ready."
    else:
        # The stage that overran its normal time the most explains the delay
        slow_pickup = (
            DelayReasonCode.OFFER_TIMEOUTS if expired else DelayReasonCode.RIDER_EN_ROUTE_DELAY
        )
        stages = [
            (to_accept - ACCEPT_LIMIT_MIN, DelayReasonCode.RESTAURANT_ACCEPT_DELAY,
             f"The restaurant took {to_accept:.1f} minutes to accept the order."
             if order.accepted_at else
             f"The restaurant has not accepted the order after {to_accept:.1f} minutes."),
            (to_cook - PREP_LIMIT_MIN, DelayReasonCode.RESTAURANT_PREP_DELAY,
             f"Preparing the food took {to_cook:.1f} minutes."
             if order.ready_at else
             f"The food has been in preparation for {to_cook:.1f} minutes."),
            (to_pick_up - PICKUP_LIMIT_MIN, slow_pickup,
             f"The food waited {to_pick_up:.1f} minutes for pickup"
             + (f" after {expired} rider offer(s) lapsed." if expired else ".")),
            (to_deliver - TRANSIT_LIMIT_MIN, DelayReasonCode.RIDER_EN_ROUTE_DELAY,
             f"The trip to the customer took {to_deliver:.1f} minutes."
             if order.delivered_at else
             f"The rider has been on the way for {to_deliver:.1f} minutes."),
        ]
        overrun, stage_code, stage_reason = max(stages, key=lambda x: x[0])
        if overrun > 0:
            code, reason = stage_code, stage_reason

    return {
        "order_id": str(order.id),
        "classification": code.value,
        "reason": reason,
        "metrics": {
            "status": order.status,
            "payment_status": order.payment_status,
            "minutes_to_accept": round(to_accept, 2),
            "minutes_to_cook": round(to_cook, 2),
            "minutes_to_pick_up": round(to_pick_up, 2),
            "minutes_to_deliver": round(to_deliver, 2),
            "expired_offers": expired,
            "rejected_offers": rejected,
            "pending_offers": pending,
            "total_offers": len(offers),
            "surge_multiplier": order.surge_multiplier,
        },
    }


def classify_delay_reason(order_id: str) -> dict[str, Any]:
    """Tool 4: classify the delay and log it for ops whenever the verdict changes."""
    order = Order.objects.prefetch_related("offers").get(id=order_id)
    result = assess_delay(order)
    latest = order.delay_classifications.order_by("-created_at").first()
    if latest is None or latest.classification != result["classification"]:
        DelayClassification.objects.create(
            order=order,
            classification=result["classification"],
            reason=result["reason"],
            metrics=result["metrics"],
        )
    return result


def delay_report(hours: int) -> dict[str, Any]:
    """Ops view: which open orders are late right now and why, plus recently logged reasons."""
    open_orders = (
        Order.objects.exclude(status__in=(OrderStatus.DELIVERED, OrderStatus.CANCELLED))
        .prefetch_related("offers")
        .order_by("created_at")
    )
    late = [
        a
        for a in map(assess_delay, open_orders[:OPS_ORDER_LIMIT])
        if a["classification"] != DelayReasonCode.ON_TIME
    ]
    logged = (
        DelayClassification.objects.filter(created_at__gte=timezone.now() - timedelta(hours=hours))
        .values_list("classification")
        .annotate(n=Count("id"))
    )
    return {
        "late_now": dict(Counter(a["classification"] for a in late)),
        "orders": late,
        "logged": dict(logged),
        "window_hours": hours,
    }


TOOL_REGISTRY = {
    "get_order_details": get_order_details,
    "get_rider_live_location_and_eta": get_rider_live_location_and_eta,
    "get_order_timeline_and_offers": get_order_timeline_and_offers,
    "classify_delay_reason": classify_delay_reason,
}

OPENAI_TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "get_order_details",
            "description": "Fetch authoritative order status, payment status, total, restaurant, dropoff, and timestamps.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_rider_live_location_and_eta",
            "description": "Fetch assigned rider online heartbeat, live GPS coordinates from Redis, distances, and ETA.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_order_timeline_and_offers",
            "description": "Fetch order transition events and all dispatch offers with statuses.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "classify_delay_reason",
            "description": "Classify and persist the structured ops delay reason in DelayClassification table.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]
