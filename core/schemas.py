"""Response shapes shared by the routers (they also drive the OpenAPI docs)."""
from ninja import Schema


class ErrorBody(Schema):
    code: str
    message: str
    details: list = []


class ErrorOut(Schema):
    error: ErrorBody


def errors(*codes: int) -> dict:
    return {frozenset(codes): ErrorOut}
