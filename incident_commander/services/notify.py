"""Tell a person that an incident needs them."""

from __future__ import annotations

import httpx

from incident_commander.core.config import get_settings
from incident_commander.core.logging import get_logger

logger = get_logger(__name__)


async def tell_someone(incident_id: str, title: str, reason: str) -> bool:
    """Post to ESCALATION_WEBHOOK_URL. True if it was accepted.

    The body is ``{"text": ...}``, which is what a Slack incoming webhook takes. A failure is
    logged and never raised: the incident must still be saved as escalated.
    """
    url = get_settings().escalation_webhook_url
    if not url:
        logger.warning("escalation.nobody_told", incident=incident_id, reason="no webhook set")
        return False
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            text = f"Incident {incident_id} needs a person: {title}\n{reason}"
            (await client.post(url, json={"text": text})).raise_for_status()
    except Exception as exc:
        # The type only: the message can hold the URL, and a webhook URL is a secret.
        logger.error("escalation.nobody_told", incident=incident_id, reason=type(exc).__name__)
        return False
    return True
