import json
import os
import time
import hashlib
import hmac

# Tests must never call (or bill) a real LLM, whatever the local .env holds
os.environ["GEMINI_API_KEY"] = ""
os.environ["OPENAI_API_KEY"] = ""

import pytest
from django.test import Client

from core.redis_client import get_redis, reset_redis_clients


def sign_webhook_header(raw_body: bytes, secret: str, timestamp: int | None = None) -> str:
    ts = int(time.time()) if timestamp is None else timestamp
    digest = hmac.new(
        secret.encode("utf-8"),
        f"{ts}.".encode("utf-8") + raw_body,
        hashlib.sha256,
    ).hexdigest()
    return f"t={ts},v1={digest}"


def is_redis_available() -> bool:
    try:
        reset_redis_clients()
        return bool(get_redis().ping())
    except Exception:
        return False


def json_post(client: Client, path: str, payload: dict, headers: dict | None = None):
    hdrs = {"HTTP_AUTHORIZATION": headers["Authorization"]} if headers and "Authorization" in headers else {}
    if headers and "Idempotency-Key" in headers:
        hdrs["HTTP_IDEMPOTENCY_KEY"] = headers["Idempotency-Key"]
    if headers and "X-Signature" in headers:
        hdrs["HTTP_X_SIGNATURE"] = headers["X-Signature"]
    return client.post(
        path,
        data=json.dumps(payload),
        content_type="application/json",
        **hdrs,
    )


@pytest.fixture
def api_client() -> Client:
    return Client()


@pytest.fixture
def webhook_secret(settings) -> str:
    secret = "test_signing_secret_not_real_12345"
    settings.PAYMENT_WEBHOOK_SECRET = secret
    return secret


@pytest.fixture
def eval_enabled(monkeypatch):
    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "true")
