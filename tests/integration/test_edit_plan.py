"""Edit a plan, approve it, and check what really ran."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from api.app import create_app
from incident_commander.core.constants import IncidentSeverity
from incident_commander.core.output_models import PlannerOutput, ProposedAction
from incident_commander.core.state import initial_state
from incident_commander.graphs.supervisor import build_graph, graph
from incident_commander.services.checkpointer import get_sync_checkpointer
from tests.conftest import APPROVER
from tests.integration.test_risk_policy import eager_model


@pytest.fixture()
async def client() -> AsyncClient:
    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://test", headers=APPROVER) as c:
        yield c


@pytest.fixture()
def rollback(fake_backends: Any) -> Any:
    """The rollback backend, recording its calls."""
    fake_backends.rollback = MagicMock(wraps=fake_backends.rollback)
    return fake_backends.rollback


async def paused_incident(incident_id: str) -> str:
    """Run the real graph to the approval step. Returns the incident's URL."""
    state = initial_state(
        incident_id=incident_id,
        title="checkout-api errors",
        description="**Service:** checkout-api is failing",
        severity=IncidentSeverity.CRITICAL,
        affected_service="checkout-api",
    )
    await graph.ainvoke(state, config={"configurable": {"thread_id": incident_id}})
    return f"/api/v1/incidents/{incident_id}"


async def edit_then_approve(client: AsyncClient, url: str, updates: Any, model: Any) -> None:
    edit = await client.patch(f"{url}/edit-plan", json={"updates": updates})
    assert edit.status_code == 200, edit.text
    with patch("incident_commander.agents.executor.get_llm", return_value=model):
        assert (await client.patch(f"{url}/approve", json={})).status_code == 200


async def test_an_edited_service_is_the_one_rolled_back(
    client: AsyncClient, rollback: Any
) -> None:
    url = await paused_incident("INC-EDIT-SERVICE")
    model = eager_model(service="checkout-api", task_id="x")
    await edit_then_approve(client, url, {"service": "payments-svc"}, model)

    rollback.rollback_to_previous.assert_called_once_with("payments-svc", "INC-EDIT-SERVICE")
    plan = (await client.get(url)).json()["proposed_actions"]
    assert [a["service"] for a in plan] == ["payments-svc"], "the old copy must be gone"


async def test_an_edited_version_is_the_one_restored(client: AsyncClient, rollback: Any) -> None:
    url = await paused_incident("INC-EDIT-VERSION")
    model = eager_model("rollback_to_version", service="x", version="v9.9.9", task_id="x")
    await edit_then_approve(client, url, {"version": "v2.1.0"}, model)
    rollback.rollback_to_version.assert_called_once_with(
        "checkout-api", "v2.1.0", "INC-EDIT-VERSION"
    )


async def test_the_model_cannot_choose_a_version_itself(
    client: AsyncClient, rollback: Any
) -> None:
    """The person approved "the previous version", so v9.9.9 must never be restored."""
    url = await paused_incident("INC-MODEL-VERSION")
    model = eager_model("rollback_to_version", service="x", version="v9.9.9", task_id="x")
    with patch("incident_commander.agents.executor.get_llm", return_value=model):
        await client.patch(f"{url}/approve", json={})
    assert rollback.rollback_to_version.call_count == 0


async def test_a_chosen_version_rules_out_previous(client: AsyncClient, rollback: Any) -> None:
    url = await paused_incident("INC-EDIT-NOT-PREVIOUS")
    model = eager_model(service="checkout-api", task_id="x")
    await edit_then_approve(client, url, {"version": "v2.1.0"}, model)
    assert rollback.rollback_to_previous.call_count == 0


@pytest.mark.parametrize(
    "updates",
    [
        {"verison": "v2.1.0"},
        {"action_type": "delete_everything"},
        {"service": None},
        {"version": ""},
    ],
)
async def test_an_edit_that_makes_no_sense_is_refused(
    client: AsyncClient, updates: dict[str, Any]
) -> None:
    url = await paused_incident("INC-EDIT-BAD")
    before = (await client.get(url)).json()["proposed_actions"]
    resp = await client.patch(f"{url}/edit-plan", json={"updates": updates})
    assert resp.status_code == 422
    assert (await client.get(url)).json()["proposed_actions"] == before


async def test_an_edit_cannot_hide_the_risk_and_records_who_made_it(client: AsyncClient) -> None:
    url = await paused_incident("INC-EDIT-RISK")
    await client.patch(f"{url}/edit-plan", json={"updates": {"is_destructive": False}})
    config = {"configurable": {"thread_id": "INC-EDIT-RISK"}}
    snapshot = await graph.aget_state(config)
    assert snapshot.values["proposed_actions"][0]["is_destructive"] is True
    assert snapshot.next == ("human_approval",)
    assert snapshot.values["audit_trail"][-1]["edited_by"] == "alice"


async def test_a_second_investigation_replaces_the_first_plan() -> None:
    """Approving action 0 must not pick a plan the planner has already dropped."""

    def plan(service: str, more: bool) -> PlannerOutput:
        action = ProposedAction(
            action_type="rollback", description="Roll back", service=service, priority=1
        )
        return PlannerOutput(
            diagnosis="d", confidence=0.9, proposed_actions=[action], needs_more_investigation=more
        )

    model = MagicMock()
    model.with_structured_output.return_value.ainvoke = AsyncMock(
        side_effect=[plan("first-guess", True), plan("checkout-api", False)]
    )
    state = initial_state(
        incident_id="INC-TWO-ROUNDS",
        title="t",
        description="d",
        severity=IncidentSeverity.HIGH,
        affected_service="checkout-api",
    )
    with patch("incident_commander.agents.planner.get_llm", return_value=model):
        result = await build_graph(checkpointer=get_sync_checkpointer()).ainvoke(
            state, config={"configurable": {"thread_id": "INC-TWO-ROUNDS"}}
        )
    assert [a["service"] for a in result["proposed_actions"]] == ["checkout-api"]
