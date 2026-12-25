"""Executor node — async, structured output, records to long-term memory."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage
from langchain_core.runnables import RunnableLambda
from langchain_core.tools import BaseTool

from incident_commander.agents.base import load_prompt, run_tool_loop
from incident_commander.core.config import get_settings
from incident_commander.core.constants import (
    SAFE_ACTIONS,
    AgentRole,
    IncidentStatus,
    RoutingDecision,
)
from incident_commander.core.exceptions import ApprovalRequiredError
from incident_commander.core.logging import get_logger
from incident_commander.core.output_models import ExecutorOutput
from incident_commander.services.llm_factory import get_llm
from incident_commander.services.memory_store import (
    IncidentMemoryEntry,
    record_incident_resolution,
)
from incident_commander.tools.langchain_tools import DESTRUCTIVE_TOOLS, rollback_to_version

logger = get_logger(__name__)


def _pinned(tool: BaseTool, approved: dict[str, str]) -> RunnableLambda[dict[str, Any], Any]:
    """Run the tool with the approved values, whatever values the model asks for."""
    return RunnableLambda(lambda args: tool.invoke({**args, **approved}))


async def _run_with_model(
    state: dict[str, Any], approved_action: dict[str, Any], incident_id: str, can_rollback: bool
) -> ExecutorOutput:
    messages: list[BaseMessage] = []
    if can_rollback:
        pinned = {"service": str(approved_action.get("service")), "task_id": incident_id}
        tools = DESTRUCTIVE_TOOLS
        if version := approved_action.get("version"):
            pinned["version"] = version
            tools = [rollback_to_version]  # "previous" may be a different version
        tool_map = {t.name: _pinned(t, pinned) for t in tools}
        tool_llm = get_llm().bind_tools(tools)

        messages = await run_tool_loop(
            llm=tool_llm,
            messages=[
                SystemMessage(content=load_prompt("executor")),
                HumanMessage(
                    content=(
                        f"Execute the approved action:\n\n"
                        f"**Action type:** {approved_action.get('action_type')}\n"
                        f"**Description:** {approved_action.get('description')}\n"
                        f"**Service:** {approved_action.get('service')}\n"
                        f"{f'**Version:** {version}' if version else ''}\n"
                        f"**Incident ID (use as task_id):** {incident_id}\n"
                        f"**Approval notes:** {state.get('approval_notes', 'None')}"
                    )
                ),
            ],
            tool_map=tool_map,
            max_rounds=3,
        )

    synthesis_llm = get_llm().with_structured_output(ExecutorOutput)
    tool_results = "\n".join(
        m.content for m in messages if hasattr(m, "tool_call_id")
    )
    output: ExecutorOutput = await synthesis_llm.ainvoke(
        [
            SystemMessage(content=load_prompt("executor")),
            HumanMessage(
                content=(
                    f"Summarise the execution result:\n\n"
                    f"Action: {approved_action.get('description')}\n"
                    f"Tool outputs:\n{tool_results or 'No tool outputs.'}"
                )
            ),
        ]
    )
    return output


async def executor_node(state: dict[str, Any]) -> dict[str, Any]:
    """Execute the approved action and record the outcome to long-term memory.

    The model never holds more power than the approval gives it: rollback tools exist only for
    a rollback that a named person approved, and only for the service they approved.
    """
    approved_action = state.get("approved_action")
    incident_id = state.get("incident_id", "unknown")

    if not approved_action:
        raise ApprovalRequiredError("execute", incident_id)

    action_type = str(approved_action.get("action_type"))
    risky = action_type not in SAFE_ACTIONS
    if risky and not state.get("approved_by"):
        raise ApprovalRequiredError(action_type, incident_id)
    can_rollback = action_type == "rollback" and get_settings().rollback_enabled

    logger.info(
        "executor.start",
        incident=incident_id,
        action=approved_action.get("action_type"),
        service=approved_action.get("service"),
    )

    if risky and not can_rollback:
        # Don't ask the model: with no tool to call it could still claim success.
        reason = "rollbacks are switched off" if action_type == "rollback" else "no tool exists"
        output = ExecutorOutput(
            action_taken="Nothing was changed",
            tool_called="",
            success=False,
            result_summary=f"Can't run '{action_type}': {reason}. A person has to do it.",
            next_step="escalate",
        )
    else:
        output = await _run_with_model(state, approved_action, incident_id, can_rollback)

    # Record outcome to long-term memory so future incidents benefit
    record_incident_resolution(
        IncidentMemoryEntry(
            incident_id=incident_id,
            service=approved_action.get("service", "unknown"),
            diagnosis=state.get("diagnosis", ""),
            action_taken=output.action_taken,
            resolved=output.success,
            resolution_minutes=0,  # could be computed from audit_trail timestamps
        )
    )

    return {
        "execution_result": output.model_dump(),
        "status": (
            IncidentStatus.RESOLVED if output.success else IncidentStatus.INVESTIGATING
        ),
        "routing_decision": (
            RoutingDecision.RESOLVE if output.success else RoutingDecision.ESCALATE
        ),
        "audit_trail": [
            {
                "agent": AgentRole.EXECUTOR,
                "timestamp": datetime.now(tz=timezone.utc).isoformat(),
                "action": action_type,
                "approved_by": state.get("approved_by", ""),
                "success": output.success,
                "recorded_to_memory": True,
            }
        ],
    }
