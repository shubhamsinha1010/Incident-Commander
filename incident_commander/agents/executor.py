"""Executor node — async, structured output, records to long-term memory."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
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
from incident_commander.services.backends import get_backends
from incident_commander.services.llm_factory import get_llm
from incident_commander.services.memory_store import (
    IncidentMemoryEntry,
    record_incident_resolution,
)
from incident_commander.tools.langchain_tools import (
    ROLLBACK_SUCCESS,
    rollback_to_previous_version,
    rollback_to_version,
)

logger = get_logger(__name__)


def _pinned(
    tool: BaseTool, approved: dict[str, str], ran: dict[str, str]
) -> RunnableLambda[Any, str]:
    """Run the tool with the approved values, whatever the model asks for, and only once.

    ``ran`` keeps what the tool said. That, and never the model's own account, is the result.
    """

    def run(args: dict[str, Any]) -> str:
        args = {**args, **approved}
        tool.get_input_schema()(**args)  # a missing value is the model's slip, not an attempt
        if ran:
            return "Already done. One approval is one rollback."
        ran[tool.name] = ""  # noted before the call, so a crash inside it can't lead to a second
        ran[tool.name] = str(tool.invoke(args))
        return ran[tool.name]

    return RunnableLambda(run)


async def _roll_back(
    state: dict[str, Any], approved_action: dict[str, Any], incident_id: str
) -> dict[str, str]:
    """Let the model make the approved call. Returns {tool: what it said}, or {} if none ran.

    It gets one tool, so it can't choose between "previous" and a version of its own.
    """
    pinned = {"service": str(approved_action.get("service")), "task_id": incident_id}
    tool = rollback_to_previous_version
    if version := approved_action.get("version"):
        pinned["version"] = version
        tool = rollback_to_version
    ran: dict[str, str] = {}
    try:
        await run_tool_loop(
            llm=get_llm().bind_tools([tool]),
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
            tool_map={tool.name: _pinned(tool, pinned, ran)},
            max_rounds=3,
        )
    except Exception as exc:
        # The model can fail after the rollback. What the tool said still stands.
        logger.error("executor.model_failed", incident=incident_id, error=str(exc))
    return ran


async def _recovery(service: str) -> tuple[bool, str]:
    """Ask the metrics, not the rollback tool, whether the service is healthy again."""
    settings = get_settings()
    seen = "The metrics couldn't be read."
    for attempt in range(settings.recovery_checks):
        if attempt:
            await asyncio.sleep(settings.recovery_wait_seconds)
        try:
            # One minute only: a longer window would still count the errors from before.
            m = await asyncio.to_thread(get_backends().metrics.query_service, service, 1)
        except Exception as exc:
            logger.warning("executor.recovery_check_failed", service=service, error=str(exc))
            continue
        seen = f"The error rate is now {m.error_rate_pct}%."
        if not m.request_rate_rps:  # no traffic means no errors, but not a healthy service
            seen = "The service is getting no traffic."
        elif m.error_rate_pct <= settings.recovery_max_error_rate_pct and not m.anomalies:
            return True, seen
    return False, seen


async def _execute(
    state: dict[str, Any], approved_action: dict[str, Any], incident_id: str
) -> ExecutorOutput:
    """Do the approved action and report what really happened."""

    def result(taken: str, summary: str, tool: str = "", success: bool = False) -> ExecutorOutput:
        return ExecutorOutput(
            action_taken=taken,
            tool_called=tool,
            success=success,
            result_summary=summary,
            next_step="resolve" if success else "escalate",
        )

    action_type = approved_action.get("action_type")
    service = str(approved_action.get("service"))
    if action_type != "rollback":
        # Don't ask the model: with no tool to call it could still claim success.
        why = "it isn't a fix" if action_type in SAFE_ACTIONS else "no tool exists"
        return result(
            "Nothing was changed", f"Can't run '{action_type}': {why}. A person has to take over."
        )
    if not get_settings().rollback_enabled:
        return result(
            "Nothing was changed", "Rollbacks are switched off. A person has to take over."
        )

    ran = await _roll_back(state, approved_action, incident_id)
    if not ran:
        return result("Nothing was changed", "The rollback was never started.")
    tool, said = next(iter(ran.items()))
    if not said:
        return result(
            f"Tried to roll back {service}",
            "The rollback tool failed part-way. Check which version is running first.",
            tool,
        )
    if not said.startswith(ROLLBACK_SUCCESS):
        return result(f"Tried to roll back {service}", said, tool)

    healthy, seen = await _recovery(service)
    verdict = "The service has recovered." if healthy else "Recovery isn't confirmed."
    what = said.splitlines()[0].removeprefix(f"{ROLLBACK_SUCCESS}: ")
    summary = f"{what} {verdict} {seen}"
    return result(f"Rolled back {service}", summary, tool, healthy)


def _minutes_since_start(state: dict[str, Any]) -> int:
    trail = state.get("audit_trail")
    if not trail:
        return 0
    started = datetime.fromisoformat(trail[0]["timestamp"])
    return round((datetime.now(tz=timezone.utc) - started).total_seconds() / 60)


async def executor_node(state: dict[str, Any]) -> dict[str, Any]:
    """Execute the approved action and record the outcome to long-term memory.

    The model never holds more power than the approval gives it: rollback tools exist only for
    a rollback that a named person approved, and only for the service they approved. It can't
    decide that the fix worked either: that takes a finished rollback and healthy metrics.
    """
    approved_action = state.get("approved_action")
    incident_id = state.get("incident_id", "unknown")

    if not approved_action:
        raise ApprovalRequiredError("execute", incident_id)

    action_type = str(approved_action.get("action_type"))
    risky = action_type not in SAFE_ACTIONS
    if risky and not state.get("approved_by"):
        raise ApprovalRequiredError(action_type, incident_id)

    logger.info(
        "executor.start",
        incident=incident_id,
        action=approved_action.get("action_type"),
        service=approved_action.get("service"),
    )

    output = await _execute(state, approved_action, incident_id)

    # Only confirmed fixes are worth remembering. Anything else would mislead the next plan.
    remembered = output.success and await record_incident_resolution(
        IncidentMemoryEntry(
            incident_id=incident_id,
            service=approved_action.get("service", "unknown"),
            diagnosis=state.get("diagnosis", ""),
            action_taken=output.action_taken,
            resolved=True,
            resolution_minutes=_minutes_since_start(state),
        )
    )

    return {
        "execution_result": output.model_dump(),
        # On failure it stays unfinished until the escalate node has told someone. If the
        # server dies in between, the incident is still found.
        "status": (
            IncidentStatus.RESOLVED if output.success else IncidentStatus.REMEDIATING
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
                "result": output.result_summary,
                "recorded_to_memory": remembered,
            }
        ],
    }
