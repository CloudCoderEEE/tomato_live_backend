from ninja import Schema


class WebhookOut(Schema):
    received: bool
    duplicate: bool
    event_id: str
    order_id: str
    payment_status: str | None = None
