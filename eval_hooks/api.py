import os
import random
import secrets
from datetime import datetime, timezone

from django.conf import settings
from django.db import transaction
from django.http import HttpRequest
from ninja import Router, Status

from accounts.models import RestaurantProfile, RiderProfile, User, UserRole
from core.auth import create_jwt_token
from core.exceptions import APIError
from core.redis_client import RedisKeys, get_redis
from eval_hooks.schemas import EvalActorsIn, EvalActorsOut

router = Router(tags=["Eval"])


def _jitter(base: float, max_offset: float = 0.003) -> float:
    return round(base + random.uniform(-max_offset, max_offset), 6)


@router.post("/actors", response={201: EvalActorsOut})
def create_eval_actors(request: HttpRequest, payload: EvalActorsIn):
    # Strictly gated by environment variable ENABLE_EVAL_HOOKS == "true"
    if os.environ.get("ENABLE_EVAL_HOOKS") != "true":
        raise APIError(404, "NOT_FOUND", "Evaluation hooks are disabled")

    batch_tag = secrets.token_hex(4)
    capacity = payload.rider_capacity or 2
    now_iso = datetime.now(timezone.utc).isoformat()
    # Pre-compute single unusable password marker (instant bulk insert, zero bcrypt bottleneck)
    unusable_pw = "!" + secrets.token_hex(16)

    rider_users: list[User] = []
    rest_users: list[User] = []
    cust_users: list[User] = []
    rider_coords: list[tuple[float, float]] = []
    rest_coords: list[tuple[float, float]] = []

    for i in range(payload.riders):
        rider_users.append(
            User(
                email=f"eval-rider-{batch_tag}-{i}@tomato.local",
                name=f"Eval Rider {batch_tag}-{i}",
                role=UserRole.RIDER,
                password=unusable_pw,
            )
        )
        rider_coords.append((_jitter(payload.near.lat), _jitter(payload.near.lng)))

    for i in range(payload.restaurants):
        rest_users.append(
            User(
                email=f"eval-rest-{batch_tag}-{i}@tomato.local",
                name=f"Eval Restaurant {batch_tag}-{i}",
                role=UserRole.RESTAURANT,
                password=unusable_pw,
            )
        )
        rest_coords.append((_jitter(payload.near.lat), _jitter(payload.near.lng)))

    for i in range(payload.customers):
        cust_users.append(
            User(
                email=f"eval-cust-{batch_tag}-{i}@tomato.local",
                name=f"Eval Customer {batch_tag}-{i}",
                role=UserRole.CUSTOMER,
                password=unusable_pw,
            )
        )

    with transaction.atomic():
        if rider_users:
            User.objects.bulk_create(rider_users)
        if rest_users:
            User.objects.bulk_create(rest_users)
        if cust_users:
            User.objects.bulk_create(cust_users)

        rider_profiles = [
            RiderProfile(
                user=u,
                name=u.name,
                capacity=capacity,
                active_order_count=0,
                last_lat=coords[0],
                last_lng=coords[1],
            )
            for u, coords in zip(rider_users, rider_coords)
        ]
        rest_profiles = [
            RestaurantProfile(
                user=u,
                name=u.name,
                lat=coords[0],
                lng=coords[1],
                address=f"Eval Street {i}, {coords[0]:.4f}, {coords[1]:.4f}",
            )
            for i, (u, coords) in enumerate(zip(rest_users, rest_coords))
        ]

        if rider_profiles:
            RiderProfile.objects.bulk_create(rider_profiles)
        if rest_profiles:
            RestaurantProfile.objects.bulk_create(rest_profiles)

    # Seed every rider's coordinates into Redis GEO and set 60s online TTL immediately
    if rider_profiles:
        r = get_redis()
        pipe = r.pipeline()
        ttl = settings.RIDER_ONLINE_TTL_SECONDS
        meta_ttl = max(ttl * 5, 300)
        for rp, (lat, lng) in zip(rider_profiles, rider_coords):
            rid = str(rp.id)
            pipe.geoadd(RedisKeys.RIDERS_GEO, (lng, lat, rid))
            pipe.set(RedisKeys.rider_online(rid), "1", ex=ttl)
            pipe.hset(
                RedisKeys.rider_meta(rid),
                mapping={"lat": str(lat), "lng": str(lng), "updated_at": now_iso},
            )
            pipe.expire(RedisKeys.rider_meta(rid), meta_ttl)
        pipe.execute()

    riders_out = [
        {
            "id": str(rp.id),
            "token": create_jwt_token(str(rp.user_id), UserRole.RIDER, rp.user.email, actor_id=str(rp.id)),
            "capacity": rp.capacity,
        }
        for rp in rider_profiles
    ]
    restaurants_out = [
        {
            "id": str(rp.id),
            "token": create_jwt_token(str(rp.user_id), UserRole.RESTAURANT, rp.user.email, actor_id=str(rp.id)),
        }
        for rp in rest_profiles
    ]
    customers_out = [
        {
            "id": str(u.id),
            "token": create_jwt_token(str(u.id), UserRole.CUSTOMER, u.email),
        }
        for u in cust_users
    ]

    return Status(201, {
        "riders": riders_out,
        "restaurants": restaurants_out,
        "customers": customers_out,
    })
