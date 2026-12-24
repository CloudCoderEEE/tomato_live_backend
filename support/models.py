import uuid

from django.db import models


class DelayReasonCode(models.TextChoices):
    PAYMENT_PENDING = "PAYMENT_PENDING", "Payment Pending"
    RESTAURANT_ACCEPT_DELAY = "RESTAURANT_ACCEPT_DELAY", "Restaurant Accept Delay"
    RESTAURANT_PREP_DELAY = "RESTAURANT_PREP_DELAY", "Restaurant Prep Delay"
    NO_RIDERS_AVAILABLE = "NO_RIDERS_AVAILABLE", "No Riders Available"
    OFFER_TIMEOUTS = "OFFER_TIMEOUTS", "Offer Timeouts"
    RIDER_EN_ROUTE_DELAY = "RIDER_EN_ROUTE_DELAY", "Rider En Route Delay"
    ORDER_CANCELLED = "ORDER_CANCELLED", "Order Cancelled"
    ON_TIME = "ON_TIME", "On Time"


class DelayClassification(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    order = models.ForeignKey(
        "orders.Order",
        on_delete=models.CASCADE,
        related_name="delay_classifications",
    )
    classification = models.CharField(max_length=40, choices=DelayReasonCode.choices)
    reason = models.TextField()
    metrics = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "delay_classifications"
        indexes = [
            models.Index(fields=["order", "created_at"]),
            models.Index(fields=["classification"]),
        ]
