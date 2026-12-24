from ninja import Schema
from pydantic import Field

from core.geo import MAX_LAT


class LocationUpdateIn(Schema):
    lat: float = Field(..., ge=-MAX_LAT, le=MAX_LAT)
    lng: float = Field(..., ge=-180, le=180)


class LocationOut(Schema):
    rider_id: str
    lat: float
    lng: float
    online_ttl_seconds: int
    updated_at: str
    active_orders_notified: int
