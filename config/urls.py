import os
from datetime import datetime, timezone

from django.db import connection
from django.http import HttpRequest, JsonResponse
from django.urls import path
from django.views.generic import RedirectView

from config.api import api
from core.exceptions import error_payload
from core.redis_client import RedisKeys, get_redis
from tracking.views import track_order_sse


def health_check(request: HttpRequest) -> JsonResponse:
    postgres_ok = False
    redis_ok = False
    worker_ok = False
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
        postgres_ok = True
    except Exception:
        postgres_ok = False

    try:
        redis_ok = bool(get_redis().ping())
        worker_ok = bool(get_redis().exists(RedisKeys.WORKER_HEARTBEAT))
    except Exception:
        redis_ok = False

    healthy = postgres_ok and redis_ok
    return JsonResponse(
        {
            "status": "ok" if healthy and worker_ok else "degraded",
            "service": "tomato-live",
            "version": os.environ.get("RAILWAY_GIT_COMMIT_SHA", "")[:7] or "local",
            "postgres": "ok" if postgres_ok else "error",
            "redis": "ok" if redis_ok else "error",
            # Reported but not a 503: the web tier still serves while the worker restarts
            "dispatch_worker": "ok" if worker_ok else "no recent heartbeat",
            "eval_hooks_enabled": os.environ.get("ENABLE_EVAL_HOOKS") == "true",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        },
        status=200 if healthy else 503,
    )


def custom_404(request: HttpRequest, exception=None) -> JsonResponse:
    return JsonResponse(
        error_payload("NOT_FOUND", f"Route {request.method} {request.path} not found"),
        status=404,
    )


def custom_500(request: HttpRequest) -> JsonResponse:
    return JsonResponse(
        error_payload("INTERNAL_SERVER_ERROR", "An unexpected internal error occurred"),
        status=500,
    )


handler404 = "config.urls.custom_404"
handler500 = "config.urls.custom_500"

urlpatterns = [
    path("", RedirectView.as_view(url="/docs"), name="home"),
    path("health", health_check, name="health"),
    # Register async SSE view directly BEFORE Ninja API so StreamingHttpResponse streams natively
    path("api/orders/<str:order_id>/track", track_order_sse, name="order-track-sse"),
    path("", api.urls),
]
