from ninja import Schema
from pydantic import Field


class LocationUpdateIn(Schema):
    lat: float = Field(..., ge=-90, le=90)
    lng: float = Field(..., ge=-180, le=180)
