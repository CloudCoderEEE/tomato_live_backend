from typing import Literal

from ninja import Schema
from pydantic import Field


class OrderItemIn(Schema):
    name: str = Field(..., min_length=1, max_length=200)
    quantity: int = Field(..., ge=1, le=100)
    unit_price: float = Field(..., ge=0)


class LocationCoord(Schema):
    lat: float = Field(..., ge=-90, le=90)
    lng: float = Field(..., ge=-180, le=180)


class OrderCreateIn(Schema):
    restaurant_id: str = Field(..., min_length=1)
    items: list[OrderItemIn] = Field(default_factory=list)
    total: float | None = Field(default=None, gt=0)
    delivery_location: LocationCoord | None = None
    dropoff_lat: float | None = Field(default=None, ge=-90, le=90)
    dropoff_lng: float | None = Field(default=None, ge=-180, le=180)
    delivery_address: str = Field(default="", max_length=400)


class OrderStatusIn(Schema):
    status: Literal["ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]
    reason: str | None = Field(default=None, max_length=300)
