"""Tests for the durable persistence wiring and runtime graph selection.

The gap these close: it is easy to ship a Postgres checkpointer factory that the
running application never actually uses. These assert the selection logic itself,
without requiring a live database.
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from api.app import create_app
from api.routes.incidents import _graph
from api.runtime import clear_runtime_graph, get_runtime_graph, set_runtime_graph
from incident_commander.core.config import get_settings
from incident_commander.graphs.supervisor import build_graph
from incident_commander.graphs.supervisor import graph as default_graph
from incident_commander.services.checkpointer import get_sync_checkpointer


@pytest.fixture(autouse=True)
def reset_runtime_graph() -> None:
    clear_runtime_graph()
    yield
    clear_runtime_graph()


@pytest.fixture(autouse=True)
def reset_settings_cache() -> None:
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


class TestRuntimeGraphSelection:
    def test_defaults_to_the_in_memory_graph(self) -> None:
        assert get_runtime_graph() is None
        assert _graph() is default_graph

    def test_prefers_the_registered_durable_graph(self) -> None:
        durable = build_graph(checkpointer=get_sync_checkpointer())
        set_runtime_graph(durable)

        assert _graph() is durable
        assert _graph() is not default_graph

    def test_clearing_falls_back_to_the_default_graph(self) -> None:
        set_runtime_graph(build_graph(checkpointer=get_sync_checkpointer()))
        clear_runtime_graph()

        assert _graph() is default_graph


class TestPostgresSettings:
    def test_postgres_disabled_without_a_database_url(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CHECKPOINT_BACKEND", "postgres")
        monkeypatch.setenv("DATABASE_URL", "")
        get_settings.cache_clear()

        assert get_settings().postgres_enabled is False

    def test_postgres_enabled_when_fully_configured(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CHECKPOINT_BACKEND", "postgres")
        monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost:5432/ic")
        get_settings.cache_clear()

        assert get_settings().postgres_enabled is True

    def test_store_backend_follows_the_checkpoint_backend_by_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CHECKPOINT_BACKEND", "postgres")
        monkeypatch.delenv("MEMORY_BACKEND", raising=False)
        get_settings.cache_clear()

        assert get_settings().effective_memory_backend == "postgres"

    def test_store_backend_can_be_overridden(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CHECKPOINT_BACKEND", "postgres")
        monkeypatch.setenv("MEMORY_BACKEND", "memory")
        get_settings.cache_clear()

        assert get_settings().effective_memory_backend == "memory"


class TestLifespanStartsCleanly:
    async def test_app_starts_and_serves_health_without_postgres(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The in-memory path must not attempt a database connection."""
        monkeypatch.setenv("CHECKPOINT_BACKEND", "memory")
        get_settings.cache_clear()

        app = create_app()
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            async with app.router.lifespan_context(app):
                resp = await client.get("/health")
                assert resp.status_code == 200
                assert get_runtime_graph() is None, (
                    "memory backend must not register a durable graph"
                )


class TestFakeLlmProvider:
    def test_fake_provider_returns_the_offline_model(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from incident_commander.services.fake_llm import FakeChatModel
        from incident_commander.services.llm_factory import get_llm

        monkeypatch.setenv("LLM_PROVIDER", "fake")
        get_settings.cache_clear()

        assert isinstance(get_llm(), FakeChatModel)

    def test_fake_planner_output_is_destructive_so_demos_hit_hitl(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The demo only shows the approval gate if the plan needs approval."""
        from incident_commander.core.output_models import PlannerOutput
        from incident_commander.services.fake_llm import FakeChatModel

        monkeypatch.setenv("LLM_PROVIDER", "fake")
        get_settings.cache_clear()

        model: Any = FakeChatModel().with_structured_output(PlannerOutput)
        output = model.invoke(["**Service:** checkout-api"])

        assert output.proposed_actions[0].is_destructive is True
        assert output.proposed_actions[0].service == "checkout-api"
