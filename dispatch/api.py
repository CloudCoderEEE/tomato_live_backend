from django.http import HttpRequest
from ninja import Router

from core.auth import jwt_auth, require_roles
from core.exceptions import APIError
from dispatch.schemas import RiderOffersOut
from dispatch.services import accept_offer, get_active_offers_for_rider, reject_offer

router = Router(tags=["Dispatch"])


@router.get("/riders/{rider_id}/offers", auth=jwt_auth, response={200: RiderOffersOut})
def list_rider_offers_view(request: HttpRequest, rider_id: str):
    require_roles(request.auth, ("rider", "admin"))
    if request.auth.get("role") == "rider" and str(request.auth.get("actor_id", "")) != str(rider_id):
        raise APIError(403, "FORBIDDEN", "Riders may only view their own offers")
    return get_active_offers_for_rider(rider_id)


@router.post("/riders/{rider_id}/offers/{offer_id}/accept", auth=jwt_auth)
def accept_offer_view(request: HttpRequest, rider_id: str, offer_id: str):
    require_roles(request.auth, ("rider", "admin"))
    if request.auth.get("role") == "rider" and str(request.auth.get("actor_id", "")) != str(rider_id):
        raise APIError(403, "FORBIDDEN", "Riders may only accept their own offers")
    return accept_offer(rider_id, offer_id)


@router.post("/riders/{rider_id}/offers/{offer_id}/reject", auth=jwt_auth)
def reject_offer_view(request: HttpRequest, rider_id: str, offer_id: str):
    require_roles(request.auth, ("rider", "admin"))
    if request.auth.get("role") == "rider" and str(request.auth.get("actor_id", "")) != str(rider_id):
        raise APIError(403, "FORBIDDEN", "Riders may only reject their own offers")
    return reject_offer(rider_id, offer_id)
