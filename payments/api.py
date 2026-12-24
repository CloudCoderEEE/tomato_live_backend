import json
import math

from django.http import HttpRequest
from ninja import Router

from core.exceptions import APIError
from core.schemas import errors
from payments.schemas import WebhookOut
from payments.services import process_payment_webhook, verify_webhook_signature

router = Router(tags=["Payments"])


WEBHOOK_DOCS = {
    "parameters": [
        {
            "in": "header",
            "name": "X-Signature",
            "required": True,
            "schema": {"type": "string"},
            "description": "t=<unix seconds>,v1=<hex HMAC-SHA256(secret, '<t>.<raw body>')>",
        }
    ],
    "requestBody": {
        "required": True,
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "required": ["id", "type", "data"],
                    "properties": {
                        "id": {"type": "string"},
                        "type": {"type": "string", "example": "payment.succeeded"},
                        "data": {
                            "type": "object",
                            "required": ["order_id", "amount"],
                            "properties": {
                                "order_id": {"type": "string"},
                                "amount": {"type": "number"},
                            },
                        },
                    },
                }
            }
        },
    },
}


@router.post(
    "/webhook", response={200: WebhookOut, **errors(400, 401, 404)}, openapi_extra=WEBHOOK_DOCS
)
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
        or not math.isfinite(payload["data"]["amount"])
        or not 0 <= payload["data"]["amount"] < 10**8
        or len(payload["id"]) > 255
        or len(payload["type"]) > 100
    ):
        raise APIError(
            400,
            "VALIDATION_ERROR",
            "Expected webhook body: { id, type, data: { order_id, amount } }",
        )

    return process_payment_webhook(payload)
