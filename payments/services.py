import hashlib
import hmac
import time
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from core.exceptions import APIError, INVALID_ID_ERRORS
from core.redis_client import publish_tracking_event
from orders.models import Order, PaymentStatus
from payments.models import Payment, WebhookEvent


def parse_signature_header(header: str | None) -> tuple[int, str]:
    if not header:
        raise APIError(401, "MISSING_SIGNATURE", "X-Signature header is required")

    ts_str = ""
    v1 = ""
    for part in header.split(","):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k == "t":
            ts_str = v
        elif k == "v1":
            v1 = v

    if not ts_str.isdigit() or not v1:
        raise APIError(
            401,
            "INVALID_SIGNATURE_FORMAT",
            "X-Signature must match t=<unix_seconds>,v1=<hex_hmac_sha256>",
        )
    return int(ts_str), v1


def verify_webhook_signature(
    raw_body: bytes,
    signature_header: str | None,
    *,
    secret: str | None = None,
    tolerance_seconds: int | None = None,
    now_ts: int | None = None,
) -> None:
    signing_secret = settings.PAYMENT_WEBHOOK_SECRET if secret is None else secret
    if not signing_secret:
        raise APIError(
            500,
            "WEBHOOK_SECRET_NOT_CONFIGURED",
            "PAYMENT_WEBHOOK_SECRET is not configured on the server",
        )

    ts, received_v1 = parse_signature_header(signature_header)
    tol = (
        settings.PAYMENT_WEBHOOK_TOLERANCE_SECONDS
        if tolerance_seconds is None
        else tolerance_seconds
    )
    current_ts = int(time.time()) if now_ts is None else now_ts

    if abs(current_ts - ts) > tol:
        raise APIError(
            401,
            "STALE_SIGNATURE_TIMESTAMP",
            f"Webhook timestamp exceeds allowed {tol}s skew window",
            [{"timestamp": ts, "now": current_ts, "skew_seconds": abs(current_ts - ts)}],
        )

    signed_payload = f"{ts}.".encode("utf-8") + raw_body
    expected_v1 = hmac.new(
        signing_secret.encode("utf-8"),
        signed_payload,
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(expected_v1, received_v1.lower()):
        raise APIError(
            401,
            "INVALID_SIGNATURE",
            "Webhook HMAC-SHA256 signature verification failed",
        )


def process_payment_webhook(payload: dict[str, Any]) -> dict[str, Any]:
    event_id = str(payload["id"]).strip()
    event_type = str(payload["type"]).strip()
    data = payload["data"]
    order_id = str(data["order_id"]).strip()
    amount = Decimal(str(data["amount"])).quantize(Decimal("0.01"))

    with transaction.atomic():
        if WebhookEvent.objects.filter(event_id=event_id).exists():
            return {
                "received": True,
                "duplicate": True,
                "event_id": event_id,
                "order_id": order_id,
            }

        try:
            order = Order.objects.select_for_update().get(id=order_id)
        except (Order.DoesNotExist, *INVALID_ID_ERRORS) as exc:
            raise APIError(404, "ORDER_NOT_FOUND", f"Order {order_id} not found") from exc

        # A parallel delivery of this event may have finished while we waited for the lock
        if WebhookEvent.objects.filter(event_id=event_id).exists():
            return {
                "received": True,
                "duplicate": True,
                "event_id": event_id,
                "order_id": order_id,
            }

        if event_type == "payment.succeeded" and amount != order.total:
            raise APIError(
                400,
                "AMOUNT_MISMATCH",
                f"Paid amount {amount} does not match the order total {order.total}",
                [{"amount": float(amount), "total": float(order.total)}],
            )

        try:
            WebhookEvent.objects.create(
                event_id=event_id,
                event_type=event_type,
                payload=payload,
            )
        except IntegrityError:
            return {
                "received": True,
                "duplicate": True,
                "event_id": event_id,
                "order_id": order_id,
            }

        next_payment_status = order.payment_status
        if event_type == "payment.succeeded":
            next_payment_status = PaymentStatus.PAID
            order.payment_status = PaymentStatus.PAID
            order.save(update_fields=["payment_status", "updated_at"])
            Payment.objects.create(
                order=order,
                event_id=event_id,
                amount=amount,
                status=PaymentStatus.PAID,
            )
        elif event_type == "payment.failed":
            if order.payment_status != PaymentStatus.PAID:
                next_payment_status = PaymentStatus.FAILED
                order.payment_status = PaymentStatus.FAILED
                order.save(update_fields=["payment_status", "updated_at"])
            Payment.objects.create(
                order=order,
                event_id=event_id,
                amount=amount,
                status=PaymentStatus.FAILED,
            )

        now_iso = timezone.now().isoformat()

        def _publish() -> None:
            publish_tracking_event(
                str(order.id),
                "status_update",
                {
                    "order_id": order_id,
                    "payment_status": next_payment_status,
                    "webhook_event_id": event_id,
                    "webhook_type": event_type,
                    "updated_at": now_iso,
                },
            )

        transaction.on_commit(_publish)

    return {
        "received": True,
        "duplicate": False,
        "event_id": event_id,
        "order_id": order_id,
        "payment_status": next_payment_status,
    }
