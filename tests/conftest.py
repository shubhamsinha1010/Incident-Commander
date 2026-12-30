"""Root conftest.py — shared fixtures auto-discovered by pytest across all test modules."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Iterator
from typing import Any

import pytest

from incident_commander.core.config import get_settings
from incident_commander.core.constants import IncidentSeverity, IncidentStatus
from incident_commander.core.state import initial_state
from incident_commander.services.backends import Backends, override_backends
from incident_commander.services.memory_store import reset_store
from incident_commander.tools.fake_adapters import (
    FakeChangeBackend,
    FakeLogBackend,
    FakeMetricsBackend,
    FakeRollbackBackend,
    FakeRunbookBackend,
)

APPROVER = {"Authorization": "Bearer alice-token"}
VIEWER = {"Authorization": "Bearer vic-token"}
PAGERDUTY_SECRET = "pagerduty-test-secret"
DATADOG_TOKEN = "datadog-test-token"


def sign_pagerduty(payload: dict[str, Any], *secrets: str) -> dict[str, Any]:
    """Body and headers as PagerDuty would send them."""
    body = json.dumps(payload).encode()
    marks = [
        f"v1={hmac.new(s.encode(), body, hashlib.sha256).hexdigest()}"
        for s in secrets or (PAGERDUTY_SECRET,)
    ]
    headers = {"X-PagerDuty-Signature": ",".join(marks), "Content-Type": "application/json"}
    return {"content": body, "headers": headers}


@pytest.fixture(autouse=True)
def test_credentials(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Two people, both webhook secrets and the offline model, for tests only."""
    users = {
        hashlib.sha256(b"alice-token").hexdigest(): {"name": "alice", "role": "approver"},
        hashlib.sha256(b"vic-token").hexdigest(): {"name": "vic", "role": "viewer"},
    }
    monkeypatch.setenv("LLM_PROVIDER", "fake")  # never call a real model from a test
    monkeypatch.setenv("RECOVERY_WAIT_SECONDS", "0")
    monkeypatch.setenv("API_USERS", json.dumps(users))
    monkeypatch.setenv("PAGERDUTY_WEBHOOK_SECRET", PAGERDUTY_SECRET)
    monkeypatch.setenv("DATADOG_WEBHOOK_TOKEN", DATADOG_TOKEN)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture()
def fake_backends() -> Backends:
    """Inject fake backends and reset after each test."""
    rollback = FakeRollbackBackend()
    backends = Backends(
        logs=FakeLogBackend(),
        metrics=FakeMetricsBackend(rollback),
        changes=FakeChangeBackend(),
        runbooks=FakeRunbookBackend(),
        rollback=rollback,
    )
    override_backends(backends)
    yield backends
    override_backends(None)  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def clean_memory_store() -> None:
    """Reset long-term memory store before every test for isolation."""
    reset_store()


@pytest.fixture()
def checkout_incident_state() -> dict:
    return initial_state(
        incident_id="INC-001",
        title="checkout-api: high error rate (18%)",
        description=(
            "checkout-api p99 latency spiked to 2.4s and error rate is 18%. "
            "Payments are failing."
        ),
        severity=IncidentSeverity.CRITICAL,
        affected_service="checkout-api",
        alert_source="datadog",
    )


@pytest.fixture()
def investigating_state(checkout_incident_state: dict) -> dict:
    return {
        **checkout_incident_state,
        "status": IncidentStatus.INVESTIGATING,
        "log_findings": ["Error rate 18% — 3x above SLO", "Top error: Connection pool exhausted"],
        "metrics_findings": ["p99 latency 2400ms — 3x above baseline"],
        "change_findings": ["Deploy deploy-abc12345 by ci-bot 15 minutes ago — high risk"],
        "runbook_findings": ["Runbook: Post-Deploy Error Spike — rollback recommended"],
        "investigation_cycles": 1,
    }


@pytest.fixture()
def planned_state(investigating_state: dict) -> dict:
    return {
        **investigating_state,
        "diagnosis": "Recent deploy likely caused connection pool exhaustion.",
        "confidence": 0.85,
        "proposed_actions": [
            {
                "action_type": "rollback",
                "description": "Roll back checkout-api to previous version",
                "service": "checkout-api",
                "is_destructive": True,
                "priority": 1,
            }
        ],
        "needs_more_investigation": False,
    }


@pytest.fixture()
def approved_state(planned_state: dict) -> dict:
    return {
        **planned_state,
        "approved_action": planned_state["proposed_actions"][0],
        "approval_notes": "Approved by on-call engineer.",
        "status": IncidentStatus.REMEDIATING,
    }
