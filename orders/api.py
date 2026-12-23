from django.http import HttpRequest, JsonResponse
from ninja import Router

from core.auth import jwt_auth, require_roles
from core.exceptions import APIError
from orders.models import Order
from orders.schemas import OrderCreateIn, OrderStatusIn
from orders.services import (
    create_order,
    get_authorized_order,
    serialize_order,
    transition_order_status,
)

router = Router(tags=["Orders"])


@router.post("/orders", auth=jwt_auth)
def create_order_view(request: HttpRequest, payload: OrderCreateIn):
    require_roles(request.auth, ("customer",))
    idempotency_key = request.headers.get("Idempotency-Key", "").strip()
    if not idempotency_key:
        raise APIError(
            400,
            "MISSING_IDEMPOTENCY_KEY",
            "Idempotency-Key header is required",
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


@router.get("/orders", auth=jwt_auth)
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


@router.get("/orders/{order_id}", auth=jwt_auth)
def get_order_view(request: HttpRequest, order_id: str):
    return get_authorized_order(order_id, request.auth, include_live_location=True)


@router.post("/orders/{order_id}/status", auth=jwt_auth)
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
