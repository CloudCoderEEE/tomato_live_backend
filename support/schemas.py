from ninja import Schema
from pydantic import Field


class SupportAskIn(Schema):
    order_id: str = Field(..., min_length=1)
    question: str = Field(..., min_length=1, max_length=1000)


class SupportAskOut(Schema):
    answer: str
    order_status: str
    eta_seconds: int | None = None
    delay_classification: str
    tools_used: list[str]
