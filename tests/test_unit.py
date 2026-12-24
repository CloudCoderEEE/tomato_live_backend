import hashlib
import hmac
import time

import pytest

from core.exceptions import APIError
from core.geo import (
    calculate_batch_detour_km,
    calculate_eta_seconds,
    compute_surge_multiplier,
    haversine_km,
)
from orders.state_machine import validate_order_transition
from payments.services import verify_webhook_signature


def test_haversine_and_eta_state_aware():
    d = haversine_km(12.9716, 77.5946, 12.9816, 77.6046)
    assert 1.4 < d < 1.7

    eta_placed = calculate_eta_seconds("PLACED", 12.9716, 77.5946, 12.9916, 77.6146)
    eta_accepted = calculate_eta_seconds("ACCEPTED", 12.9716, 77.5946, 12.9916, 77.6146)
    eta_ready_assigned = calculate_eta_seconds(
        "READY", 12.9716, 77.5946, 12.9916, 77.6146, rider_lat=12.968, rider_lng=77.590
    )
    eta_picked_up = calculate_eta_seconds(
        "PICKED_UP", 12.9716, 77.5946, 12.9916, 77.6146, rider_lat=12.985, rider_lng=77.608
    )
    eta_delivered = calculate_eta_seconds("DELIVERED", 12.9716, 77.5946, 12.9916, 77.6146)

    assert eta_placed > eta_accepted > eta_picked_up > eta_delivered == 0
    assert eta_ready_assigned > 0


def test_batch_detour_same_vs_opposite_direction():
    # Same restaurant, both drop-offs heading east (same direction) -> compatible
    same_dir = calculate_batch_detour_km(
        12.9716, 77.5946, 12.9716, 77.6120,
        12.9716, 77.5946, 12.9716, 77.6240,
    )
    assert same_dir["compatible"] is True
    assert same_dir["detour_km"] < 0.5

    # Same restaurant, opposite directions (east vs west) -> incompatible
    opp_dir = calculate_batch_detour_km(
        12.9716, 77.5946, 12.9716, 77.6180,
        12.9716, 77.5946, 12.9716, 77.5650,
    )
    assert opp_dir["compatible"] is False
    assert opp_dir["detour_km"] > 2.0

    # Far restaurants (> 1km apart) -> incompatible
    far_rest = calculate_batch_detour_km(
        12.9716, 77.5946, 12.9716, 77.6120,
        12.9900, 77.5946, 12.9900, 77.6120,
    )
    assert far_rest["compatible"] is False
    assert far_rest["restaurant_distance_km"] > 1.0


def test_surge_multiplier_tiers():
    assert compute_surge_multiplier(2, 10) == 1.0
    assert compute_surge_multiplier(5, 4) == 1.15
    assert compute_surge_multiplier(8, 4) == 1.35
    assert compute_surge_multiplier(12, 4) == 1.6
    assert compute_surge_multiplier(20, 4) == 2.0


def test_state_machine_payment_gate_and_roles():
    # Reject PLACED -> ACCEPTED before payment
    with pytest.raises(APIError) as exc:
        validate_order_transition(
            current_status="PLACED",
            next_status="ACCEPTED",
            payment_status="PENDING",
            actor_role="restaurant",
            is_restaurant_owner=True,
            is_order_customer=False,
            is_assigned_rider=False,
        )
    assert exc.value.status_code == 409
    assert exc.value.code == "PAYMENT_REQUIRED"

    # Allow PLACED -> ACCEPTED once PAID
    validate_order_transition(
        current_status="PLACED",
        next_status="ACCEPTED",
        payment_status="PAID",
        actor_role="restaurant",
        is_restaurant_owner=True,
        is_order_customer=False,
        is_assigned_rider=False,
    )

    # Customer cannot cancel READY order
    with pytest.raises(APIError) as exc:
        validate_order_transition(
            current_status="READY",
            next_status="CANCELLED",
            payment_status="PAID",
            actor_role="customer",
            is_restaurant_owner=False,
            is_order_customer=True,
            is_assigned_rider=False,
        )
    assert exc.value.status_code == 403

    # Cannot transition out of terminal states
    for terminal in ("PICKED_UP", "DELIVERED", "CANCELLED"):
        with pytest.raises(APIError) as exc:
            validate_order_transition(
                current_status=terminal,
                next_status="CANCELLED",
                payment_status="PAID",
                actor_role="admin",
                is_restaurant_owner=False,
                is_order_customer=False,
                is_assigned_rider=False,
            )
        assert exc.value.status_code == 409


