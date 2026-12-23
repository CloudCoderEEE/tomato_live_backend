from django.http import HttpRequest
from ninja import Router

from core.auth import get_rider_id_from_claims, jwt_auth, require_roles
from core.exceptions import APIError
from locations.schemas import LocationUpdateIn
from locations.services import update_rider_location

router = Router(tags=["Locations"])


@router.post("/riders/{rider_id}/location", auth=jwt_auth)
def update_rider_location_view(
    request: HttpRequest,
    rider_id: str,
    payload: LocationUpdateIn,
):
    require_roles(request.auth, ("rider", "admin"))
    if request.auth.get("role") == "rider" and get_rider_id_from_claims(request.auth) != str(rider_id):
        raise APIError(403, "FORBIDDEN", "Riders may only update their own location")

    return update_rider_location(rider_id, payload.lat, payload.lng)
