from typing import Any

from django.utils import timezone

from core.geo import calculate_eta_seconds, haversine_km
from core.redis_client import RedisKeys, get_redis
from dispatch.models import OfferStatus
from orders.models import Order, OrderStatus, PaymentStatus
from orders.services import get_rider_live_location
from support.models import DelayClassification, DelayReasonCode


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


def classify_delay_reason(order_id: str) -> dict[str, Any]:
    """Tool 4: Classify structured ops delay reason and persist it in DelayClassification."""
    order = Order.objects.prefetch_related("offers").get(id=order_id)
    now = timezone.now()
    offers = list(order.offers.all())

    expired_offers = sum(1 for o in offers if o.status == OfferStatus.EXPIRED)
    rejected_offers = sum(1 for o in offers if o.status == OfferStatus.REJECTED)
    pending_offers = sum(
        1 for o in offers if o.status == OfferStatus.PENDING and o.expires_at > now
    )

    mins_created = (now - order.created_at).total_seconds() / 60.0
    mins_accepted = (now - order.accepted_at).total_seconds() / 60.0 if order.accepted_at else 0.0
    mins_ready = (now - order.ready_at).total_seconds() / 60.0 if order.ready_at else 0.0
    mins_picked = (now - order.picked_up_at).total_seconds() / 60.0 if order.picked_up_at else 0.0

    classification = DelayReasonCode.ON_TIME
    reason = "Order is progressing within normal operational thresholds."

    if order.status == OrderStatus.PLACED and order.payment_status != PaymentStatus.PAID:
        classification = DelayReasonCode.PAYMENT_PENDING
        reason = (
            f"Order cannot be accepted by the restaurant because payment status is "
            f"{order.payment_status}."
        )
    elif order.status == OrderStatus.ACCEPTED and mins_accepted > 15.0:
        classification = DelayReasonCode.RESTAURANT_PREP_DELAY
        reason = (
            f"Order has been in ACCEPTED (preparation) status for {mins_accepted:.1f} minutes "
            "without transitioning to READY."
        )
    elif order.status == OrderStatus.READY and order.rider_id is None:
        if expired_offers >= 1:
            classification = DelayReasonCode.OFFER_TIMEOUTS
            reason = (
                f"{expired_offers} rider offer(s) expired after the 30s window "
                f"({rejected_offers} rejected). Dispatch is retrying."
            )
        elif pending_offers == 0:
            classification = DelayReasonCode.NO_RIDERS_AVAILABLE
            reason = (
                f"No eligible online rider is currently assigned or holds an active offer "
                f"after {mins_ready:.1f} minutes in READY status."
            )
    elif order.status == OrderStatus.READY and order.rider_id is not None and mins_ready > 12.0:
        classification = DelayReasonCode.RIDER_EN_ROUTE_DELAY
        reason = (
            f"Assigned rider has not picked up the order {mins_ready:.1f} minutes "
            "after it became READY."
        )
    elif order.status == OrderStatus.PICKED_UP and mins_picked > 25.0:
        classification = DelayReasonCode.RIDER_EN_ROUTE_DELAY
        reason = f"Order has been in transit for {mins_picked:.1f} minutes since pickup."

    metrics = {
        "status": order.status,
        "payment_status": order.payment_status,
        "minutes_since_created": round(mins_created, 2),
        "minutes_since_accepted": round(mins_accepted, 2),
        "minutes_since_ready": round(mins_ready, 2),
        "minutes_since_pickup": round(mins_picked, 2),
        "expired_offers": expired_offers,
        "rejected_offers": rejected_offers,
        "pending_offers": pending_offers,
        "total_offers": len(offers),
        "surge_multiplier": order.surge_multiplier,
    }

    logged = DelayClassification.objects.create(
        order=order,
        classification=classification,
        reason=reason,
        metrics=metrics,
    )

    return {
        "order_id": str(order.id),
        "classification": str(classification),
        "reason": reason,
        "metrics": metrics,
        "logged_id": str(logged.id),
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
            "parameters": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_rider_live_location_and_eta",
            "description": "Fetch assigned rider online heartbeat, live GPS coordinates from Redis, distances, and ETA.",
            "parameters": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_order_timeline_and_offers",
            "description": "Fetch order transition events and all dispatch offers with statuses.",
            "parameters": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "classify_delay_reason",
            "description": "Classify and persist the structured ops delay reason in DelayClassification table.",
            "parameters": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
            },
        },
    },
]