def test_hmac_webhook_verification():
    secret = "unit_test_secret_xyz"
    raw = b'{"id":"evt_1","type":"payment.succeeded","data":{"order_id":"abc","amount":12.5}}'
    now = 1_700_000_000
    good_sig = hmac.new(secret.encode(), f"{now}.".encode() + raw, hashlib.sha256).hexdigest()

    # Valid signature passes
    verify_webhook_signature(raw, f"t={now},v1={good_sig}", secret=secret, now_ts=now)

    # Forged signature rejected with 401
    with pytest.raises(APIError) as exc:
        verify_webhook_signature(raw, f"t={now},v1={'0' * 64}", secret=secret, now_ts=now)
    assert exc.value.status_code == 401

    # Tampered raw bytes rejected with 401
    tampered = raw.replace(b"12.5", b"1.00")
    with pytest.raises(APIError) as exc:
        verify_webhook_signature(tampered, f"t={now},v1={good_sig}", secret=secret, now_ts=now)
    assert exc.value.status_code == 401

    # Stale timestamp (> 300s) rejected with 401
    stale_ts = now - 301
    stale_sig = hmac.new(secret.encode(), f"{stale_ts}.".encode() + raw, hashlib.sha256).hexdigest()
    with pytest.raises(APIError) as exc:
        verify_webhook_signature(raw, f"t={stale_ts},v1={stale_sig}", secret=secret, now_ts=now)
    assert exc.value.status_code == 401

    # Missing header rejected with 401
    with pytest.raises(APIError) as exc:
        verify_webhook_signature(raw, None, secret=secret, now_ts=now)
    assert exc.value.status_code == 401


def test_database_config_pooling_postgres_vs_sqlite(monkeypatch):
    from config.settings import _build_database_config

    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db.example:5432/mydb")
    monkeypatch.delenv("DB_POOL_MIN_SIZE", raising=False)
    monkeypatch.delenv("DB_POOL_MAX_SIZE", raising=False)
    monkeypatch.delenv("DB_POOL_TIMEOUT", raising=False)
    pg_cfg = _build_database_config()
    assert pg_cfg["ENGINE"] == "django.db.backends.postgresql"
    assert pg_cfg["CONN_MAX_AGE"] == 0
    assert pg_cfg["OPTIONS"]["pool"] == {"min_size": 2, "max_size": 20, "timeout": 15}

    monkeypatch.setenv("DB_POOL_MAX_SIZE", "10")
    worker_cfg = _build_database_config()
    assert worker_cfg["OPTIONS"]["pool"]["max_size"] == 10

    monkeypatch.setenv("DATABASE_URL", "sqlite:///test.sqlite3")
    sqlite_cfg = _build_database_config()
    assert sqlite_cfg["ENGINE"] == "django.db.backends.sqlite3"
    assert "OPTIONS" not in sqlite_cfg
    assert "CONN_MAX_AGE" not in sqlite_cfg


def test_default_rate_limit_high_enough_for_eval(monkeypatch):
    import ast
    from pathlib import Path

    # Verify the fallback default in config/settings.py is 5000 regardless of local .env
    src = Path("config/settings.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    found = None
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id == "RATE_LIMIT_DEFAULT_PER_MIN":
                    found = node.value
    assert isinstance(found, ast.Call)
    assert isinstance(found.args[1], ast.Constant)
    assert found.args[1].value == 5000
