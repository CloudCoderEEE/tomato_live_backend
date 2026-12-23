from ninja import Schema


class OfferSummaryOut(Schema):
    offer_id: str
    order_id: str
    batched: bool = False
    distance_km: float | None = None
    expires_at: str


class RiderOffersOut(Schema):
    offers: list[OfferSummaryOut]
