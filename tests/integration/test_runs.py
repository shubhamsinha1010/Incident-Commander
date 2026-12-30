"""Runs belong to the server, not to whoever is watching. And they never just stop."""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import psycopg
import pytest
from httpx import ASGITransport, AsyncClient
from psycopg.types.json import Jsonb

from api.app import create_app
from api.routes import incidents
from incident_commander.core.config import get_settings
from incident_commander.core.constants import IncidentSeverity, IncidentStatus
from incident_commander.core.state import initial_state
from incident_commander.graphs.supervisor import build_graph, graph
from incident_commander.services.checkpointer import get_async_checkpointer
from tests.conftest import APPROVER, VIEWER

URL = "/api/v1/incidents"


@pytest.fixture()
async def client(fake_backends: Any) -> AsyncIterator[AsyncClient]:
    fake_backends.rollback = MagicMock(wraps=fake_backends.rollback)
    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://test", headers=APPROVER) as c:
        yield c


async def save(incident_id: str) -> None:
    state = initial_state(
        incident_id=incident_id,
        title="checkout-api errors",
        description="**Service:** checkout-api is failing",
        severity=IncidentSeverity.CRITICAL,
        affected_service="checkout-api",
    )
    config = {"configurable": {"thread_id": incident_id}}
    await graph.aupdate_state(config, state, as_node="__start__")


async def finish(incident_id: str) -> dict[str, Any]:
    """Run to the pause or the end. Returns the last state."""
    updates, last = incidents.start_run(incident_id), {}
    while (state := await updates.get()) is not None:
        last = state
    return last


async def test_leaving_the_stream_does_not_stop_the_run() -> None:
    await save("INC-LEAVE")
    stream = incidents._watch("INC-LEAVE", incidents.start_run("INC-LEAVE"))
    await anext(stream)
    await stream.aclose()  # the browser tab is closed

    for _ in range(100):
        await asyncio.sleep(0.02)
        state = await incidents._get_state("INC-LEAVE")
        if state["status"] == IncidentStatus.AWAITING_APPROVAL:
            return
    pytest.fail(f"stuck at {state['status']}")


async def test_the_approver_sees_the_evidence_and_the_result(client: AsyncClient) -> None:
    await save("INC-EVIDENCE")
    await finish("INC-EVIDENCE")
    shown = (await client.get(f"{URL}/INC-EVIDENCE", headers=VIEWER)).json()
    for source in ("log", "metrics", "change", "runbook"):
        assert shown[f"{source}_findings"], source
    assert "checkout-api" in shown["log_findings"][0]
    assert "checkout-api" in shown["change_findings"][0]
    assert len(shown["audit_trail"]) == 6

    approve = {"plan_id": shown["plan_id"]}
    resp = await client.patch(f"{URL}/INC-EVIDENCE/approve", json=approve)
    assert '"execution_result": {"action_taken"' in resp.text, "the stream shows it too"
    done = (await client.get(f"{URL}/INC-EVIDENCE")).json()
    assert done["status"] == IncidentStatus.RESOLVED
    assert done["execution_result"]["success"] is True


async def test_a_rollback_that_didnt_help_ends_with_a_person(
    client: AsyncClient, fake_backends: Any
) -> None:
    await save("INC-NO-HELP")
    await finish("INC-NO-HELP")
    fake_backends.metrics._rollback = None  # the service stays broken
    with patch("incident_commander.agents.resolver.tell_someone", AsyncMock()) as tell:
        tell.return_value = True
        await client.patch(f"{URL}/INC-NO-HELP/approve", json={})
    done = (await client.get(f"{URL}/INC-NO-HELP")).json()

    assert done["status"] == IncidentStatus.ESCALATED
    reasons = [e["reason"] for e in done["audit_trail"] if e.get("event") == "escalated"]
    assert len(reasons) == 1 and "isn't confirmed" in reasons[0]
    assert tell.call_count == fake_backends.rollback.rollback_to_previous.call_count == 1


