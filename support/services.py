import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
from django.conf import settings
from django.db import close_old_connections

from core.exceptions import APIError, INVALID_ID_ERRORS
from orders.models import Order, OrderStatus
from support.tools import (
    OPENAI_TOOL_SCHEMAS,
    TOOL_REGISTRY,
    classify_delay_reason,
    get_order_details,
    get_order_timeline_and_offers,
    get_rider_live_location_and_eta,
)

logger = logging.getLogger(__name__)

LLM_TIMEOUT_SECONDS = 12  # per provider call (Gemini refuses less than 10)
LLM_DEADLINE_SECONDS = 8  # what the customer waits at most before the built-in answer
_llm_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="llm")
UUID_RE = re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", re.IGNORECASE)

STRICT_SYSTEM_PROMPT = (
    "You are Tomato Live's order support assistant. "
    "CRITICAL GROUNDING RULES: "
    "1. NEVER invent, guess, or fabricate order statuses, ETAs, payment statuses, offer counts, or rider locations. "
    "2. Every single factual claim in your answer MUST come directly from backend tool outputs. "
    "3. State the current order status using its exact word, and do not mention statuses not reached yet. "
    "4. Call get_order_details, get_rider_live_location_and_eta, get_order_timeline_and_offers, and classify_delay_reason before answering. "
    "5. Keep responses concise, helpful, and explicit when data is unavailable."
)


STATUS_SENTENCES = {
    OrderStatus.PLACED: "has been PLACED and is waiting for the restaurant to accept it",
    OrderStatus.ACCEPTED: "was ACCEPTED by the restaurant and is being prepared",
    OrderStatus.READY: "is READY for pickup",
    OrderStatus.PICKED_UP: "has been PICKED UP and is on its way to you",
    OrderStatus.DELIVERED: "has been DELIVERED",
    OrderStatus.CANCELLED: "was CANCELLED",
}
STATUS_PATTERNS = {
    OrderStatus.PLACED: r"\bplaced\b",
    OrderStatus.ACCEPTED: r"\baccepted\b",
    OrderStatus.READY: r"\bready\b",
    OrderStatus.PICKED_UP: r"\bpicked[ _-]?up\b",
    OrderStatus.DELIVERED: r"\bdelivered\b",
    OrderStatus.CANCELLED: r"\bcancell?ed\b",
}


def _is_grounded(answer: str, status: str, reached: set[str]) -> bool:
    """
    Check an LLM answer against the database: it must name the real status and must not
    mention one the order never reached. Deliberately strict; a false alarm only means the
    customer gets the deterministic answer.
    """
    mentioned = {
        s.value for s, pat in STATUS_PATTERNS.items() if re.search(pat, answer, re.IGNORECASE)
    }
    return status in mentioned and mentioned <= reached | {status}


def _deterministic_answer(
    question: str,
    details: dict[str, Any],
    loc_eta: dict[str, Any],
    delay: dict[str, Any],
) -> str:
    status = details["status"]
    closed = status in (OrderStatus.DELIVERED, OrderStatus.CANCELLED)
    where = f"Your order from {details['restaurant_name']} {STATUS_SENTENCES[status]}."

    if loc_eta["rider_id"] and not closed:
        rider = loc_eta["rider_name"] or "Your rider"
        km = loc_eta[
            "distance_to_customer_km"
            if status == OrderStatus.PICKED_UP
            else "distance_to_restaurant_km"
        ]
        target = "you" if status == OrderStatus.PICKED_UP else "the restaurant"
        where += f" {rider} is assigned"
        if km is not None:
            seen = "is" if loc_eta["rider_online"] else "was last seen (now offline)"
            where += f" and {seen} {km:.1f} km from {target}"
        where += "."
    elif status == OrderStatus.READY:
        where += " No rider is assigned yet."

    if not closed and delay["classification"] != "PAYMENT_PENDING" and loc_eta["eta_seconds"]:
        where += f" Estimated arrival is in about {max(1, round(loc_eta['eta_seconds'] / 60))} min."

    if delay["classification"] == "ON_TIME":
        verb = "was" if closed else "is"
        why = f"It {verb} not late: every stage has been within its normal time."
    else:
        why = delay["reason"]

    parts = [where, why]
    if re.search(r"\b(why|late|delay\w*|slow|long)\b", question, re.IGNORECASE):
        parts.reverse()

    if re.search(r"\b(cancel|refund)", question, re.IGNORECASE):
        if status in (OrderStatus.PLACED, OrderStatus.ACCEPTED):
            parts.append("You can still cancel this order.")
        elif status == OrderStatus.READY:
            parts.append("Now that it is ready, only the restaurant or an admin can cancel it.")
        else:
            parts.append("It can no longer be cancelled.")
    return " ".join(parts)


