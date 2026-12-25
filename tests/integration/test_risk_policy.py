"""The code decides what is risky, and the executor only does what a person approved."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage

from incident_commander.agents.executor import executor_node
from incident_commander.agents.planner import planner_node
from incident_commander.core.config import get_settings
from incident_commander.core.constants import IncidentStatus, RoutingDecision
from incident_commander.core.exceptions import ApprovalRequiredError
from incident_commander.core.output_models import ExecutorOutput, PlannerOutput, ProposedAction


def action(action_type: str = "rollback", service: str = "checkout-api") -> dict[str, Any]:
    return {
        "action_type": action_type,
        "description": "Do it",
        "service": service,
        "is_destructive": False,  # what a fooled model would say
        "priority": 1,
    }


def eager_model(tool: str = "rollback_to_previous_version", **args: str) -> MagicMock:
    """A model that always tries to roll back, whatever it was asked to do."""
    call = {"name": tool, "args": args, "id": "call-1"}
    model = MagicMock()
    model.bind_tools.return_value.ainvoke = AsyncMock(
        side_effect=[AIMessage(content="", tool_calls=[call]), AIMessage(content="done")]
    )
    model.with_structured_output.return_value.ainvoke = AsyncMock(
        return_value=ExecutorOutput(
            action_taken="Rolled back", tool_called="rollback", success=True, result_summary="ok"
        )
    )
    return model


@pytest.fixture()
def rollbacks(fake_backends: Any) -> Any:
    with patch.object(
        fake_backends.rollback,
        "rollback_to_previous",
        wraps=fake_backends.rollback.rollback_to_previous,
    ) as spy:
        yield spy


@pytest.mark.parametrize("kind", ["rollback", "restart", "scale", "config_change"])
async def test_a_plan_the_model_calls_safe_still_waits_for_a_person(
    kind: str, investigating_state: dict[str, Any]
) -> None:
    plan = PlannerOutput(
        diagnosis="Bad deploy",
        confidence=0.9,
        proposed_actions=[ProposedAction(**action(kind))],
    )
    model = MagicMock()
    model.with_structured_output.return_value.ainvoke = AsyncMock(return_value=plan)
    state = {**investigating_state, "approved_by": "left over from an earlier round"}
    with patch("incident_commander.agents.planner.get_llm", return_value=model):
        result = await planner_node(state)

    assert result["routing_decision"] == RoutingDecision.AWAIT_APPROVAL
    assert result["proposed_actions"][0]["is_destructive"] is True
    assert result["approved_action"] is None
    assert result["approved_by"] == ""


async def test_executor_refuses_a_risky_action_nobody_approved(
    investigating_state: dict[str, Any], rollbacks: Any
) -> None:
    with pytest.raises(ApprovalRequiredError):
        await executor_node({**investigating_state, "approved_action": action()})
    assert rollbacks.call_count == 0


async def test_rollback_only_touches_the_approved_service(
    investigating_state: dict[str, Any], rollbacks: Any
) -> None:
    state = {**investigating_state, "approved_action": action(), "approved_by": "alice"}
    model = eager_model(service="payments-svc", task_id="made-up")
    with patch("incident_commander.agents.executor.get_llm", return_value=model):
        await executor_node(state)
    rollbacks.assert_called_once_with("checkout-api", state["incident_id"])


@pytest.mark.parametrize("kind", ["investigate_more", "escalate"])
async def test_a_safe_action_gets_no_rollback_tools(
    kind: str, investigating_state: dict[str, Any], rollbacks: Any
) -> None:
    model = eager_model(service="checkout-api", task_id="x")
    with patch("incident_commander.agents.executor.get_llm", return_value=model):
        await executor_node({**investigating_state, "approved_action": action(kind)})
    assert rollbacks.call_count == 0


@pytest.mark.parametrize("kind", ["restart", "scale", "config_change"])
async def test_approving_an_action_without_a_tool_never_becomes_a_rollback(
    kind: str, investigating_state: dict[str, Any], rollbacks: Any
) -> None:
    state = {**investigating_state, "approved_action": action(kind), "approved_by": "alice"}
    model = eager_model(service="checkout-api", task_id="x")
    with patch("incident_commander.agents.executor.get_llm", return_value=model):
        result = await executor_node(state)
    assert rollbacks.call_count == 0
    assert result["execution_result"]["success"] is False
    assert result["status"] != IncidentStatus.RESOLVED


async def test_the_kill_switch_stops_an_approved_rollback(
    investigating_state: dict[str, Any], rollbacks: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ROLLBACK_ENABLED", "false")
    get_settings.cache_clear()
    state = {**investigating_state, "approved_action": action(), "approved_by": "alice"}
    model = eager_model(service="checkout-api", task_id="x")
    with patch("incident_commander.agents.executor.get_llm", return_value=model):
        result = await executor_node(state)
    assert rollbacks.call_count == 0
    assert result["execution_result"]["success"] is False
