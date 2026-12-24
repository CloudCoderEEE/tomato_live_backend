from django.http import HttpRequest, JsonResponse
from ninja import Router

from core.auth import jwt_auth, require_roles
from core.exceptions import APIError
from core.schemas import errors
from orders.models import Order
from orders.schemas import OrderCreateIn, OrderListOut, OrderOut, OrderStatusIn
from orders.services import (
    create_order,
    get_authorized_order,
    serialize_order,
    transition_order_status,
)

router = Router(tags=["Orders"])

IDEMPOTENCY_HEADER = {
    "parameters": [
        {
            "in": "header",
            "name": "Idempotency-Key",
            "required": True,
            "schema": {"type": "string", "maxLength": 200},
            "description": "Unique per order attempt. Repeating it returns the original order.",
        }
    ]
}
TRACK_DOCS = {
    "parameters": [
        {
            "in": "query",
            "name": "token",
            "required": False,
            "schema": {"type": "string"},
            "description": "JWT, for browser EventSource which cannot send an Authorization header.",
        }
    ],
    "responses": {
        200: {
            "description": "Server-Sent Events: snapshot, status_update, location_update, "
            "eta_update, then end once the order is DELIVERED or CANCELLED.",
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        }
    },
}


@router.post(
    "/orders",
    auth=jwt_auth,
    response={(200, 201): OrderOut, **errors(400, 401, 403, 404)},
    openapi_extra=IDEMPOTENCY_HEADER,
)
def create_order_view(request: HttpRequest, payload: OrderCreateIn):
    require_roles(request.auth, ("customer",))
    idempotency_key = request.headers.get("Idempotency-Key", "").strip()
    if not idempotency_key:
        raise APIError(
            400,
            "MISSING_IDEMPOTENCY_KEY",
            "Idempotency-Key header is required",
        )
    if len(idempotency_key) > 200:
        raise APIError(
            400, "INVALID_IDEMPOTENCY_KEY", "Idempotency-Key must be at most 200 characters"
        )

    order_data, replayed = create_order(
        customer_id=str(request.auth["sub"]),
        idempotency_key=idempotency_key,
        payload=payload,
    )
    response = JsonResponse(order_data, status=200 if replayed else 201)
    if replayed:
        response["X-Idempotent-Replay"] = "true"
    return response


@router.get("/orders", auth=jwt_auth, response={200: OrderListOut, **errors(401)})
def list_orders_view(request: HttpRequest, status: str | None = None, limit: int = 25):
    limit = max(1, min(limit, 100))
    qs = Order.objects.select_related("restaurant").order_by("-created_at")
    if status:
        qs = qs.filter(status=status)

    role = request.auth.get("role")
    sub = str(request.auth.get("sub", ""))
    actor_id = request.auth.get("actor_id")
    if role == "customer":
        qs = qs.filter(customer_id=sub)
    elif role == "restaurant":
        qs = qs.filter(restaurant__user_id=sub)
    elif role == "rider":
        qs = qs.filter(rider_id=actor_id) if actor_id else qs.none()

    return {"orders": [serialize_order(o, include_live_location=False) for o in qs[:limit]]}


@router.get(
    "/orders/{order_id}",
    auth=jwt_auth,
    response={200: OrderOut, **errors(401, 403, 404)},
)
def get_order_view(request: HttpRequest, order_id: str):
    return get_authorized_order(order_id, request.auth, include_live_location=True)


@router.get(
    "/orders/{order_id}/track",
    auth=jwt_auth,
    summary="Live order tracking (SSE)",
    response=errors(401, 403, 404),
    openapi_extra=TRACK_DOCS,
)
def track_order_docs(request: HttpRequest, order_id: str):
    """Stream order status, rider location and ETA in real time."""
    # Documentation only: config.urls routes this path to tracking.views.track_order_sse first
    raise APIError(404, "NOT_FOUND", "Tracking stream is not routed")


@router.post(
    "/orders/{order_id}/status",
    auth=jwt_auth,
    response={200: OrderOut, **errors(400, 401, 403, 404, 409)},
)
def update_order_status_view(
    request: HttpRequest,
    order_id: str,
    payload: OrderStatusIn,
):
    return transition_order_status(
        order_id=order_id,
        next_status=payload.status,
        claims=request.auth,
        reason=payload.reason,
    )
