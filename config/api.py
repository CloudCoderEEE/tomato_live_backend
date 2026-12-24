import logging
from typing import Any

from django.core.exceptions import ObjectDoesNotExist
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import DataError
from django.http import Http404, HttpRequest, JsonResponse
from ninja import NinjaAPI
from ninja.errors import AuthenticationError, HttpError, ValidationError

from accounts.api import router as accounts_router
from core.exceptions import APIError, error_payload
from dispatch.api import router as dispatch_router
from eval_hooks.api import router as eval_router
from locations.api import router as locations_router
from orders.api import router as orders_router
from payments.api import router as payments_router
from support.api import router as support_router

logger = logging.getLogger(__name__)

api = NinjaAPI(
    title="Tomato Live API",
    version="1.0.0",
    description=(
        "Production-grade order dispatch and live tracking backend built with "
        "Django 5.2 LTS, Django Ninja, Uvicorn ASGI, PostgreSQL, Redis, and Celery."
    ),
    docs_url="/docs",
    openapi_url="/openapi.json",
    urls_namespace="api",
)


@api.exception_handler(APIError)
def handle_api_error(request: HttpRequest, exc: APIError) -> JsonResponse:
    return JsonResponse(
        error_payload(exc.code, exc.message, exc.details),
        status=exc.status_code,
    )


@api.exception_handler(ValidationError)
def handle_validation_error(request: HttpRequest, exc: ValidationError) -> JsonResponse:
    details: list[dict[str, Any]] = []
    for err in exc.errors:
        loc = ".".join(str(x) for x in err.get("loc", []))
        details.append(
            {
                "field": loc,
                "message": err.get("msg", "Invalid value"),
                "type": err.get("type", "validation_error"),
            }
        )
    return JsonResponse(
        error_payload("VALIDATION_ERROR", "Request validation failed", details),
        status=400,
    )


@api.exception_handler(AuthenticationError)
def handle_auth_error(request: HttpRequest, exc: AuthenticationError) -> JsonResponse:
    return JsonResponse(
        error_payload("UNAUTHORIZED", "Valid JWT bearer token is required"),
        status=401,
    )


@api.exception_handler(Http404)
def handle_http_404(request: HttpRequest, exc: Http404) -> JsonResponse:
    return JsonResponse(
        error_payload("NOT_FOUND", str(exc) or "Resource not found"),
        status=404,
    )


@api.exception_handler(ObjectDoesNotExist)
def handle_does_not_exist(request: HttpRequest, exc: ObjectDoesNotExist) -> JsonResponse:
    return JsonResponse(
        error_payload("NOT_FOUND", str(exc) or "Requested record not found"),
        status=404,
    )


@api.exception_handler(DjangoValidationError)
@api.exception_handler(DataError)
def handle_unstorable_value(request: HttpRequest, exc: Exception) -> JsonResponse:
    """A value passed schema validation but the database cannot hold it (bad UUID, NUL byte)."""
    logger.info("Unstorable value on %s %s: %s", request.method, request.path, exc)
    return JsonResponse(
        error_payload("VALIDATION_ERROR", "A supplied value has an invalid format"), status=400
    )


@api.exception_handler(HttpError)
def handle_http_error(request: HttpRequest, exc: HttpError) -> JsonResponse:
    status_code_map = {
        400: "BAD_REQUEST",
        401: "UNAUTHORIZED",
        403: "FORBIDDEN",
        404: "NOT_FOUND",
        405: "METHOD_NOT_ALLOWED",
        409: "CONFLICT",
        429: "RATE_LIMITED",
    }
    code = status_code_map.get(exc.status_code, "HTTP_ERROR")
    return JsonResponse(
        error_payload(code, exc.message or "HTTP error occurred"),
        status=exc.status_code,
    )


@api.exception_handler(Exception)
def handle_unexpected_error(request: HttpRequest, exc: Exception) -> JsonResponse:
    logger.exception("Unhandled exception on %s %s", request.method, request.path)
    return JsonResponse(
        error_payload("INTERNAL_SERVER_ERROR", "An unexpected internal error occurred"),
        status=500,
    )


# Register modular routers (no trailing slashes on any route)
api.add_router("/api/auth", accounts_router)
api.add_router("/api/eval", eval_router)
api.add_router("/api", orders_router)
api.add_router("/api/payments", payments_router)
api.add_router("/api", locations_router)
api.add_router("/api", dispatch_router)
api.add_router("/api/support", support_router)
