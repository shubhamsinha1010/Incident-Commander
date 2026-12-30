"""Resolver and escalation nodes — async."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from incident_commander.core.config import get_settings
from incident_commander.core.constants import AgentRole, IncidentStatus
from incident_commander.core.logging import get_logger
from incident_commander.services.notify import tell_someone

logger = get_logger(__name__)


async def resolver_node(state: dict[str, Any]) -> dict[str, Any]:
    """Mark the incident resolved and write a final summary."""
    incident_id = state.get("incident_id", "unknown")
    logger.info("resolver.resolving", incident=incident_id)

    execution = state.get("execution_result") or {}
    diagnosis = state.get("diagnosis", "See investigation findings.")

    summary = (
        f"Incident '{state.get('title', '')}' resolved.\n"
        f"Root cause: {diagnosis}\n"
        f"Action taken: {execution.get('action_taken', 'N/A')}\n"
        f"Result: {execution.get('result_summary', 'N/A')}"
    )

    return {
        "status": IncidentStatus.RESOLVED,
        "audit_trail": [
            {
                "agent": AgentRole.SUPERVISOR,
                "event": "resolved",
                "timestamp": datetime.now(tz=timezone.utc).isoformat(),
                "summary": summary,
            }
        ],
    }


async def escalate(state: dict[str, Any], reason: str) -> dict[str, Any]:
    """Hand the incident to a person: say why, and tell someone."""
    incident_id = state.get("incident_id", "unknown")
    logger.warning("escalation.triggered", incident=incident_id, reason=reason)
    return {
        "status": IncidentStatus.ESCALATED,
        "audit_trail": [
            {
                "agent": AgentRole.SUPERVISOR,
                "event": "escalated",
                "timestamp": datetime.now(tz=timezone.utc).isoformat(),
                "reason": reason,
                "someone_was_told": await tell_someone(incident_id, state.get("title", ""), reason),
            }
        ],
    }


async def escalation_node(state: dict[str, Any]) -> dict[str, Any]:
    """Escalate because the plan or the fix didn't work out."""
    if execution := state.get("execution_result"):
        return await escalate(state, execution["result_summary"])
    rounds = state.get("investigation_cycles", 0)
    if rounds >= get_settings().max_investigation_cycles:
        return await escalate(state, f"No clear answer after {rounds} rounds of investigation.")
    return await escalate(state, "The plan has nothing that can be run from here.")
