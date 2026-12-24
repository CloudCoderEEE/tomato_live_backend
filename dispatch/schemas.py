from ninja import Schema


class OfferSummaryOut(Schema):
    offer_id: str
    order_id: str
    batched: bool = False
    distance_km: float | None = None
    expires_at: str


class RiderOffersOut(Schema):
    offers: list[OfferSummaryOut]


class AcceptOut(Schema):
    offer_id: str
    order_id: str
    rider_id: str
    status: str
    batched: bool
    eta_seconds: int
    active_order_count: int


class RejectOut(Schema):
    offer_id: str
    order_id: str
    status: str
