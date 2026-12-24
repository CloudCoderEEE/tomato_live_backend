import logging
import re
import secrets
import time
from typing import Callable

from django.conf import settings
from django.http import HttpRequest, HttpResponse, JsonResponse

from core.auth import decode_jwt_token
from core.exceptions import error_payload
from core.redis_client import RedisKeys, get_redis

logger = logging.getLogger(__name__)

WINDOW_MS = 60_000
RIDER_LOCATION_RE = re.compile(r"^/api/riders/[^/]+/location$")


def _get_client_ip(request: HttpRequest) -> str:
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "unknown")


def _peek_actor(request: HttpRequest) -> tuple[str | None, str | None]:
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        try:
            claims = decode_jwt_token(auth_header[7:].strip())
            return claims.get("sub"), claims.get("role")
        except Exception:
            return None, None
    return None, None


def _resolve_policy(request: HttpRequest) -> tuple[str, int] | None:
    path = request.path
    if path in ("/health", "/docs", "/openapi.json") or path.startswith("/docs"):
        return None

    sub, role = _peek_actor(request)
    actor_key = sub or _get_client_ip(request)

    if RIDER_LOCATION_RE.match(path):
        return f"loc:{actor_key}", settings.RATE_LIMIT_RIDER_LOCATION_PER_MIN
    if path == "/api/eval/actors":
        return f"eval:{actor_key}", settings.RATE_LIMIT_EVAL_PER_MIN
    if path in ("/api/auth/login", "/api/auth/register"):  # password guessing
        return f"auth:{_get_client_ip(request)}", settings.RATE_LIMIT_AUTH_PER_MIN
    if path == "/api/payments/webhook":
        return f"webhook:{_get_client_ip(request)}", max(settings.RATE_LIMIT_EVAL_PER_MIN, 2000)

    multiplier = 5 if role == "admin" else 3 if role == "rider" else 2 if role == "restaurant" else 1
    return f"std:{role or 'anon'}:{actor_key}", settings.RATE_LIMIT_DEFAULT_PER_MIN * multiplier


class RedisRateLimitMiddleware:
    """
    Role-aware Redis sorted-set sliding-window rate limiter.
    Fails open on transient Redis errors to protect API availability.
    Preserves high ceilings on /api/riders/:id/location and /api/eval/actors.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if not settings.RATE_LIMIT_ENABLED:
            return self.get_response(request)

        policy = _resolve_policy(request)
        if policy is None:
            return self.get_response(request)

        bucket, limit = policy
        remaining = limit
        try:
            r = get_redis()
            now_ms = int(time.time() * 1000)
            window_start = now_ms - WINDOW_MS
            key = RedisKeys.rate_limit(bucket)
            member = f"{now_ms}-{secrets.token_hex(4)}"

            pipe = r.pipeline()
            pipe.zremrangebyscore(key, 0, window_start)
            pipe.zadd(key, {member: now_ms})
            pipe.zcard(key)
            pipe.pexpire(key, WINDOW_MS + 1000)
            results = pipe.execute()

            count = int(results[2] or 1)
            remaining = max(0, limit - count)
            if count > limit:
                resp = JsonResponse(
                    error_payload(
                        "RATE_LIMITED",
                        f"Rate limit exceeded ({limit} requests per minute).",
                        [{"limit": limit, "window_seconds": 60}],
                    ),
                    status=429,
                )
                resp["Retry-After"] = "60"
                resp["X-RateLimit-Limit"] = str(limit)
                resp["X-RateLimit-Remaining"] = "0"
                return resp
        except Exception as exc:
            logger.warning("Rate limiter skipped due to Redis error: %s", exc)

        response = self.get_response(request)
        response["X-RateLimit-Limit"] = str(limit)
        response["X-RateLimit-Remaining"] = str(remaining)
        return response
