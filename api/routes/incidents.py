"""Incident Commander API routes — async throughout, SSE streaming.

Endpoints:
  POST   /incidents                     — create & stream investigation (SSE)
  GET    /incidents/{id}                — current state, with the evidence behind the plan
  PATCH  /incidents/{id}/approve        — HITL approve + resume (SSE)
  GET    /incidents/{id}/history        — time-travel: every checkpoint step
  DELETE /incidents/{id}               — close an incident
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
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
from incident_commander.agents.base import FINDINGS
from incident_commander.agents.resolver import escalate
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

# Statuses that mean a run is working on it. Every other one is waiting or finished.
IN_PROGRESS = (IncidentStatus.OPEN, IncidentStatus.INVESTIGATING, IncidentStatus.REMEDIATING)

_runs: set[asyncio.Task[None]] = set()  # asyncio itself would let a running task be collected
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


def _plan_id(state: dict[str, Any]) -> str:
    """A short fingerprint of the proposed actions, so approving can prove which plan was read."""
    plan = json.dumps(state.get("proposed_actions") or [], sort_keys=True)
    return hashlib.sha256(plan.encode()).hexdigest()[:12]


def _view(incident_id: str, state: dict[str, Any]) -> dict[str, Any]:
    """What the API shows of an incident. The GET and the live stream send the same thing."""
    status_ = state.get("status", IncidentStatus.OPEN)
    return IncidentStatusResponse(
        incident_id=incident_id,
        status=status_,
        awaiting_approval=status_ == IncidentStatus.AWAITING_APPROVAL,
        routing_decision=state.get("routing_decision"),
        investigation_cycles=state.get("investigation_cycles", 0),
        diagnosis=state.get("diagnosis", ""),
        confidence=state.get("confidence", 0.0),
        proposed_actions=state.get("proposed_actions", []),
        plan_id=_plan_id(state),
        approved_by=state.get("approved_by", ""),
        **{key: state.get(key, []) for key in FINDINGS},
        execution_result=state.get("execution_result"),
        audit_trail=state.get("audit_trail", []),
    ).model_dump(mode="json")


# --------------------------------------------------------------------------- #
#  Running an incident
# --------------------------------------------------------------------------- #

def start_run(incident_id: str) -> asyncio.Queue[dict[str, Any] | None]:
    """Continue a saved incident in the background, until it pauses or ends.

    Nobody has to stay connected: the work belongs to this task, not to the request. The queue
    gets each new state, then None. Readers may ignore it.
    """
    updates: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
    task = asyncio.create_task(_run(incident_id, updates))
    _runs.add(task)
    task.add_done_callback(_runs.discard)
    return updates


async def _run(incident_id: str, updates: asyncio.Queue[dict[str, Any] | None]) -> None:
    try:
        async with asyncio.timeout(get_settings().run_timeout_seconds):
            # None: continue from the saved state
            async for state in _graph().astream(
                None, config=_config(incident_id), stream_mode="values"
            ):
                updates.put_nowait(state)
        logger.info("incident.run_finished", incident_id=incident_id)
    except Exception as exc:
        logger.exception("incident.run_failed", incident_id=incident_id)
        try:
            if state := await _hand_over(incident_id, f"The run failed ({type(exc).__name__})."):
                updates.put_nowait(state)
        except Exception:
            # The database may be down. With Postgres, escalate_stalled finds it later.
            logger.exception("incident.hand_over_failed", incident_id=incident_id)
    finally:
        updates.put_nowait(None)


async def _hand_over(
    incident_id: str, reason: str, idle_since: datetime | None = None
) -> dict[str, Any] | None:
    """Give an unfinished incident to a person. None if it no longer needs that.

    It never retries. After an approval the rollback may already have happened, and only a
    person can check that.
    """
    async with incident_lock(incident_id):
        snapshot = await _graph().aget_state(_config(incident_id))
        state = snapshot.values
        if state.get("status") not in IN_PROGRESS:
            return None
        if idle_since and datetime.fromisoformat(snapshot.created_at) > idle_since:
            return None
        if state["status"] == IncidentStatus.REMEDIATING:
            reason += " The rollback was approved and may have run. Check the service first."
        await _graph().aupdate_state(
            _config(incident_id), await escalate(state, reason), as_node="escalate"
        )
        return await _get_state(incident_id)


async def escalate_stalled() -> None:
    """Find incidents whose server died mid-run, and hand each one to a person.

    A live run is stopped after run_timeout_seconds, so anything quiet for longer has no run.
    """
    settings = get_settings()
    idle_since = datetime.now(tz=UTC) - timedelta(seconds=settings.run_timeout_seconds + 60)
    # ponytail: reads the last checkpoint of every incident. Add a status table if that gets slow.
    async with await psycopg.AsyncConnection.connect(settings.database_url) as conn:
        rows = await conn.execute(
            """
            SELECT thread_id FROM (
                SELECT DISTINCT ON (thread_id) thread_id, checkpoint
                FROM checkpoints WHERE checkpoint_ns = ''
                ORDER BY thread_id, checkpoint_id DESC
            ) AS latest
            WHERE (checkpoint->>'ts')::timestamptz < %s
              AND coalesce(checkpoint->'channel_values'->>'status', %s) = ANY(%s)
            """,
            (idle_since, IncidentStatus.OPEN, list(IN_PROGRESS)),
        )
        stalled = [thread_id for (thread_id,) in await rows.fetchall()]
    for incident_id in stalled:
        await _hand_over(incident_id, "The server stopped part-way through.", idle_since)


async def _watch(
    incident_id: str, updates: asyncio.Queue[dict[str, Any] | None]
) -> AsyncGenerator[dict[str, Any], None]:
    """Show a run as SSE events. Leaving only stops the watching."""
    while (state := await updates.get()) is not None:
        yield {"event": "state_update", "data": json.dumps(_view(incident_id, state))}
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
    # Saved before we reply, so the incident can be looked up from the first moment.
    await _graph().aupdate_state(_config(incident_id), state, as_node="__start__")
    return EventSourceResponse(
        _watch(incident_id, start_run(incident_id)), headers={"X-Incident-ID": incident_id}
    )


@router.get("/{incident_id}", response_model=IncidentStatusResponse)
async def get_incident(incident_id: str) -> dict[str, Any]:
    """Retrieve the current state of an incident."""
    try:
        state = await _get_state(incident_id)
    except IncidentNotFoundError:
        raise HTTPException(status_code=404, detail=f"Incident '{incident_id}' not found.")

    return _view(incident_id, state)


@router.patch("/{incident_id}/approve", status_code=status.HTTP_202_ACCEPTED)
async def approve_action(
    incident_id: str, body: ApproveActionRequest, user: Approver
) -> EventSourceResponse:
    """Submit human approval for a proposed action and resume execution.

    HITL resume pattern:
      1. Checks that the incident is waiting, the plan is the one shown and the index exists.
      2. Injects approved_action into the checkpoint via update_state().
      3. Resumes the graph from the checkpoint, in the background.
      4. Streams state updates as SSE. Closing the stream doesn't stop the work.
    """
    async with incident_lock(incident_id):
        try:
            state = await _get_state(incident_id)
        except IncidentNotFoundError:
            raise HTTPException(status_code=404, detail=f"Incident '{incident_id}' not found.")
        _require_waiting(state)
        if body.plan_id and body.plan_id != _plan_id(state):
            raise HTTPException(409, "The plan has changed since you read it. Look at it again.")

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

    return EventSourceResponse(_watch(incident_id, start_run(incident_id)))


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
        "plan_id": _plan_id({"proposed_actions": proposed_actions}),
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
            state = await _get_state(incident_id)
        except IncidentNotFoundError:
            raise HTTPException(status_code=404, detail="Incident not found.")
        if state.get("status") in IN_PROGRESS:
            # The run would carry on and overwrite "closed".
            raise HTTPException(409, f"This incident is '{state['status']}'. Wait for it to stop.")

        # Attributed to resolve, whose only edge is END: closing an incident ends the
        # workflow rather than leaving a node queued to run.
        await _graph().aupdate_state(
            _config(incident_id), {"status": IncidentStatus.CLOSED}, as_node="resolve"
        )
    logger.info("incident.closed", incident_id=incident_id, closed_by=user.name)
    return {"incident_id": incident_id, "status": IncidentStatus.CLOSED}
