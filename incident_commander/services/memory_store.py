"""Long-term cross-thread memory using LangGraph's Store API.

The checkpointer stores per-thread (per-incident) state.
The Store stores cross-thread knowledge — patterns seen across many incidents.

We store fixes that were confirmed: what was wrong, what fixed it and how long it took.
Failed attempts stay out, or the planner would be told that they worked.

This lets the planner say: "checkout-api had a similar connection pool issue
3 days ago — rollback resolved it in 8 minutes" instead of starting blind.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

from langgraph.store.base import BaseStore
from langgraph.store.memory import InMemoryStore

from incident_commander.core.logging import get_logger

logger = get_logger(__name__)

# LangGraph namespace tuple for incident memory
_NAMESPACE = ("incident_memory",)


@dataclass
class IncidentMemoryEntry:
    incident_id: str
    service: str
    diagnosis: str
    action_taken: str
    resolved: bool
    resolution_minutes: int
    timestamp: str = field(
        default_factory=lambda: datetime.now(tz=timezone.utc).isoformat()
    )


_store: BaseStore = InMemoryStore()


def set_store(store: BaseStore) -> None:
    """Use this store from now on. The API passes the Postgres one at start-up."""
    global _store
    _store = store


def reset_store() -> None:
    """Go back to an empty in-memory store."""
    set_store(InMemoryStore())


async def record_incident_resolution(entry: IncidentMemoryEntry) -> bool:
    """Save a fixed incident for future reference. True if it was saved.

    Never raises: losing a memory must not undo a rollback that worked.
    """
    try:
        await _store.aput(_NAMESPACE, key=entry.incident_id, value=asdict(entry))
    except Exception as exc:
        logger.error("memory_store.save_failed", incident_id=entry.incident_id, error=str(exc))
        return False
    logger.info("memory_store.recorded", incident_id=entry.incident_id, service=entry.service)
    return True


async def recall_past_incidents(service: str, limit: int = 3) -> list[dict[str, Any]]:
    """The latest incidents on this service that were fixed, newest first."""
    try:
        found = await _store.asearch(
            _NAMESPACE, filter={"service": service, "resolved": True}, limit=100
        )
    except Exception as exc:
        logger.error("memory_store.recall_failed", service=service, error=str(exc))
        return []
    # ponytail: Postgres returns the newest 100, the in-memory store the oldest. Sort for both.
    past = sorted((item.value for item in found), key=lambda p: p["timestamp"], reverse=True)
    return past[:limit]