def _resolve_order(order_id: str | None, question: str, claims: dict[str, Any]) -> Order:
    if not order_id:
        match = UUID_RE.search(question)
        order_id = match.group(0) if match else None
    if order_id:
        try:
            return Order.objects.only("id", "customer_id").get(id=order_id)
        except (Order.DoesNotExist, *INVALID_ID_ERRORS) as exc:
            raise APIError(404, "ORDER_NOT_FOUND", f"Order {order_id} not found") from exc

    mine = Order.objects.filter(customer_id=claims["sub"]).order_by("-created_at")
    closed = (OrderStatus.DELIVERED, OrderStatus.CANCELLED)
    order = mine.exclude(status__in=closed).first() or mine.first()
    if order is None:
        raise APIError(404, "ORDER_NOT_FOUND", "You have no orders yet")
    return order


def _run_gemini(order_id: str, question: str, tools_used: list[str]) -> str | None:
    if not settings.GEMINI_API_KEY:
        return None
    try:
        from google import genai
        from google.genai import types

        client = genai.Client(
            api_key=settings.GEMINI_API_KEY,
            http_options=types.HttpOptions(timeout=LLM_TIMEOUT_SECONDS * 1000),
        )

        def bind(name: str):
            # No parameters: the order was authorized by us, so a prompt-injected question
            # cannot make the model read somebody else's
            def tool() -> dict[str, Any]:
                tools_used.append(name)
                return TOOL_REGISTRY[name](order_id)

            tool.__name__ = name
            tool.__doc__ = TOOL_REGISTRY[name].__doc__
            return tool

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
                tools=[bind(name) for name in TOOL_REGISTRY],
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
        with httpx.Client(timeout=LLM_TIMEOUT_SECONDS) as client:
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
                    logger.warning("OpenAI returned %s: %s", resp.status_code, resp.text[:300])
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


def _ask_llm(order_id: str, question: str) -> tuple[str | None, list[str]]:
    """Try the configured providers within one overall deadline, tool calls included."""

    def work() -> tuple[str | None, list[str]]:
        used: list[str] = []
        try:
            answer = _run_gemini(order_id, question, used) or _run_openai(order_id, question, used)
            return answer, used
        finally:
            close_old_connections()

    future = _llm_pool.submit(work)
    try:
        return future.result(timeout=LLM_DEADLINE_SECONDS)
    except TimeoutError:
        future.cancel()
        logger.warning("LLM missed the %ss deadline for order %s", LLM_DEADLINE_SECONDS, order_id)
        return None, []


def ask_grounded_support(
    order_id: str | None,
    question: str,
    claims: dict[str, Any],
) -> dict[str, Any]:
    order = _resolve_order(order_id, question, claims)
    if claims.get("role") != "admin" and str(order.customer_id) != str(claims.get("sub", "")):
        raise APIError(403, "FORBIDDEN", "You can only request support for your own orders")

    oid = str(order.id)
    tools_used: list[str] = []
    llm_answer: str | None = None
    if settings.GEMINI_API_KEY or settings.OPENAI_API_KEY:
        # Do not sit on a pooled DB connection while waiting for the provider
        close_old_connections()
        llm_answer, tools_used = _ask_llm(oid, question)

    # Structured fields always come from the tools, never from the model
    details = get_order_details(oid)
    loc_eta = get_rider_live_location_and_eta(oid)
    timeline = get_order_timeline_and_offers(oid)
    delay = classify_delay_reason(oid)

    if llm_answer:
        reached = {ev["to_status"] for ev in timeline["events"]}
        if not _is_grounded(llm_answer, details["status"], reached):
            logger.warning("Discarded an ungrounded LLM answer for order %s", oid)
            llm_answer = None

    return {
        "answer": llm_answer or _deterministic_answer(question, details, loc_eta, delay),
        "order_id": oid,
        "order_status": details["status"],
        "eta_seconds": loc_eta["eta_seconds"],
        "delay_classification": delay["classification"],
        "delay_reason": delay["reason"],
        "tools_used": list(dict.fromkeys([*tools_used, *TOOL_REGISTRY])),
    }
