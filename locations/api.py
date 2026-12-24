from django.http import HttpRequest
from ninja import Router

from accounts.models import RiderProfile
from core.auth import get_rider_id_from_claims, jwt_auth, require_roles
from core.exceptions import APIError, INVALID_ID_ERRORS
from core.schemas import errors
from locations.schemas import LocationOut, LocationUpdateIn
from locations.services import update_rider_location

router = Router(tags=["Locations"])


@router.post("/riders/{rider_id}/location", auth=jwt_auth, response={200: LocationOut, **errors(400, 401, 403, 404)})
def update_rider_location_view(
    request: HttpRequest,
    rider_id: str,
    payload: LocationUpdateIn,
):
    require_roles(request.auth, ("rider", "admin"))
    if request.auth.get("role") == "rider" and get_rider_id_from_claims(request.auth) != str(rider_id):
        raise APIError(403, "FORBIDDEN", "Riders may only update their own location")

    if request.auth.get("role") == "admin":
        # A rider's id comes from their signed token; an admin's is free text, so check it
        # before it reaches the geo index. Rider pings stay free of database queries.
        try:
            RiderProfile.objects.only("id").get(id=rider_id)
        except (RiderProfile.DoesNotExist, *INVALID_ID_ERRORS) as exc:
            raise APIError(404, "RIDER_NOT_FOUND", f"Rider {rider_id} not found") from exc

    return update_rider_location(rider_id, payload.lat, payload.lng)
