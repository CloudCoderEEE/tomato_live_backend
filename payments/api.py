import json

from django.http import HttpRequest
from ninja import Router

from core.exceptions import APIError
from payments.services import process_payment_webhook, verify_webhook_signature

router = Router(tags=["Payments"])


@router.post("/webhook")
def payment_webhook(request: HttpRequest):
    # Read EXACT raw bytes BEFORE JSON parsing for HMAC-SHA256 verification
    raw_body = request.body
    if not raw_body:
        raise APIError(400, "EMPTY_BODY", "Webhook body cannot be empty")

    sig_header = request.headers.get("X-Signature")
    verify_webhook_signature(raw_body, sig_header)

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise APIError(400, "INVALID_JSON", "Webhook body is not valid JSON") from exc

    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("id"), str)
        or not payload["id"].strip()
        or not isinstance(payload.get("type"), str)
        or not isinstance(payload.get("data"), dict)
        or not isinstance(payload["data"].get("order_id"), str)
        or not payload["data"]["order_id"].strip()
        or not isinstance(payload["data"].get("amount"), (int, float))
        or isinstance(payload["data"].get("amount"), bool)
        or payload["data"]["amount"] < 0
    ):
        raise APIError(
            400,
            "VALIDATION_ERROR",
            "Expected webhook body: { id, type, data: { order_id, amount } }",
        )

    return process_payment_webhook(payload)
