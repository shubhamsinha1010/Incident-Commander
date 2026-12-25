"""Webhook intake endpoints for PagerDuty and Datadog.

These endpoints accept real alert payloads, parse them into the incident
domain model, and kick off an investigation automatically — no manual
POST /incidents needed.

Production usage:
  - Point your PagerDuty outbound webhook at POST /api/v1/webhooks/pagerduty
  - Point your Datadog webhook integration at POST /api/v1/webhooks/datadog
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, status
from fastapi.responses import JSONResponse

from api.routes.incidents import _config, _graph, incident_lock
from api.schemas.webhook import DatadogWebhookPayload, PagerDutyWebhookPayload
from api.security import datadog_token, pagerduty_signature
from incident_commander.core.logging import get_logger
from incident_commander.core.state import IncidentStateDict, initial_state

router = APIRouter(prefix="/webhooks", tags=["webhooks"])
logger = get_logger(__name__)


async def _start_once(
    state: IncidentStateDict, incident_id: str, background_tasks: BackgroundTasks
) -> bool:
    """Save the incident and investigate it, unless we already have it.

    Vendors resend alerts, and a copied request still has a valid signature. Saving before we
    reply means the second copy finds the first, even while that one is waiting for approval.
    """
    async with incident_lock(incident_id):
        if (await _graph().aget_state(_config(incident_id))).values:
            logger.info("webhook.duplicate_ignored", incident_id=incident_id)
            return False
        await _graph().aupdate_state(_config(incident_id), state, as_node="__start__")
    background_tasks.add_task(_run_investigation, incident_id)
    return True


async def _run_investigation(incident_id: str) -> None:
    """Run the graph in the background — fire-and-forget from the webhook handler.

    Alerting systems do not consume SSE, so this path uses ``ainvoke`` and lets
    the engineer poll ``GET /incidents/{id}`` for the approval decision. The run
    stops at the HITL interrupt exactly as it does for interactive requests.
    """
    config = _config(incident_id)
    try:
        await _graph().ainvoke(None, config=config)  # None: continue from the saved state
        logger.info("webhook.investigation_complete", incident_id=incident_id)
    except Exception as exc:
        logger.error("webhook.investigation_failed", incident_id=incident_id, error=str(exc))


@router.post(
    "/pagerduty",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(pagerduty_signature)],
)
async def pagerduty_webhook(
    payload: PagerDutyWebhookPayload,
    background_tasks: BackgroundTasks,
) -> JSONResponse:
    """Accept a PagerDuty v3 webhook and start an incident for each alert.

    PagerDuty config:
      - Webhook type: v3
      - Events: incident.triggered
      - Put the signing secret in PAGERDUTY_WEBHOOK_SECRET
      - URL: https://your-host/api/v1/webhooks/pagerduty
    """
    incidents_created = []
    for inc in payload.incidents():
        incident_id = f"PD-{inc.id or uuid.uuid4().hex[:8]}"
        state = initial_state(
            incident_id=incident_id,
            title=inc.title,
            description=inc.description,
            severity=inc.severity,
            affected_service=inc.service_name,
            alert_source="pagerduty",
        )
        if not await _start_once(state, incident_id, background_tasks):
            continue
        incidents_created.append(incident_id)
        logger.info(
            "webhook.pagerduty.incident_created",
            incident_id=incident_id,
            service=inc.service_name,
        )

    return JSONResponse(
        status_code=202,
        content={"accepted": True, "incidents_created": incidents_created},
    )


@router.post(
    "/datadog",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(datadog_token)],
)
async def datadog_webhook(
    payload: DatadogWebhookPayload,
    background_tasks: BackgroundTasks,
) -> JSONResponse:
    """Accept a Datadog webhook alert and start an incident investigation.

    Datadog config:
      - Integration: Webhooks
      - URL: https://your-host/api/v1/webhooks/datadog
      - Custom header: {"X-Webhook-Token": "<DATADOG_WEBHOOK_TOKEN>"}
      - Payload: the default JSON format. Its "id" lets us ignore an alert sent twice.
    """
    incident_id = f"DD-{payload.id or uuid.uuid4().hex[:8]}"
    state = initial_state(
        incident_id=incident_id,
        title=payload.title,
        description=payload.description,
        severity=payload.severity,
        affected_service=payload.service or payload.host or "unknown-service",
        alert_source="datadog",
    )
    if await _start_once(state, incident_id, background_tasks):
        logger.info(
            "webhook.datadog.incident_created", incident_id=incident_id, title=payload.title
        )

    return JSONResponse(
        status_code=202,
        content={"accepted": True, "incident_id": incident_id},
    )
