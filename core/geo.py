import math

from django.conf import settings

EARTH_RADIUS_KM = 6371.0
MAX_LAT = 85.05  # Redis GEO rejects latitudes beyond +/-85.05112878


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle Haversine distance in kilometers."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lam = math.radians(lng2 - lng1)

    sin_dphi = math.sin(d_phi / 2.0)
    sin_dlam = math.sin(d_lam / 2.0)
    h = sin_dphi * sin_dphi + math.cos(phi1) * math.cos(phi2) * sin_dlam * sin_dlam
    return 2.0 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(h)))


def estimate_travel_seconds(
    lat1: float,
    lng1: float,
    lat2: float,
    lng2: float,
    road_factor: float | None = None,
    speed_kmh: float | None = None,
) -> int:
    """Estimate road travel time in seconds using Haversine * road factor / avg speed."""
    rf = settings.ROAD_FACTOR if road_factor is None else road_factor
    speed = max(1.0, settings.AVG_CITY_SPEED_KMH if speed_kmh is None else speed_kmh)
    road_km = haversine_km(lat1, lng1, lat2, lng2) * rf
    return max(30, round((road_km / speed) * 3600.0))


def calculate_eta_seconds(
    status: str,
    restaurant_lat: float,
    restaurant_lng: float,
    dropoff_lat: float,
    dropoff_lng: float,
    rider_lat: float | None = None,
    rider_lng: float | None = None,
    prep_elapsed_seconds: float = 0.0,
) -> int:
    """State-aware dynamic ETA in seconds. Kitchen time already spent is subtracted."""
    if status in ("DELIVERED", "CANCELLED"):
        return 0
    rest_to_drop = estimate_travel_seconds(
        restaurant_lat, restaurant_lng, dropoff_lat, dropoff_lng
    )
    if status == "PLACED":
        return 12 * 60 + rest_to_drop
    if status == "ACCEPTED":
        return max(2 * 60, 8 * 60 - int(prep_elapsed_seconds)) + rest_to_drop
    if status == "READY":
        if rider_lat is not None and rider_lng is not None:
            rider_to_rest = estimate_travel_seconds(
                rider_lat, rider_lng, restaurant_lat, restaurant_lng
            )
            return rider_to_rest + 2 * 60 + rest_to_drop
        return 4 * 60 + rest_to_drop
    if status == "PICKED_UP":
        origin_lat = rider_lat if rider_lat is not None else restaurant_lat
        origin_lng = rider_lng if rider_lng is not None else restaurant_lng
        return estimate_travel_seconds(origin_lat, origin_lng, dropoff_lat, dropoff_lng)
    return rest_to_drop


def calculate_batch_detour_km(
    existing_rest_lat: float,
    existing_rest_lng: float,
    existing_drop_lat: float,
    existing_drop_lng: float,
    new_rest_lat: float,
    new_rest_lng: float,
    new_drop_lat: float,
    new_drop_lng: float,
    max_detour_km: float | None = None,
) -> dict[str, float | bool]:
    """
    Direction-aware route-compatible batching check.
    Returns compatible=True when pickup distance <= BATCH_MAX_RESTAURANT_DISTANCE_KM (1km)
    and the maximum added customer detour <= BATCH_MAX_DETOUR_KM (2km).
    """
    rest_dist = haversine_km(existing_rest_lat, existing_rest_lng, new_rest_lat, new_rest_lng)
    base_existing = haversine_km(
        existing_rest_lat, existing_rest_lng, existing_drop_lat, existing_drop_lng
    )
    base_new = haversine_km(new_rest_lat, new_rest_lng, new_drop_lat, new_drop_lng)
    drop_to_drop = haversine_km(existing_drop_lat, existing_drop_lng, new_drop_lat, new_drop_lng)

    # Sequence A: existingRest -> newRest -> existingDrop -> newDrop
    seq_a_existing = rest_dist + haversine_km(
        new_rest_lat, new_rest_lng, existing_drop_lat, existing_drop_lng
    )
    seq_a_new = seq_a_existing + drop_to_drop
    detour_a = max(seq_a_existing - base_existing, seq_a_new - base_new)

    # Sequence B: existingRest -> newRest -> newDrop -> existingDrop
    seq_b_new = rest_dist + base_new
    seq_b_existing = seq_b_new + drop_to_drop
    detour_b = max(seq_b_new - base_new, seq_b_existing - base_existing)

    detour_km = max(0.0, min(detour_a, detour_b))
    limit_km = settings.BATCH_MAX_DETOUR_KM if max_detour_km is None else max_detour_km
    compatible = (
        rest_dist <= settings.BATCH_MAX_RESTAURANT_DISTANCE_KM
        and detour_km <= limit_km
    )
    return {
        "restaurant_distance_km": round(rest_dist, 3),
        "detour_km": round(detour_km, 3),
        "compatible": compatible,
    }


def compute_surge_multiplier(pending_ready_orders: int, free_online_riders: int) -> float:
    """Zone demand/supply surge multiplier."""
    ratio = pending_ready_orders / max(1, free_online_riders)
    if ratio <= 0.75:
        return 1.0
    if ratio <= 1.25:
        return 1.15
    if ratio <= 2.0:
        return 1.35
    if ratio <= 3.0:
        return 1.6
    return 2.0
