from django.http import HttpRequest
from ninja import Query, Router

from core.auth import jwt_auth, require_roles
from core.schemas import errors
from support.schemas import DelayReportOut, SupportAskIn, SupportAskOut
from support.services import ask_grounded_support
from support.tools import delay_report

router = Router(tags=["Support"])


@router.post(
    "/ask", auth=jwt_auth, response={200: SupportAskOut, **errors(400, 401, 403, 404)}
)
def support_ask_view(request: HttpRequest, payload: SupportAskIn):
    require_roles(request.auth, ("customer", "admin"))
    return ask_grounded_support(payload.order_id, payload.question, request.auth)


@router.get("/delays", auth=jwt_auth, response={200: DelayReportOut, **errors(400, 401, 403)})
def delay_report_view(request: HttpRequest, hours: int = Query(24, ge=1, le=720)):
    """Ops: open orders that are late right now with the reason, and reasons logged recently."""
    require_roles(request.auth, ("admin",))
    return delay_report(hours)
