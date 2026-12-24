from ninja import Schema
from pydantic import Field


class NearCoord(Schema):
    lat: float = Field(..., ge=-90, le=90)
    lng: float = Field(..., ge=-180, le=180)


class EvalActorsIn(Schema):
    riders: int = Field(..., ge=0, le=500)
    restaurants: int = Field(..., ge=0, le=200)
    customers: int = Field(..., ge=0, le=500)
    near: NearCoord
    rider_capacity: int | None = Field(default=2, ge=1, le=20)


class EvalRiderOut(Schema):
    id: str
    token: str
    capacity: int


class EvalSimpleActorOut(Schema):
    id: str
    token: str


class EvalActorsOut(Schema):
    riders: list[EvalRiderOut]
    restaurants: list[EvalSimpleActorOut]
    customers: list[EvalSimpleActorOut]
