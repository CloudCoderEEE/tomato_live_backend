import json
import logging
import re
from typing import Any

import httpx
from django.conf import settings

from core.exceptions import APIError
from orders.models import Order
from support.tools import (
    OPENAI_TOOL_SCHEMAS,
    TOOL_REGISTRY,
    classify_delay_reason,
    get_order_details,
    get_order_timeline_and_offers,
    get_rider_live_location_and_eta,
)

logger = logging.getLogger(__name__)

STRICT_SYSTEM_PROMPT = (
    "You are Tomato Live's order support assistant. "
    "CRITICAL GROUNDING RULES: "
    "1. NEVER invent, guess, or fabricate order statuses, ETAs, payment statuses, offer counts, or rider locations. "
    "2. Every single factual claim in your answer MUST come directly from backend tool outputs. "
    "3. Call get_order_details, get_rider_live_location_and_eta, get_order_timeline_and_offers, and classify_delay_reason before answering. "
    "4. Keep responses concise, helpful, and explicit when data is unavailable."
)


def _deterministic_answer(
    question: str,
    details: dict[str, Any],
    loc_eta: dict[str, Any],
    timeline: dict[str, Any],
    delay: dict[str, Any],
) -> str:
    eta_s = loc_eta.get("eta_seconds")
    if details["status"] == "DELIVERED":
        eta_text = "0s (already delivered)"
    elif details["status"] == "CANCELLED":
        eta_text = "not applicable (order cancelled)"
    elif eta_s is not None and eta_s > 0:
        eta_text = f"~{max(1, round(eta_s / 60))} minute(s) ({eta_s}s)"
    else:
        eta_text = "not currently available"

    parts = [
        f"Order {details['order_id']} from {details['restaurant_name']} is currently "
        f"{details['status']} (payment: {details['payment_status']})."
    ]

    if loc_eta.get("rider_id"):
        loc = loc_eta.get("rider_location")
        loc_text = (
            f"at ({loc['lat']:.4f}, {loc['lng']:.4f})"
            if loc
            else "without a live GPS coordinate yet"
        )
        online_text = "online" if loc_eta.get("rider_online") else "currently offline"
        parts.append(
            f"Rider {loc_eta.get('rider_name') or loc_eta['rider_id']} is {online_text} {loc_text}."
        )
    elif details["status"] not in ("DELIVERED", "CANCELLED"):
        parts.append("No rider is assigned yet.")

    parts.append(f"Estimated ETA: {eta_text}.")

    summary = timeline["offer_summary"]
    if summary["total"] > 0:
        parts.append(
            f"Dispatch offers: {summary['total']} total "
            f"({summary['accepted']} accepted, {summary['pending']} pending, "
            f"{summary['expired']} expired, {summary['rejected']} rejected)."
        )

    parts.append(f"Assessment ({delay['classification']}): {delay['reason']}")

    if re.search(r"\bcancel|refund\b", question, re.IGNORECASE):
        if details["status"] in ("PLACED", "ACCEPTED"):
            parts.append("You can still cancel this order.")
        elif details["status"] == "READY":
            parts.append("In READY status, cancellation requires restaurant or admin action.")
        else:
            parts.append(f"Orders in {details['status']} status cannot be cancelled.")

    return " ".join(parts)


