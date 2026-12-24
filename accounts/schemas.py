from typing import Literal

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import validate_email
from ninja import Schema
from pydantic import Field, field_validator

from core.geo import MAX_LAT


def _check_email(value: str) -> str:
    cleaned = value.strip().lower()
    try:
        validate_email(cleaned)
    except DjangoValidationError as exc:
        raise ValueError("Enter a valid email address") from exc
    return cleaned


class RegisterIn(Schema):
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=6, max_length=128)
    name: str = Field(..., min_length=1, max_length=150)
    # Admins are created with `manage.py ensure_admin`, never by public sign-up
    role: Literal["customer", "restaurant", "rider"]
    lat: float | None = Field(default=None, ge=-MAX_LAT, le=MAX_LAT)
    lng: float | None = Field(default=None, ge=-180, le=180)
    capacity: int = Field(default=2, ge=1, le=20)
    address: str = Field(default="", max_length=300)

    _validate_email = field_validator("email")(_check_email)


class LoginIn(Schema):
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=1)

    _validate_email = field_validator("email")(_check_email)


class UserOut(Schema):
    id: str
    email: str
    name: str
    role: str
    actor_id: str | None = None


class MeUserOut(Schema):
    id: str
    email: str
    name: str
    role: str
    restaurant: dict | None = None
    rider: dict | None = None


class MeOut(Schema):
    user: MeUserOut


class AuthOut(Schema):
    token: str
    user: UserOut
