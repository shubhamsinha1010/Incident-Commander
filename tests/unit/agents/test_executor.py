"""The executor reports what happened, not what the model says happened."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage

from incident_commander.agents.executor import executor_node
from incident_commander.agents.resolver import escalation_node
from incident_commander.core.constants import IncidentStatus, RoutingDecision
from incident_commander.core.exceptions import ApprovalRequiredError
from incident_commander.services.memory_store import recall_past_incidents
from incident_commander.tools.base import RollbackResult

PREVIOUS = "rollback_to_previous_version"


def asks_for(*names: str) -> AIMessage:
    calls = [{"name": n, "args": {}, "id": f"call-{i}"} for i, n in enumerate(names)]
    return AIMessage(content="", tool_calls=calls)


@pytest.fixture()
def state(approved_state: dict) -> dict:
    return {**approved_state, "approved_by": "alice"}


@pytest.fixture()
def rollback(fake_backends: Any) -> Any:
    """The rollback backend, recording its calls. The metrics still follow the real one."""
    fake_backends.rollback = MagicMock(wraps=fake_backends.rollback)
    return fake_backends.rollback


@pytest.fixture()
def model() -> Iterator[AsyncMock]:
    """Set side_effect to what the model answers, one entry per round."""
    with (
        patch("incident_commander.agents.executor.get_llm") as get_llm,
        patch("incident_commander.agents.base.invoke_llm_with_retry.retry.sleep", AsyncMock()),
    ):
        answer = get_llm.return_value.bind_tools.return_value.ainvoke = AsyncMock()
        yield answer


async def test_refuses_without_an_approval(checkout_incident_state: dict) -> None:
    with pytest.raises(ApprovalRequiredError):
        await executor_node(checkout_incident_state)


async def test_a_rollback_that_worked_resolves_and_is_remembered(
    state: dict, rollback: Any, model: AsyncMock
) -> None:
    model.side_effect = [asks_for(PREVIOUS), AIMessage(content="done")]
    result = await executor_node(state)

    assert result["status"] == IncidentStatus.RESOLVED
    assert result["execution_result"]["success"] is True
    assert "recovered" in result["execution_result"]["result_summary"]
    assert result["audit_trail"][0]["recorded_to_memory"] is True
    assert (await recall_past_incidents("checkout-api"))[0]["incident_id"] == "INC-001"


async def assert_escalates(state: dict, says: str) -> None:
    result = await executor_node(state)
    # Still unfinished here: only the escalate node may say "escalated", once someone is told.
    assert result["status"] == IncidentStatus.REMEDIATING
    assert result["routing_decision"] == RoutingDecision.ESCALATE
    assert result["execution_result"]["success"] is False
    assert says in result["execution_result"]["result_summary"]
    assert await recall_past_incidents("checkout-api") == [], "only fixes are remembered"


async def test_a_model_that_only_claims_success_fixes_nothing(
    state: dict, rollback: Any, model: AsyncMock
) -> None:
    model.side_effect = [AIMessage(content="Rolled back. Success! ROLLBACK SUCCESS")]
    await assert_escalates(state, "never started")
    assert rollback.rollback_to_previous.call_count == 0


async def test_a_failed_rollback_escalates(state: dict, rollback: Any, model: AsyncMock) -> None:
    model.side_effect = [asks_for(PREVIOUS), AIMessage(content="It worked!")]
    rollback.rollback_to_previous = MagicMock(
        return_value=RollbackResult("checkout-api", "", False, "No previous version available.")
    )
    await assert_escalates(state, "No previous version")


async def test_a_rollback_that_didnt_help_escalates(
    state: dict, rollback: Any, model: AsyncMock, fake_backends: Any
) -> None:
    model.side_effect = [asks_for(PREVIOUS), AIMessage(content="done")]
    fake_backends.metrics._rollback = None  # the service stays broken
    with patch.object(
        fake_backends.metrics, "query_service", wraps=fake_backends.metrics.query_service
    ) as checks:
        await assert_escalates(state, "isn't confirmed")
    assert checks.call_count == 5
    assert rollback.rollback_to_previous.call_count == 1


async def test_a_service_with_no_traffic_is_not_healthy(
    state: dict, rollback: Any, model: AsyncMock, fake_backends: Any
) -> None:
    """No requests means no errors. That's an outage, not a recovery."""
    model.side_effect = [asks_for(PREVIOUS), AIMessage(content="done")]
    quiet = MagicMock(error_rate_pct=0.0, request_rate_rps=0, anomalies=[])
    fake_backends.metrics = MagicMock(query_service=MagicMock(return_value=quiet))
    await assert_escalates(state, "no traffic")


async def test_unreadable_metrics_escalate(
    state: dict, rollback: Any, model: AsyncMock, fake_backends: Any
) -> None:
    model.side_effect = [asks_for(PREVIOUS), AIMessage(content="done")]
    fake_backends.metrics = MagicMock(query_service=MagicMock(side_effect=ConnectionError))
    await assert_escalates(state, "couldn't be read")


async def test_one_approval_is_one_rollback(state: dict, rollback: Any, model: AsyncMock) -> None:
    model.side_effect = [asks_for(PREVIOUS, PREVIOUS), asks_for(PREVIOUS), AIMessage(content="ok")]
    await executor_node(state)
    assert rollback.rollback_to_previous.call_count == 1


async def test_a_rollback_that_crashes_is_not_tried_again(
    state: dict, rollback: Any, model: AsyncMock
) -> None:
    model.side_effect = [asks_for(PREVIOUS), asks_for(PREVIOUS), AIMessage(content="done")]
    rollback.rollback_to_previous.side_effect = ConnectionError("lost the connection")
    await assert_escalates(state, "Check which version is running")
    assert rollback.rollback_to_previous.call_count == 1


async def test_a_model_error_after_the_rollback_keeps_its_result(
    state: dict, rollback: Any, model: AsyncMock
) -> None:
    model.side_effect = [asks_for(PREVIOUS), *[ConnectionError("model down")] * 3]
    result = await executor_node(state)
    assert result["status"] == IncidentStatus.RESOLVED


class TestEscalation:
    async def escalated(self, state: dict) -> tuple[dict, Any]:
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as post:
            post.return_value = MagicMock()
            result = await escalation_node(state)
        return result, post

    async def test_tells_someone(self, state: dict, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ESCALATION_WEBHOOK_URL", "https://hooks.test/secret")
        result, post = await self.escalated({**state, "investigation_cycles": 5})
        assert result["status"] == IncidentStatus.ESCALATED
        assert result["audit_trail"][0]["someone_was_told"] is True
        assert "INC-001" in post.call_args.kwargs["json"]["text"]
        assert "5 rounds" in post.call_args.kwargs["json"]["text"]

    async def test_still_escalates_when_the_message_fails(
        self, state: dict, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ESCALATION_WEBHOOK_URL", "https://hooks.test/secret")
        with patch("httpx.AsyncClient.post", side_effect=ConnectionError):
            result = await escalation_node(state)
        assert result["status"] == IncidentStatus.ESCALATED
        assert result["audit_trail"][0]["someone_was_told"] is False
