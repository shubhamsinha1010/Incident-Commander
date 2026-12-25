"""Incident Commander API routes — async throughout, SSE streaming.

Endpoints:
  POST   /incidents                     — create & stream investigation (SSE)
  GET    /incidents/{id}                — current incident state
  PATCH  /incidents/{id}/approve        — HITL approve + resume (SSE)
  GET    /incidents/{id}/history        — time-travel: every checkpoint step
  GET    /incidents/{id}/stream/tokens  — token-level streaming (messages mode)
  DELETE /incidents/{id}               — close an incident
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Any
from weakref import WeakValueDictionary

import psycopg
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import ValidationError
from sse_starlette.sse import EventSourceResponse

from api.runtime import get_runtime_graph
from api.schemas.incident import (
    ApproveActionRequest,
    CreateIncidentRequest,
    IncidentStatusResponse,
)
from api.schemas.webhook import EditedAction, EditPlanRequest
from api.security import approver, current_user
from incident_commander.core.config import ApiUser, get_settings
from incident_commander.core.constants import IncidentStatus
from incident_commander.core.exceptions import IncidentNotFoundError
from incident_commander.core.logging import get_logger
from incident_commander.core.state import initial_state
from incident_commander.graphs.supervisor import graph
from incident_commander.services.tracing import get_langsmith_run_url, thread_config

router = APIRouter(
    prefix="/incidents", tags=["incidents"], dependencies=[Depends(current_user)]
)
logger = get_logger(__name__)

Approver = Annotated[ApiUser, Depends(approver)]

_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


# --------------------------------------------------------------------------- #
#  Helpers
# --------------------------------------------------------------------------- #

def _graph() -> Any:
    """Resolve the graph per request.

    Returns the Postgres-backed graph registered by the lifespan when durable
    persistence is enabled, otherwise the module-level in-memory graph.
    """
    return get_runtime_graph() or graph


def _config(incident_id: str) -> dict[str, Any]:
    settings = get_settings()
    config = {
        "configurable": {"thread_id": incident_id},
        "recursion_limit": settings.max_investigation_cycles * 12,
    }
    # Tag the run so LangSmith groups every step of an incident under one thread.
    config.update(thread_config(incident_id))
    return config


@asynccontextmanager
async def incident_lock(incident_id: str) -> AsyncGenerator[None, None]:
    """One lock per incident. Hold it from reading the state until the change is saved.

    Without it, two people approving at the same moment would both see "waiting" and the
    action would run twice. The first lock covers this process. With Postgres, an advisory
    lock covers the other replicas too, and is released if this one dies.
    """
    async with _locks.setdefault(incident_id, asyncio.Lock()):
        settings = get_settings()
        if not settings.postgres_enabled:
            yield
            return
        async with await psycopg.AsyncConnection.connect(settings.database_url) as conn:
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (incident_id,)
            )
            yield


def _require_waiting(state: dict[str, Any]) -> None:
    """Approving a finished incident would run its action a second time."""
    if state.get("status") != IncidentStatus.AWAITING_APPROVAL:
        raise HTTPException(
            409, f"This incident is '{state.get('status')}', not waiting for approval."
        )


async def _get_state(incident_id: str) -> dict[str, Any]:
    # Always use the async state API. AsyncPostgresSaver raises InvalidStateError
    # on synchronous get_state/update_state/get_state_history from the event
    # loop, so the sync variants only ever work with MemorySaver.
    snapshot = await _graph().aget_state(_config(incident_id))
    if snapshot is None or not snapshot.values:
        raise IncidentNotFoundError(incident_id)
    return snapshot.values


async def _state_event_stream(
    incident_id: str,
    input_state: dict[str, Any] | None,
) -> AsyncGenerator[dict[str, Any], None]:
    """Yield SSE state-update events from the graph."""
    config = _config(incident_id)
    async for event in _graph().astream(input_state, config=config, stream_mode="values"):
        yield {
            "event": "state_update",
            "data": json.dumps({
                "incident_id": incident_id,
                "status": event.get("status"),
                "routing_decision": event.get("routing_decision"),
                "diagnosis": event.get("diagnosis", ""),
                "confidence": event.get("confidence", 0.0),
                "proposed_actions": event.get("proposed_actions", []),
                "investigation_cycles": event.get("investigation_cycles", 0),
            }),
        }
    yield {"event": "done", "data": json.dumps({"incident_id": incident_id})}


async def _token_stream(
    incident_id: str,
    input_state: dict[str, Any] | None,
) -> AsyncGenerator[dict[str, Any], None]:
    """Yield token-level SSE events using LangGraph messages stream mode.

    This lets a frontend show the planner's diagnosis forming word-by-word,
    exactly like ChatGPT streaming — not just state snapshots.
    """
    config = _config(incident_id)
    async for event_type, event_data in _graph().astream(
        input_state, config=config, stream_mode="messages"
    ):
        if event_type == "messages":
            for msg, meta in event_data:
                content = getattr(msg, "content", "")
                if content:
                    yield {
                        "event": "token",
                        "data": json.dumps({
                            "incident_id": incident_id,
                            "node": meta.get("langgraph_node", ""),
                            "content": content,
                        }),
                    }
    yield {"event": "done", "data": json.dumps({"incident_id": incident_id})}


# --------------------------------------------------------------------------- #
#  Routes
# --------------------------------------------------------------------------- #

@router.post("", status_code=status.HTTP_202_ACCEPTED)
async def create_incident(body: CreateIncidentRequest) -> EventSourceResponse:
    """Start an incident investigation. Streams state updates as SSE."""
    incident_id = str(uuid.uuid4())
    logger.info("incident.created", incident_id=incident_id, title=body.title)

    state = initial_state(
        incident_id=incident_id,
        title=body.title,
        description=body.description,
        severity=body.severity,
        affected_service=body.affected_service,
        alert_source=body.alert_source,
    )
    return EventSourceResponse(
        _state_event_stream(incident_id, input_state=state),
        headers={"X-Incident-ID": incident_id},
    )


@router.get("/{incident_id}", response_model=IncidentStatusResponse)
async def get_incident(incident_id: str) -> IncidentStatusResponse:
    """Retrieve the current state of an incident."""
    try:
        state = await _get_state(incident_id)
    except IncidentNotFoundError:
        raise HTTPException(status_code=404, detail=f"Incident '{incident_id}' not found.")

    return IncidentStatusResponse(
        incident_id=incident_id,
        status=state.get("status", IncidentStatus.OPEN),
        awaiting_approval=state.get("status") == IncidentStatus.AWAITING_APPROVAL,
        proposed_actions=state.get("proposed_actions", []),
        diagnosis=state.get("diagnosis", ""),
        confidence=state.get("confidence", 0.0),
        approved_by=state.get("approved_by", ""),
    )


@router.patch("/{incident_id}/approve", status_code=status.HTTP_202_ACCEPTED)
async def approve_action(
    incident_id: str, body: ApproveActionRequest, user: Approver
) -> EventSourceResponse:
    """Submit human approval for a proposed action and resume execution.

    HITL resume pattern:
      1. Checks that the incident is waiting and the action index exists.
      2. Injects approved_action into the checkpoint via update_state().
      3. Re-invokes the graph (input=None) — resumes from the checkpoint.
      4. Streams state updates as SSE until the graph terminates.
    """
    async with incident_lock(incident_id):
        try:
            state = await _get_state(incident_id)
        except IncidentNotFoundError:
            raise HTTPException(status_code=404, detail=f"Incident '{incident_id}' not found.")
        _require_waiting(state)

        proposed_actions = state.get("proposed_actions", [])
        if body.action_index >= len(proposed_actions):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"action_index {body.action_index} out of range. "
                    f"{len(proposed_actions)} actions available (0-indexed)."
                ),
            )

        approved_action = proposed_actions[body.action_index]
        config = _config(incident_id)

        logger.info(
            "incident.approved",
            incident_id=incident_id,
            action=approved_action.get("action_type"),
            approved_by=user.name,
            notes=body.notes,
        )

        # as_node is explicit because node inference is ambiguous whenever several
        # nodes wrote at the same version — which this graph does on every analyst
        # fan-out. Attributing the update to human_approval is also exactly right:
        # the human decision *is* that node's result, so the resume follows its
        # outgoing edge to the executor.
        await _graph().aupdate_state(
            config,
            {
                "approved_action": approved_action,
                "approval_notes": body.notes,
                "approved_by": user.name,
                "status": IncidentStatus.REMEDIATING,
                "audit_trail": [
                    {
                        "agent": "human",
                        "timestamp": datetime.now(tz=UTC).isoformat(),
                        "decision": "approved",
                        "action": approved_action.get("action_type"),
                        "approved_by": user.name,
                        "notes": body.notes,
                    }
                ],
            },
            as_node="human_approval",
        )

    return EventSourceResponse(
        _state_event_stream(incident_id, input_state=None),
    )


@router.get("/{incident_id}/history")
async def get_incident_history(incident_id: str) -> list[dict[str, Any]]:
    """Return the full time-travel history of an incident — every checkpoint.

    Each entry represents a superstep: which node ran, what state looked like
    after it, and when it happened. This directly demonstrates LangGraph's
    durable checkpointing — every step is persisted and inspectable.
    """
    config = _config(incident_id)
    history: list[dict[str, Any]] = []

    try:
        async for snapshot in _graph().aget_state_history(config):
            values = snapshot.values or {}
            # Early checkpoints exist before any node has appended to the audit
            # trail, so this list is routinely empty — never index it blindly.
            audit_trail = values.get("audit_trail") or []
            last_event = audit_trail[-1] if audit_trail else {}
            history.append({
                "node": snapshot.next[0] if snapshot.next else "END",
                "timestamp": last_event.get("timestamp", ""),
                "status": values.get("status", ""),
                "routing_decision": values.get("routing_decision", ""),
                "investigation_cycles": values.get("investigation_cycles", 0),
                "diagnosis": values.get("diagnosis", ""),
                "confidence": values.get("confidence", 0.0),
                "findings_count": (
                    len(values.get("log_findings", []))
                    + len(values.get("metrics_findings", []))
                    + len(values.get("change_findings", []))
                    + len(values.get("runbook_findings", []))
                ),
                "audit_events": len(audit_trail),
            })
    except Exception as exc:
        logger.error("incident.history_failed", incident_id=incident_id, error=str(exc))
        raise HTTPException(status_code=500, detail="Failed to read incident history.")

    if not history:
        raise HTTPException(status_code=404, detail=f"Incident '{incident_id}' not found.")

    # get_state_history yields newest first; present it oldest first and number
    # the steps in the same direction so step 0 is where the incident began.
    chronological = list(reversed(history))
    for index, entry in enumerate(chronological):
        entry["step"] = index
    return chronological


@router.get("/{incident_id}/stream/tokens")
async def stream_tokens(incident_id: str) -> EventSourceResponse:
    """Stream token-level output from an in-progress incident investigation.

    Unlike the state-snapshot stream, this yields individual tokens as the
    LLM produces them — enabling real-time word-by-word display in a frontend.
    Only useful while the graph is actively running.

    Streaming resumes the graph, so it is refused once a person or the executor is involved.
    Otherwise reading the stream could skip the pause or run an approved action again.
    """
    try:
        state = await _get_state(incident_id)
    except IncidentNotFoundError:
        raise HTTPException(status_code=404, detail=f"Incident '{incident_id}' not found.")
    if state.get("status") in (IncidentStatus.AWAITING_APPROVAL, IncidentStatus.REMEDIATING):
        raise HTTPException(409, f"This incident is '{state.get('status')}'.")
    return EventSourceResponse(
        _token_stream(incident_id, input_state=None),
    )


@router.patch("/{incident_id}/edit-plan", status_code=200)
async def edit_plan(
    incident_id: str, body: EditPlanRequest, user: Approver
) -> dict[str, Any]:
    """Modify a proposed action before approving it.

    This completes the full HITL contract:
      inspect state → edit plan (this endpoint) → approve → execute

    The engineer can change e.g. the target rollback version, or the service
    name, before approving. Uses graph.update_state() to patch the proposed
    actions list in the checkpoint.

    Example: change a generic 'rollback to previous' into
             'rollback to v2.1.0 specifically'.
    """
    async with incident_lock(incident_id):
        try:
            state = await _get_state(incident_id)
        except IncidentNotFoundError:
            raise HTTPException(status_code=404, detail=f"Incident '{incident_id}' not found.")
        _require_waiting(state)

        proposed_actions: list[dict[str, Any]] = list(state.get("proposed_actions", []))
        if body.action_index >= len(proposed_actions):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"action_index {body.action_index} out of range. "
                    f"{len(proposed_actions)} actions available (0-indexed)."
                ),
            )

        try:
            edited = EditedAction(**{**proposed_actions[body.action_index], **body.updates})
        except ValidationError as exc:
            problems = [f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()]
            raise HTTPException(422, "; ".join(problems)) from exc
        updated_action = edited.model_dump(exclude_none=True)
        proposed_actions[body.action_index] = updated_action

        config = _config(incident_id)
        # Attributed to the planner, not human_approval: the plan changed but nobody
        # has approved it yet. Re-running the planner's routing keeps a destructive
        # action parked at the approval gate instead of releasing it to the executor.
        await _graph().aupdate_state(
            config,
            {
                "proposed_actions": proposed_actions,
                "audit_trail": [
                    {
                        "agent": "human",
                        "timestamp": datetime.now(tz=UTC).isoformat(),
                        "decision": "edited the plan",
                        "action_index": body.action_index,
                        "updates": body.updates,
                        "edited_by": user.name,
                        "notes": body.notes,
                    }
                ],
            },
            as_node="planner",
        )

    logger.info(
        "incident.plan_edited",
        incident_id=incident_id,
        action_index=body.action_index,
        updates=body.updates,
        edited_by=user.name,
        notes=body.notes,
    )
    return {
        "incident_id": incident_id,
        "action_index": body.action_index,
        "updated_action": updated_action,
        "notes": body.notes,
    }


@router.get("/{incident_id}/trace")
async def get_trace_url(incident_id: str) -> dict[str, str | None]:
    """Return the LangSmith trace URL for an incident.

    Requires LANGCHAIN_TRACING_V2=true and LANGCHAIN_API_KEY to be set.
    Returns null for the url field when tracing is disabled.
    """
    url = get_langsmith_run_url(incident_id)
    return {
        "incident_id": incident_id,
        "trace_url": url,
        "tracing_enabled": str(url is not None).lower(),
    }


@router.delete("/{incident_id}", status_code=200)
async def close_incident(incident_id: str, user: Approver) -> dict[str, str]:
    """Close an incident without executing any action."""
    async with incident_lock(incident_id):
        try:
            await _get_state(incident_id)
        except IncidentNotFoundError:
            raise HTTPException(status_code=404, detail="Incident not found.")

        # Attributed to resolve, whose only edge is END: closing an incident ends the
        # workflow rather than leaving a node queued to run.
        await _graph().aupdate_state(
            _config(incident_id), {"status": IncidentStatus.CLOSED}, as_node="resolve"
        )
    logger.info("incident.closed", incident_id=incident_id, closed_by=user.name)
    return {"incident_id": incident_id, "status": IncidentStatus.CLOSED}
