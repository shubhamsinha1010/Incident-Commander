"""Who may do what: login, roles, webhook signatures, repeated alerts and approvals."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient

from api.app import create_app
from incident_commander.core.config import get_settings
from incident_commander.core.constants import IncidentSeverity, IncidentStatus
from incident_commander.core.state import initial_state
from incident_commander.graphs.supervisor import graph
from tests.conftest import APPROVER, DATADOG_TOKEN, PAGERDUTY_SECRET, VIEWER, sign_pagerduty

API = "/api/v1"
ROLLBACK = {
    "action_type": "rollback",
    "description": "Rollback checkout-api",
    "service": "checkout-api",
    "is_destructive": True,
    "priority": 1,
}


@pytest.fixture()
async def client() -> AsyncClient:
    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def seed(incident_id: str, status: str = IncidentStatus.AWAITING_APPROVAL) -> None:
    state = initial_state(
        incident_id=incident_id,
        title="Needs a rollback",
        description="Errors after a deploy",
        severity=IncidentSeverity.CRITICAL,
        affected_service="checkout-api",
    )
    await graph.aupdate_state(
        {"configurable": {"thread_id": incident_id}},
        {**state, "status": status, "proposed_actions": [ROLLBACK]},
        as_node="planner",
    )


async def saved(incident_id: str) -> dict[str, Any]:
    return (await graph.aget_state({"configurable": {"thread_id": incident_id}})).values


@pytest.fixture()
def executor() -> Any:
    """Count how often the approved action would really run."""
    with patch("api.routes.incidents.start_run") as run:
        run.side_effect = lambda _: finished()
        yield run


def finished() -> asyncio.Queue[None]:
    """The updates of a run that has already ended."""
    updates: asyncio.Queue[None] = asyncio.Queue()
    updates.put_nowait(None)
    return updates


class TestLogin:
    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("POST", ""),
            ("GET", "/INC-1"),
            ("PATCH", "/INC-1/approve"),
            ("PATCH", "/INC-1/edit-plan"),
            ("GET", "/INC-1/history"),
            ("GET", "/INC-1/trace"),
            ("DELETE", "/INC-1"),
        ],
    )
    @pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}])
    async def test_every_incident_route_needs_a_valid_token(
        self, client: AsyncClient, method: str, path: str, headers: dict[str, str]
    ) -> None:
        resp = await client.request(method, f"{API}/incidents{path}", headers=headers)
        assert resp.status_code == 401

    @pytest.mark.parametrize("users", ["", "{}"])
    async def test_no_configured_users_means_nobody_gets_in(
        self, client: AsyncClient, monkeypatch: pytest.MonkeyPatch, users: str
    ) -> None:
        monkeypatch.setenv("API_USERS", users)
        get_settings.cache_clear()
        assert (await client.get(f"{API}/incidents/X", headers=APPROVER)).status_code == 401

    async def test_the_hash_in_the_config_is_not_a_token(self, client: AsyncClient) -> None:
        digest = next(iter(get_settings().api_users))
        headers = {"Authorization": f"Bearer {digest}"}
        assert (await client.get(f"{API}/incidents/X", headers=headers)).status_code == 401

    def test_printing_the_settings_hides_secrets(self, monkeypatch: pytest.MonkeyPatch) -> None:
        names = ("OPENAI_API_KEY", "LANGCHAIN_API_KEY", "DATABASE_URL")
        for name in (*names, "PAGERDUTY_WEBHOOK_SECRET", "DATADOG_WEBHOOK_TOKEN"):
            monkeypatch.setenv(name, "do-not-print")
        get_settings.cache_clear()
        assert "do-not-print" not in repr(get_settings())

    async def test_viewer_can_read_but_not_decide(self, client: AsyncClient) -> None:
        await seed("INC-VIEWER")
        url = f"{API}/incidents/INC-VIEWER"
        assert (await client.get(url, headers=VIEWER)).status_code == 200
        approve = await client.patch(f"{url}/approve", json={}, headers=VIEWER)
        edit = await client.patch(f"{url}/edit-plan", json={"updates": {}}, headers=VIEWER)
        close = await client.delete(url, headers=VIEWER)
        assert [approve.status_code, edit.status_code, close.status_code] == [403, 403, 403]
        assert (await saved("INC-VIEWER"))["status"] == IncidentStatus.AWAITING_APPROVAL


class TestApproval:
    async def test_records_who_approved(self, client: AsyncClient, executor: Any) -> None:
        await seed("INC-WHO")
        resp = await client.patch(
            f"{API}/incidents/INC-WHO/approve", json={"notes": "ok"}, headers=APPROVER
        )
        assert resp.status_code in (200, 202)
        state = await saved("INC-WHO")
        assert state["approved_by"] == "alice"
        assert state["audit_trail"][-1]["approved_by"] == "alice"
        shown = await client.get(f"{API}/incidents/INC-WHO", headers=VIEWER)
        assert shown.json()["approved_by"] == "alice"

    async def test_two_approvals_at_once_run_the_action_once(
        self, client: AsyncClient, executor: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await seed("INC-RACE")
        read = graph.aget_state

        async def slow_read(*args: Any, **kwargs: Any) -> Any:
            result = await read(*args, **kwargs)
            await asyncio.sleep(0.01)  # a real database gives others time to read too
            return result

        monkeypatch.setattr(graph, "aget_state", slow_read)
        url = f"{API}/incidents/INC-RACE/approve"
        replies = await asyncio.gather(
            *(client.patch(url, json={}, headers=APPROVER) for _ in range(10))
        )
        codes = sorted(r.status_code for r in replies)
        assert codes[1:] == [409] * 9
        assert executor.call_count == 1

    @pytest.mark.parametrize(
        "status",
        [IncidentStatus.INVESTIGATING, IncidentStatus.RESOLVED, IncidentStatus.CLOSED],
    )
    async def test_only_a_waiting_incident_can_be_approved_or_edited(
        self, client: AsyncClient, executor: Any, status: str
    ) -> None:
        incident_id = f"INC-LATE-{status}"
        await seed(incident_id, status)
        url = f"{API}/incidents/{incident_id}"
        approve = await client.patch(f"{url}/approve", json={}, headers=APPROVER)
        edit = await client.patch(f"{url}/edit-plan", json={"updates": {}}, headers=APPROVER)
        assert [approve.status_code, edit.status_code] == [409, 409]
        assert executor.call_count == 0


def pagerduty_event(incident_id: str, event_type: str = "incident.triggered") -> dict[str, Any]:
    return {
        "event": {
            "id": "01EVENT",
            "event_type": event_type,
            "resource_type": "incident",
            "data": {
                "id": incident_id,
                "type": "incident",
                "title": "checkout-api: high error rate",
                "urgency": "high",
                "service": {"id": "SVC1", "summary": "checkout-api"},
            },
        }
    }


@pytest.fixture()
def started() -> Any:
    with patch("api.routes.webhooks.start_run") as run:
        yield run


class TestPagerDutyWebhook:
    URL = f"{API}/webhooks/pagerduty"

    async def test_signed_v3_event_starts_an_incident(
        self, client: AsyncClient, started: Any
    ) -> None:
        resp = await client.post(self.URL, **sign_pagerduty(pagerduty_event("V3OK")))
        assert resp.json()["incidents_created"] == ["PD-V3OK"]
        assert (await saved("PD-V3OK"))["affected_service"] == "checkout-api"

    async def test_either_secret_works_while_it_is_being_changed(
        self, client: AsyncClient, started: Any
    ) -> None:
        request = sign_pagerduty(pagerduty_event("ROTATE"), "old-secret", PAGERDUTY_SECRET)
        assert (await client.post(self.URL, **request)).status_code == 202

    async def test_unsigned_forged_or_changed_requests_are_refused(
        self, client: AsyncClient, started: Any
    ) -> None:
        good = sign_pagerduty(pagerduty_event("FORGED"), PAGERDUTY_SECRET)
        changed = {**good, "content": good["content"].replace(b"checkout-api", b"payments-svc")}
        replies = [
            await client.post(self.URL, json=pagerduty_event("FORGED")),
            await client.post(self.URL, **sign_pagerduty(pagerduty_event("FORGED"), "guess")),
            await client.post(self.URL, **changed),
        ]
        assert [r.status_code for r in replies] == [401, 401, 401]
        assert started.call_count == 0

    async def test_missing_secret_refuses_everything(
        self, client: AsyncClient, started: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PAGERDUTY_WEBHOOK_SECRET", "")
        get_settings.cache_clear()
        request = sign_pagerduty(pagerduty_event("X"), "")
        assert (await client.post(self.URL, **request)).status_code == 401

    async def test_repeated_alert_starts_one_investigation(
        self, client: AsyncClient, started: Any
    ) -> None:
        request = sign_pagerduty(pagerduty_event("REPEAT"), PAGERDUTY_SECRET)
        replies = await asyncio.gather(*(client.post(self.URL, **request) for _ in range(5)))
        assert {r.status_code for r in replies} == {202}
        assert started.call_count == 1

    async def test_repeated_alert_leaves_a_waiting_approval_alone(
        self, client: AsyncClient, started: Any
    ) -> None:
        await seed("PD-WAITING")
        await client.post(self.URL, **sign_pagerduty(pagerduty_event("WAITING"), PAGERDUTY_SECRET))
        state = await saved("PD-WAITING")
        assert state["status"] == IncidentStatus.AWAITING_APPROVAL
        assert state["proposed_actions"] == [ROLLBACK]

    @pytest.mark.parametrize(("hours", "starts"), [(47, 1), (50, 0)])
    async def test_an_old_copy_is_ignored_but_a_late_retry_is_not(
        self, client: AsyncClient, started: Any, hours: int, starts: int
    ) -> None:
        """PagerDuty retries for up to 48 hours, and its signature never expires."""
        event = pagerduty_event(f"OLD-{hours}")
        event["event"]["occurred_at"] = (
            (datetime.now(tz=UTC) - timedelta(hours=hours)).isoformat().replace("+00:00", "Z")
        )
        resp = await client.post(self.URL, **sign_pagerduty(event))
        assert (resp.status_code, started.call_count) == (202, starts)

    async def test_other_events_do_not_start_an_investigation(
        self, client: AsyncClient, started: Any
    ) -> None:
        event = pagerduty_event("ACK", "incident.acknowledged")
        resp = await client.post(self.URL, **sign_pagerduty(event, PAGERDUTY_SECRET))
        assert (resp.status_code, resp.json()["incidents_created"]) == (202, [])


class TestDatadogWebhook:
    URL = f"{API}/webhooks/datadog"

    async def test_needs_the_shared_token(
        self, client: AsyncClient, started: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        alert = {"title": "High latency", "service": "payments-svc"}
        good = {"X-Webhook-Token": DATADOG_TOKEN}
        bad = {"X-Webhook-Token": "no"}
        codes = [
            (await client.post(self.URL, json=alert)).status_code,
            (await client.post(self.URL, json=alert, headers=bad)).status_code,
            (await client.post(self.URL, json=alert, headers=good)).status_code,
        ]
        assert codes == [401, 401, 202]
        monkeypatch.setenv("DATADOG_WEBHOOK_TOKEN", "")
        get_settings.cache_clear()
        empty = await client.post(self.URL, json=alert, headers={"X-Webhook-Token": ""})
        assert empty.status_code == 401

    @pytest.mark.parametrize("alert_id", ["777", 778])
    async def test_repeated_alert_with_an_id_starts_one_investigation(
        self, client: AsyncClient, started: Any, alert_id: str | int
    ) -> None:
        for _ in range(3):
            await client.post(
                self.URL,
                json={"id": alert_id, "title": "High latency"},
                headers={"X-Webhook-Token": DATADOG_TOKEN},
            )
        assert started.call_count == 1
