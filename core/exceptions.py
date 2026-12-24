from typing import Any

from django.core.exceptions import ValidationError as DjangoValidationError

# What the ORM raises when a path/body id is not a UUID. Treat it like "not found".
INVALID_ID_ERRORS = (ValueError, DjangoValidationError)


def error_payload(
    code: str,
    message: str,
    details: list[Any] | None = None,
) -> dict[str, Any]:
    return {
        "error": {
            "code": code,
            "message": message,
            "details": details if details is not None else [],
        }
    }


class APIError(Exception):
    """Domain exception converted to the uniform JSON error envelope."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: list[Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details if details is not None else []
