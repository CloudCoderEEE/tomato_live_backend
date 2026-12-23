from datetime import datetime, timedelta, timezone
from typing import Any

import jwt
from django.conf import settings
from django.http import HttpRequest
from ninja.security import HttpBearer

from core.exceptions import APIError


def create_jwt_token(
    user_id: str,
    role: str,
    email: str,
    actor_id: str | None = None,
    rider_id: str | None = None,
) -> str:
    now = datetime.now(timezone.utc)
    payload: dict[str, Any] = {
        "sub": str(user_id),
        "role": role,
        "email": email,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(hours=settings.JWT_EXPIRES_HOURS)).timestamp()),
    }
    if actor_id:
        payload["actor_id"] = str(actor_id)
    resolved_rider_id = rider_id or (actor_id if role == "rider" else None)
    if resolved_rider_id:
        payload["rider_id"] = str(resolved_rider_id)
    return jwt.encode(payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)


def get_rider_id_from_claims(claims: dict[str, Any]) -> str:
    """Resolve rider_id purely from signed JWT claims (supports legacy actor_id)."""
    return str(claims.get("rider_id") or claims.get("actor_id") or "")


def decode_jwt_token(token: str) -> dict[str, Any]:
    try:
        return jwt.decode(
            token,
            settings.JWT_SECRET,
            algorithms=[settings.JWT_ALGORITHM],
        )
    except jwt.ExpiredSignatureError as exc:
        raise APIError(401, "TOKEN_EXPIRED", "JWT token has expired") from exc
    except jwt.InvalidTokenError as exc:
        raise APIError(401, "UNAUTHORIZED", "Invalid JWT token") from exc


def extract_bearer_or_query_token(request: HttpRequest) -> str:
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
        if token:
            return token
    query_token = request.GET.get("token", "").strip()
    if query_token:
        return query_token
    raise APIError(
        401,
        "UNAUTHORIZED",
        "Authentication required via Authorization: Bearer <token> or ?token=<jwt>",
    )


class JWTBearerAuth(HttpBearer):
    """Stateless Django Ninja bearer auth returning signed JWT claims without DB queries."""

    def authenticate(self, request: HttpRequest, token: str) -> dict[str, Any]:
        return decode_jwt_token(token)


jwt_auth = JWTBearerAuth()


def require_roles(claims: dict[str, Any], allowed_roles: tuple[str, ...]) -> None:
    role = claims.get("role")
    if role not in allowed_roles:
        raise APIError(
            403,
            "FORBIDDEN",
            f"Access requires one of roles: {', '.join(allowed_roles)}",
            [{"required_roles": list(allowed_roles), "actual_role": role}],
        )