def _run_gemini(order_id: str, question: str, tools_used: list[str]) -> str | None:
    if not settings.GEMINI_API_KEY:
        return None
    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=settings.GEMINI_API_KEY)

        def tool_order_details(oid: str) -> dict[str, Any]:
            """Fetch authoritative order status, payment status, total, restaurant, and timestamps."""
            tools_used.append("get_order_details")
            return get_order_details(oid)

        def tool_rider_eta(oid: str) -> dict[str, Any]:
            """Fetch rider online status, live Redis GPS coordinates, and calculated ETA."""
            tools_used.append("get_rider_live_location_and_eta")
            return get_rider_live_location_and_eta(oid)

        def tool_timeline(oid: str) -> dict[str, Any]:
            """Fetch order transition timeline and dispatch offers."""
            tools_used.append("get_order_timeline_and_offers")
            return get_order_timeline_and_offers(oid)

        def tool_classify_delay(oid: str) -> dict[str, Any]:
            """Classify and persist the structured ops delay reason in DelayClassification."""
            tools_used.append("classify_delay_reason")
            return classify_delay_reason(oid)

        tool_order_details.__name__ = "get_order_details"
        tool_rider_eta.__name__ = "get_rider_live_location_and_eta"
        tool_timeline.__name__ = "get_order_timeline_and_offers"
        tool_classify_delay.__name__ = "classify_delay_reason"

        response = client.models.generate_content(
            model=settings.GEMINI_MODEL,
            contents=(
                f"Order ID: {order_id}\n"
                f"Customer question: {question}\n"
                "Call the backend tools to gather facts before replying."
            ),
            config=types.GenerateContentConfig(
                system_instruction=STRICT_SYSTEM_PROMPT,
                temperature=0.1,
                tools=[
                    tool_order_details,
                    tool_rider_eta,
                    tool_timeline,
                    tool_classify_delay,
                ],
            ),
        )
        return (response.text or "").strip() or None
    except Exception as exc:
        logger.warning("Gemini tool-calling fallback triggered: %s", exc)
        return None


def _run_openai(order_id: str, question: str, tools_used: list[str]) -> str | None:
    if not settings.OPENAI_API_KEY:
        return None
    try:
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": STRICT_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    f"Order ID: {order_id}\n"
                    f"Customer question: {question}\n"
                    "Call the backend tools to gather facts before replying."
                ),
            },
        ]
        headers = {
            "Authorization": f"Bearer {settings.OPENAI_API_KEY}",
            "Content-Type": "application/json",
        }
        with httpx.Client(timeout=20.0) as client:
            for _ in range(5):
                resp = client.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers=headers,
                    json={
                        "model": settings.OPENAI_MODEL,
                        "temperature": 0.1,
                        "messages": messages,
                        "tools": OPENAI_TOOL_SCHEMAS,
                        "tool_choice": "auto",
                    },
                )
                if resp.status_code != 200:
                    return None
                msg = resp.json()["choices"][0]["message"]
                tool_calls = msg.get("tool_calls")
                if not tool_calls:
                    return (msg.get("content") or "").strip() or None
                messages.append(msg)
                for tc in tool_calls:
                    fn_name = tc["function"]["name"]
                    fn = TOOL_REGISTRY.get(fn_name)
                    if fn is None:
                        continue
                    tools_used.append(fn_name)
                    output = fn(order_id)
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "content": json.dumps(output, default=str),
                        }
                    )
        return None
    except Exception as exc:
        logger.warning("OpenAI tool-calling fallback triggered: %s", exc)
        return None


def ask_grounded_support(
    order_id: str,
    question: str,
    claims: dict[str, Any],
) -> dict[str, Any]:
    try:
        order = Order.objects.only("id", "customer_id").get(id=order_id)
    except (Order.DoesNotExist, ValueError) as exc:
        raise APIError(404, "ORDER_NOT_FOUND", f"Order {order_id} not found") from exc

    role = claims.get("role")
    sub = str(claims.get("sub", ""))
    if role != "admin" and str(order.customer_id) != sub:
        raise APIError(403, "FORBIDDEN", "You can only request support for your own orders")

    tools_used: list[str] = []
    llm_answer: str | None = None

    if settings.GEMINI_API_KEY:
        llm_answer = _run_gemini(str(order.id), question, tools_used)
    elif settings.OPENAI_API_KEY:
        llm_answer = _run_openai(str(order.id), question, tools_used)

    # Always ground structured response fields from real backend tools
    details = get_order_details(str(order.id))
    loc_eta = get_rider_live_location_and_eta(str(order.id))
    timeline = get_order_timeline_and_offers(str(order.id))
    delay = classify_delay_reason(str(order.id))

    for tool_name in (
        "get_order_details",
        "get_rider_live_location_and_eta",
        "get_order_timeline_and_offers",
        "classify_delay_reason",
    ):
        if tool_name not in tools_used:
            tools_used.append(tool_name)

    answer = llm_answer or _deterministic_answer(question, details, loc_eta, timeline, delay)

    return {
        "answer": answer,
        "order_status": details["status"],
        "eta_seconds": loc_eta["eta_seconds"],
        "delay_classification": delay["classification"],
        "tools_used": tools_used,
    }
