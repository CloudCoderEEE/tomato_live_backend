from django.http import HttpRequest
from ninja import Router

from core.auth import jwt_auth, require_roles
from support.schemas import SupportAskIn, SupportAskOut
from support.services import ask_grounded_support

router = Router(tags=["Support"])


@router.post("/ask", auth=jwt_auth, response={200: SupportAskOut})
def support_ask_view(request: HttpRequest, payload: SupportAskIn):
    require_roles(request.auth, ("customer", "admin"))
    return ask_grounded_support(payload.order_id, payload.question, request.auth)
