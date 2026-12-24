from ninja import Schema
from pydantic import AliasChoices, Field


class SupportAskIn(Schema):
    order_id: str | None = Field(
        default=None, description="Defaults to your most recent open order."
    )
    question: str = Field(
        ...,
        min_length=1,
        max_length=1000,
        validation_alias=AliasChoices("question", "message", "query"),
    )


class SupportAskOut(Schema):
    answer: str
    order_id: str
    order_status: str
    eta_seconds: int | None = None
    delay_classification: str
    delay_reason: str
    tools_used: list[str]


class DelayedOrderOut(Schema):
    order_id: str
    classification: str
    reason: str
    metrics: dict


class DelayReportOut(Schema):
    late_now: dict[str, int]
    orders: list[DelayedOrderOut]
    logged: dict[str, int]
    window_hours: int
