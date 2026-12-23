import uuid

from django.conf import settings
from django.db import models


class OrderStatus(models.TextChoices):
    PLACED = "PLACED", "Placed"
    ACCEPTED = "ACCEPTED", "Accepted"
    READY = "READY", "Ready"
    PICKED_UP = "PICKED_UP", "Picked Up"
    DELIVERED = "DELIVERED", "Delivered"
    CANCELLED = "CANCELLED", "Cancelled"


class PaymentStatus(models.TextChoices):
    PENDING = "PENDING", "Pending"
    PAID = "PAID", "Paid"
    FAILED = "FAILED", "Failed"
    REFUNDED = "REFUNDED", "Refunded"


class Order(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    customer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="customer_orders",
    )
    restaurant = models.ForeignKey(
        "accounts.RestaurantProfile",
        on_delete=models.CASCADE,
        related_name="orders",
    )
    rider = models.ForeignKey(
        "accounts.RiderProfile",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="orders",
    )
    idempotency_key = models.CharField(max_length=200)
    status = models.CharField(
        max_length=20,
        choices=OrderStatus.choices,
        default=OrderStatus.PLACED,
    )
    payment_status = models.CharField(
        max_length=20,
        choices=PaymentStatus.choices,
        default=PaymentStatus.PENDING,
    )
    total = models.DecimalField(max_digits=10, decimal_places=2)
    items = models.JSONField(default=list)
    dropoff_lat = models.FloatField()
    dropoff_lng = models.FloatField()
    delivery_address = models.CharField(max_length=400, blank=True, default="")
    eta_seconds = models.IntegerField(null=True, blank=True)
    surge_multiplier = models.FloatField(default=1.0)
    batched = models.BooleanField(default=False)
    cancel_reason = models.CharField(max_length=300, null=True, blank=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    ready_at = models.DateTimeField(null=True, blank=True)
    picked_up_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "orders"
        constraints = [
            models.UniqueConstraint(
                fields=["idempotency_key", "customer"],
                name="unique_order_idempotency_per_customer",
            )
        ]
        indexes = [
            models.Index(fields=["status", "ready_at"]),
            models.Index(fields=["rider", "status"]),
            models.Index(fields=["restaurant", "status"]),
            models.Index(fields=["customer", "created_at"]),
        ]

    def __str__(self) -> str:
        return f"Order {self.id} ({self.status})"


class OrderEvent(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="events")
    from_status = models.CharField(max_length=20, null=True, blank=True)
    to_status = models.CharField(max_length=20)
    actor_id = models.CharField(max_length=100, null=True, blank=True)
    actor_role = models.CharField(max_length=20, null=True, blank=True)
    metadata = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "order_events"
        indexes = [models.Index(fields=["order", "created_at"])]
        ordering = ["created_at"]