async def test_approving_a_plan_that_changed_since_is_refused(client: AsyncClient) -> None:
    await save("INC-CHANGED")
    await finish("INC-CHANGED")
    url = f"{URL}/INC-CHANGED"
    read = (await client.get(url)).json()["plan_id"]
    edit = await client.patch(f"{url}/edit-plan", json={"updates": {"service": "payments-svc"}})

    assert (await client.patch(f"{url}/approve", json={"plan_id": read})).status_code == 409
    assert (await client.get(url)).json()["plan_id"] == edit.json()["plan_id"] != read
    now = {"plan_id": edit.json()["plan_id"]}
    assert (await client.patch(f"{url}/approve", json=now)).status_code == 200


async def test_a_run_that_fails_goes_to_a_person() -> None:
    await save("INC-FAILS")
    with patch.object(graph, "astream", side_effect=ConnectionError):
        last = await finish("INC-FAILS")
    assert last["status"] == IncidentStatus.ESCALATED
    assert "ConnectionError" in last["audit_trail"][-1]["reason"]


async def test_a_run_that_hangs_after_approval_warns_about_the_rollback(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await save("INC-HANGS")
    await finish("INC-HANGS")
    monkeypatch.setenv("RUN_TIMEOUT_SECONDS", "0.05")
    get_settings.cache_clear()

    async def hang(*_: Any, **__: Any) -> AsyncIterator[None]:
        await asyncio.sleep(10)
        yield

    with patch.object(graph, "astream", hang):
        await client.patch(f"{URL}/INC-HANGS/approve", json={})
    state = await incidents._get_state("INC-HANGS")
    assert state["status"] == IncidentStatus.ESCALATED
    assert "may have run" in state["audit_trail"][-1]["reason"]
    assert (await client.patch(f"{URL}/INC-HANGS/approve", json={})).status_code == 409


async def test_an_incident_being_worked_on_cannot_be_closed(client: AsyncClient) -> None:
    """The run would carry on and overwrite "closed"."""
    await save("INC-BUSY")
    assert (await client.delete(f"{URL}/INC-BUSY")).status_code == 409
    await finish("INC-BUSY")
    assert (await client.delete(f"{URL}/INC-BUSY")).status_code == 200


async def test_only_a_run_that_went_quiet_is_handed_over() -> None:
    await save("INC-QUIET")
    now = datetime.now(tz=UTC)
    assert await incidents._hand_over("INC-QUIET", "Stopped.", now - timedelta(minutes=5)) is None
    state = await incidents._hand_over("INC-QUIET", "Stopped.", now + timedelta(minutes=5))
    assert state and state["status"] == IncidentStatus.ESCALATED
    assert await incidents._hand_over("INC-QUIET", "Stopped.") is None, "once is enough"


@pytest.mark.skipif("TEST_DATABASE_URL" not in os.environ, reason="needs a Postgres")
async def test_postgres_finds_the_incidents_a_dead_server_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CHECKPOINT_BACKEND", "postgres")
    monkeypatch.setenv("DATABASE_URL", os.environ["TEST_DATABASE_URL"])
    monkeypatch.setenv("RUN_TIMEOUT_SECONDS", "0.001")
    get_settings.cache_clear()
    left, waiting, fresh = (f"{name}-{uuid.uuid4().hex}" for name in ("LEFT", "WAITING", "FRESH"))
    async with get_async_checkpointer() as checkpointer:
        with patch.object(incidents, "graph", build_graph(checkpointer=checkpointer)) as durable:
            for incident_id in (left, waiting, fresh):
                state = {"incident_id": incident_id, "status": IncidentStatus.INVESTIGATING}
                if incident_id == waiting:
                    state["status"] = IncidentStatus.AWAITING_APPROVAL
                config = {"configurable": {"thread_id": incident_id}}
                await durable.aupdate_state(config, state, as_node="supervisor")
            async with await psycopg.AsyncConnection.connect(
                os.environ["TEST_DATABASE_URL"]
            ) as db:
                await db.execute(
                    "UPDATE checkpoints SET checkpoint = jsonb_set(checkpoint, '{ts}', %s)"
                    " WHERE thread_id = ANY(%s)",
                    (Jsonb("2026-01-01T00:00:00+00:00"), [left, waiting]),
                )
            await incidents.escalate_stalled()
            states = [(await incidents._get_state(i))["status"] for i in (left, waiting, fresh)]
    assert states == [
        IncidentStatus.ESCALATED,
        IncidentStatus.AWAITING_APPROVAL,
        IncidentStatus.INVESTIGATING,
    ]
