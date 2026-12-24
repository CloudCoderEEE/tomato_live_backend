from core.exceptions import APIError
from orders.models import OrderStatus, PaymentStatus

LEGAL_TRANSITIONS: dict[str, tuple[str, ...]] = {
    OrderStatus.PLACED: (OrderStatus.ACCEPTED, OrderStatus.CANCELLED),
    OrderStatus.ACCEPTED: (OrderStatus.READY, OrderStatus.CANCELLED),
    OrderStatus.READY: (OrderStatus.PICKED_UP, OrderStatus.CANCELLED),
    OrderStatus.PICKED_UP: (OrderStatus.DELIVERED,),
    OrderStatus.DELIVERED: (),
    OrderStatus.CANCELLED: (),
}


def validate_order_transition(
    *,
    current_status: str,
    next_status: str,
    payment_status: str,
    actor_role: str,
    is_restaurant_owner: bool,
    is_order_customer: bool,
    is_assigned_rider: bool,
    has_rider: bool = True,
) -> None:
    # Strangers learn nothing about the order, not even its status
    if not (
        actor_role == "admin"
        or (actor_role == "restaurant" and is_restaurant_owner)
        or (actor_role == "customer" and is_order_customer)
        or (actor_role == "rider" and is_assigned_rider)
    ):
        raise APIError(403, "FORBIDDEN", "You are not authorized to update this order")

    if current_status == next_status:
        raise APIError(
            409,
            "ILLEGAL_TRANSITION",
            f"Order is already in status {current_status}",
            [{"from": current_status, "to": next_status}],
        )

    allowed = LEGAL_TRANSITIONS.get(current_status, ())
    if next_status not in allowed:
        raise APIError(
            409,
            "ILLEGAL_TRANSITION",
            f"Cannot transition order from {current_status} to {next_status}",
            [{"from": current_status, "to": next_status, "allowed": list(allowed)}],
        )

    # Cancellation rules
    if next_status == OrderStatus.CANCELLED:
        if current_status in (OrderStatus.PLACED, OrderStatus.ACCEPTED):
            can_cancel = (
                actor_role == "admin"
                or (actor_role == "customer" and is_order_customer)
                or (actor_role == "restaurant" and is_restaurant_owner)
            )
            if not can_cancel:
                raise APIError(
                    403,
                    "FORBIDDEN",
                    f"Only the customer, restaurant, or admin can cancel an order in {current_status}",
                )
            return
        if current_status == OrderStatus.READY:
            can_cancel = actor_role == "admin" or (
                actor_role == "restaurant" and is_restaurant_owner
            )
            if not can_cancel:
                raise APIError(
                    403,
                    "FORBIDDEN",
                    "Only the restaurant or admin can cancel a READY order",
                )
            return

    # Forward transitions
    if next_status == OrderStatus.ACCEPTED:
        if not (actor_role == "admin" or (actor_role == "restaurant" and is_restaurant_owner)):
            raise APIError(403, "FORBIDDEN", "Only the restaurant or admin can accept an order")
        if payment_status != PaymentStatus.PAID:
            raise APIError(
                409,
                "PAYMENT_REQUIRED",
                f"Cannot accept order while payment_status is {payment_status}. Payment must be PAID first.",
                [{"payment_status": payment_status}],
            )
        return

    if next_status == OrderStatus.READY:
        if not (actor_role == "admin" or (actor_role == "restaurant" and is_restaurant_owner)):
            raise APIError(
                403,
                "FORBIDDEN",
                "Only the restaurant or admin can mark an order READY",
            )
        return

    if next_status in (OrderStatus.PICKED_UP, OrderStatus.DELIVERED):
        if not (actor_role == "admin" or (actor_role == "rider" and is_assigned_rider)):
            raise APIError(
                403,
                "FORBIDDEN",
                f"Only the assigned rider or admin can mark an order {next_status}",
            )
        if not has_rider:
            raise APIError(
                409, "RIDER_NOT_ASSIGNED", "No rider has accepted this order yet"
            )
        return
