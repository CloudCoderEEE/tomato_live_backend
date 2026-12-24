from django.db import IntegrityError, transaction
from django.http import HttpRequest
from ninja import Router, Status

from accounts.models import RestaurantProfile, RiderProfile, User, UserRole
from accounts.schemas import AuthOut, LoginIn, MeOut, RegisterIn
from core.auth import create_jwt_token, jwt_auth
from core.exceptions import APIError
from core.schemas import errors

router = Router(tags=["Auth"])


@router.post("/register", response={201: AuthOut, **errors(400, 409)})
def register(request: HttpRequest, payload: RegisterIn):
    email = payload.email.lower()
    if User.objects.filter(email=email).exists():
        raise APIError(409, "EMAIL_EXISTS", "An account with this email already exists")

    try:
        with transaction.atomic():
            user = User.objects.create_user(
                email=email,
                password=payload.password,
                name=payload.name,
                role=payload.role,
            )
            actor_id: str | None = None
            if payload.role == UserRole.RESTAURANT:
                rest = RestaurantProfile.objects.create(
                    user=user,
                    name=payload.name,
                    lat=payload.lat if payload.lat is not None else 12.9716,
                    lng=payload.lng if payload.lng is not None else 77.5946,
                    address=payload.address,
                )
                actor_id = str(rest.id)
            elif payload.role == UserRole.RIDER:
                rider = RiderProfile.objects.create(
                    user=user,
                    name=payload.name,
                    capacity=payload.capacity,
                    last_lat=payload.lat,
                    last_lng=payload.lng,
                )
                actor_id = str(rider.id)
    except IntegrityError as exc:  # two sign-ups raced past the check above
        raise APIError(409, "EMAIL_EXISTS", "An account with this email already exists") from exc

    token = create_jwt_token(str(user.id), user.role, user.email, actor_id=actor_id)
    return Status(201, {
        "token": token,
        "user": {
            "id": str(user.id),
            "email": user.email,
            "name": user.name,
            "role": user.role,
            "actor_id": actor_id,
        },
    })


@router.post("/login", response={200: AuthOut, **errors(400, 401)})
def login(request: HttpRequest, payload: LoginIn):
    email = payload.email.lower()
    try:
        user = User.objects.select_related("restaurant_profile", "rider_profile").get(email=email)
    except User.DoesNotExist as exc:
        raise APIError(401, "INVALID_CREDENTIALS", "Invalid email or password") from exc

    if not user.check_password(payload.password) or not user.is_active:
        raise APIError(401, "INVALID_CREDENTIALS", "Invalid email or password")

    actor_id: str | None = None
    if hasattr(user, "restaurant_profile"):
        actor_id = str(user.restaurant_profile.id)
    elif hasattr(user, "rider_profile"):
        actor_id = str(user.rider_profile.id)

    token = create_jwt_token(str(user.id), user.role, user.email, actor_id=actor_id)
    return {
        "token": token,
        "user": {
            "id": str(user.id),
            "email": user.email,
            "name": user.name,
            "role": user.role,
            "actor_id": actor_id,
        },
    }


@router.get("/me", auth=jwt_auth, response={200: MeOut, **errors(401, 404)})
def me(request: HttpRequest):
    user_id = request.auth.get("sub")
    try:
        user = User.objects.select_related("restaurant_profile", "rider_profile").get(id=user_id)
    except User.DoesNotExist as exc:
        raise APIError(404, "USER_NOT_FOUND", "Authenticated user no longer exists") from exc

    data = {
        "id": str(user.id),
        "email": user.email,
        "name": user.name,
        "role": user.role,
        "restaurant": None,
        "rider": None,
    }
    if hasattr(user, "restaurant_profile"):
        r = user.restaurant_profile
        data["restaurant"] = {"id": str(r.id), "name": r.name, "lat": r.lat, "lng": r.lng}
    if hasattr(user, "rider_profile"):
        rd = user.rider_profile
        data["rider"] = {
            "id": str(rd.id),
            "name": rd.name,
            "capacity": rd.capacity,
            "active_order_count": rd.active_order_count,
        }
    return {"user": data}
