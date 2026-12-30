"""Unit tests for the long-term memory store."""

from unittest.mock import AsyncMock

import pytest

from incident_commander.services.memory_store import (
    IncidentMemoryEntry,
    recall_past_incidents,
    record_incident_resolution,
    reset_store,
    set_store,
)


@pytest.fixture(autouse=True)
def clean_store() -> None:
    """Reset the store before every test."""
    reset_store()


def fixed(incident_id: str, service: str, **more: str) -> IncidentMemoryEntry:
    return IncidentMemoryEntry(
        incident_id=incident_id,
        service=service,
        diagnosis="Bad deploy.",
        action_taken="Rolled back",
        resolved=True,
        resolution_minutes=8,
        **more,
    )


class TestMemoryStore:
    async def test_record_and_recall(self) -> None:
        await record_incident_resolution(
            IncidentMemoryEntry(
                incident_id="INC-MEM-001",
                service="checkout-api",
                diagnosis="Connection pool exhausted after deploy.",
                action_taken="rollback_to_previous_version",
                resolved=True,
                resolution_minutes=8,
            )
        )
        past = await recall_past_incidents("checkout-api")
        assert len(past) == 1
        assert past[0]["service"] == "checkout-api"
        assert past[0]["resolved"] is True

    async def test_no_records_returns_empty(self) -> None:
        past = await recall_past_incidents("unknown-service")
        assert past == []

    async def test_limit_respected(self) -> None:
        for i in range(5):
            await record_incident_resolution(
                IncidentMemoryEntry(
                    incident_id=f"INC-MEM-{i:03d}",
                    service="api",
                    diagnosis="Issue.",
                    action_taken="rollback",
                    resolved=True,
                    resolution_minutes=5,
                )
            )
        past = await recall_past_incidents("api", limit=2)
        assert len(past) <= 2

    async def test_different_services_isolated(self) -> None:
        await record_incident_resolution(
            IncidentMemoryEntry(
                incident_id="INC-A",
                service="service-a",
                diagnosis="Issue A.",
                action_taken="rollback",
                resolved=True,
                resolution_minutes=3,
            )
        )
        await record_incident_resolution(
            IncidentMemoryEntry(
                incident_id="INC-B",
                service="service-b",
                diagnosis="Issue B.",
                action_taken="restart",
                resolved=False,
                resolution_minutes=0,
            )
        )
        past_a = await recall_past_incidents("service-a")
        assert all(p["service"] == "service-a" for p in past_a)

    async def test_reset_clears_all_records(self) -> None:
        await record_incident_resolution(
            IncidentMemoryEntry(
                incident_id="INC-RESET",
                service="api",
                diagnosis="x",
                action_taken="y",
                resolved=True,
                resolution_minutes=1,
            )
        )
        reset_store()
        assert await recall_past_incidents("api") == []

    async def test_finds_its_own_incident_among_many_others(self) -> None:
        """It used to look at nine incidents of any service, then filter."""
        for i in range(30):
            await record_incident_resolution(fixed(f"INC-{i}", f"other-{i}"))
        await record_incident_resolution(fixed("INC-MINE", "checkout.api"))
        assert [p["incident_id"] for p in await recall_past_incidents("checkout.api")] == [
            "INC-MINE"
        ]

    async def test_newest_come_first(self) -> None:
        for day in ("01", "03", "02"):
            await record_incident_resolution(
                fixed(f"INC-{day}", "api", timestamp=f"2026-12-{day}T00:00:00+00:00")
            )
        found = [p["incident_id"] for p in await recall_past_incidents("api", limit=2)]
        assert found == ["INC-03", "INC-02"]

    async def test_a_broken_store_never_raises(self) -> None:
        broken = AsyncMock()
        broken.aput.side_effect = broken.asearch.side_effect = ConnectionError("down")
        set_store(broken)
        assert await record_incident_resolution(fixed("INC-X", "api")) is False
        assert await recall_past_incidents("api") == []
