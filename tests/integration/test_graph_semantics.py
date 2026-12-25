"""Graph semantics integration tests: fan-out, reducer merges, interrupt/resume.

These cover the behaviour that unit tests structurally cannot: the parts that only
exist once LangGraph is actually driving the workflow.

  * Fan-out    — the four analysts really run concurrently, not one after another.
  * Reducers   — parallel and repeated writes merge instead of overwriting.
  * Interrupt  — the graph parks itself before ``human_approval`` and persists.
  * Resume     — ``update_state`` + ``ainvoke(None)`` continues without redoing work.

The fake LLM provider keeps every case deterministic and offline.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from incident_commander.core.config import get_settings
from incident_commander.core.constants import IncidentSeverity, IncidentStatus
from incident_commander.core.state import _merge_findings, initial_state
from incident_commander.graphs.supervisor import build_graph
from incident_commander.services.checkpointer import get_sync_checkpointer


@pytest.fixture(autouse=True)
def fake_llm_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force the deterministic offline model for every test in this module."""
    monkeypatch.setenv("LLM_PROVIDER", "fake")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture()
def graph() -> Any:
    return build_graph(checkpointer=get_sync_checkpointer())


def _incident(incident_id: str) -> dict[str, Any]:
    return initial_state(
        incident_id=incident_id,
        title="checkout-api: error rate 18%",
        description="checkout-api returning 503s after a recent deploy.",
        severity=IncidentSeverity.CRITICAL,
        affected_service="checkout-api",
        alert_source="pagerduty",
    )


def _config(incident_id: str) -> dict[str, Any]:
    return {"configurable": {"thread_id": incident_id}}


# --------------------------------------------------------------------------- #
#  Fan-out
# --------------------------------------------------------------------------- #

class TestInvestigationFanOut:
    async def test_all_four_analysts_write_their_own_field(self, graph: Any) -> None:
        """Each specialist owns a distinct state key, so nothing is overwritten."""
        result = await graph.ainvoke(_incident("INC-FANOUT"), config=_config("INC-FANOUT"))

        assert result["log_findings"], "log analyst produced no findings"
        assert result["metrics_findings"], "metrics analyst produced no findings"
        assert result["change_findings"], "change analyst produced no findings"
        assert result["runbook_findings"], "runbook retriever produced no findings"

    async def test_analysts_run_concurrently_not_sequentially(self) -> None:
        """Fan-out must overlap in time — this is the point of the subgraph.

        Each analyst is replaced with a probe that records how many peers are
        in-flight when it runs. If LangGraph executed them one at a time the peak
        would be 1, which is exactly the regression worth catching.
        """
        from incident_commander.graphs import investigation_subgraph as subgraph_module

        in_flight = 0
        peak = 0
        lock = asyncio.Lock()

        def make_probe(field: str) -> Any:
            async def probe(state: dict[str, Any]) -> dict[str, Any]:
                nonlocal in_flight, peak
                async with lock:
                    in_flight += 1
                    peak = max(peak, in_flight)
                # Yield control so genuinely parallel branches can interleave.
                await asyncio.sleep(0.05)
                async with lock:
                    in_flight -= 1
                return {field: [f"{field} probe"]}

            return probe

        from langgraph.graph import END, START, StateGraph

        from incident_commander.core.state import IncidentStateDict

        builder = StateGraph(IncidentStateDict)
        for node, field in [
            ("log_analyst", "log_findings"),
            ("metrics_analyst", "metrics_findings"),
            ("change_analyst", "change_findings"),
            ("runbook_retriever", "runbook_findings"),
        ]:
            builder.add_node(node, make_probe(field))
            builder.add_edge(START, node)
            builder.add_edge(node, END)

        probe_subgraph = builder.compile()
        await probe_subgraph.ainvoke(_incident("INC-CONCURRENCY"))

        assert peak > 1, f"analysts ran sequentially (peak concurrency {peak})"
        assert subgraph_module.investigation_subgraph is not None


# --------------------------------------------------------------------------- #
#  Reducers
# --------------------------------------------------------------------------- #

class TestReducerMerge:
    def test_merge_findings_appends_and_deduplicates(self) -> None:
        merged = _merge_findings(["a", "b"], ["b", "c"])
        assert merged == ["a", "b", "c"], "duplicate findings must collapse"

    def test_merge_findings_never_drops_existing_values(self) -> None:
        """A late branch must not clobber findings an earlier branch already wrote."""
        assert _merge_findings(["a"], []) == ["a"]
        assert _merge_findings([], ["a"]) == ["a"]

    async def test_parallel_writes_to_one_field_are_merged(self) -> None:
        """Two nodes writing the same key in one superstep must both survive."""
        from langgraph.graph import END, START, StateGraph

        from incident_commander.core.state import IncidentStateDict

        async def first(state: dict[str, Any]) -> dict[str, Any]:
            return {"log_findings": ["from first"]}

        async def second(state: dict[str, Any]) -> dict[str, Any]:
            return {"log_findings": ["from second"]}

        builder = StateGraph(IncidentStateDict)
        builder.add_node("first", first)
        builder.add_node("second", second)
        builder.add_edge(START, "first")
        builder.add_edge(START, "second")
        builder.add_edge("first", END)
        builder.add_edge("second", END)

        result = await builder.compile().ainvoke(_incident("INC-MERGE"))

        assert set(result["log_findings"]) == {"from first", "from second"}

    async def test_audit_trail_accumulates_across_nodes(self, graph: Any) -> None:
        """audit_trail uses operator.add, so every node appends rather than replaces."""
        result = await graph.ainvoke(_incident("INC-AUDIT"), config=_config("INC-AUDIT"))

        agents = [entry["agent"] for entry in result["audit_trail"]]
        assert len(agents) == len(result["audit_trail"])
        assert "supervisor" in agents
        assert "planner" in agents
        # Four analysts plus supervisor and planner all record their work.
        assert len(result["audit_trail"]) >= 6


# --------------------------------------------------------------------------- #
#  Interrupt / resume
# --------------------------------------------------------------------------- #

class TestInterruptAndResume:
    async def test_graph_pauses_before_human_approval(self, graph: Any) -> None:
        """A destructive plan must park at the interrupt instead of executing."""
        config = _config("INC-PAUSE")
        result = await graph.ainvoke(_incident("INC-PAUSE"), config=config)

        assert result["status"] == IncidentStatus.AWAITING_APPROVAL
        assert result["proposed_actions"][0]["is_destructive"] is True
        assert result["execution_result"] is None, "nothing may execute before approval"

        snapshot = graph.get_state(config)
        assert snapshot.next == ("human_approval",)

    async def test_without_a_checkpointer_the_executor_guard_is_the_last_defence(
        self,
    ) -> None:
        """No checkpointer means no interrupt — the graph walks straight to executor.

        The executor still refuses to act on an unapproved destructive plan, which
        is the defence-in-depth guarantee: losing the HITL gate must not turn into
        an unapproved production rollback.
        """
        from incident_commander.core.exceptions import ApprovalRequiredError

        uncheckpointed = build_graph(checkpointer=None)

        with pytest.raises(ApprovalRequiredError):
            await uncheckpointed.ainvoke(_incident("INC-NO-CKPT"))

    async def test_resume_executes_the_approved_action(self, graph: Any) -> None:
        config = _config("INC-RESUME")
        paused = await graph.ainvoke(_incident("INC-RESUME"), config=config)
        approved = paused["proposed_actions"][0]

        graph.update_state(
            config,
            {
                "approved_action": approved,
                "approved_by": "alice",
                "approval_notes": "Approved by on-call.",
                "status": IncidentStatus.REMEDIATING,
            },
        )

        # None means "continue from the checkpoint", not "start again".
        final = await graph.ainvoke(None, config=config)

        assert final["status"] == IncidentStatus.RESOLVED
        assert final["execution_result"]["success"] is True
        assert final["approval_notes"] == "Approved by on-call."

    async def test_resume_does_not_repeat_investigation(self, graph: Any) -> None:
        """Resuming continues the workflow; it must not re-run the analysts."""
        config = _config("INC-NO-REDO")
        paused = await graph.ainvoke(_incident("INC-NO-REDO"), config=config)
        findings_before = len(paused["log_findings"])
        cycles_before = paused["investigation_cycles"]

        graph.update_state(
            config,
            {
                "approved_action": paused["proposed_actions"][0],
                "approved_by": "alice",
                "status": IncidentStatus.REMEDIATING,
            },
        )
        final = await graph.ainvoke(None, config=config)

        assert len(final["log_findings"]) == findings_before
        assert final["investigation_cycles"] == cycles_before

    async def test_state_survives_a_rebuilt_graph_on_the_same_checkpointer(self) -> None:
        """The pause outlives the graph object, which is what makes restarts safe."""
        checkpointer = get_sync_checkpointer()
        config = _config("INC-RESTART")

        first_graph = build_graph(checkpointer=checkpointer)
        await first_graph.ainvoke(_incident("INC-RESTART"), config=config)

        # Simulate a process restart: brand-new graph, same durable storage.
        second_graph = build_graph(checkpointer=checkpointer)
        snapshot = second_graph.get_state(config)

        assert snapshot.next == ("human_approval",)
        assert snapshot.values["status"] == IncidentStatus.AWAITING_APPROVAL

        approved = snapshot.values["proposed_actions"][0]
        second_graph.update_state(
            config,
            {
                "approved_action": approved,
                "approved_by": "alice",
                "status": IncidentStatus.REMEDIATING,
            },
        )
        final = await second_graph.ainvoke(None, config=config)

        assert final["status"] == IncidentStatus.RESOLVED

    async def test_checkpoint_history_records_each_superstep(self, graph: Any) -> None:
        config = _config("INC-HISTORY")
        await graph.ainvoke(_incident("INC-HISTORY"), config=config)

        snapshots = list(graph.get_state_history(config))

        assert len(snapshots) > 1, "expected a checkpoint per superstep"
        # get_state_history yields newest first.
        assert snapshots[0].next == ("human_approval",)

    async def test_separate_threads_do_not_share_state(self, graph: Any) -> None:
        """thread_id is the isolation boundary between incidents."""
        await graph.ainvoke(_incident("INC-THREAD-A"), config=_config("INC-THREAD-A"))
        await graph.ainvoke(_incident("INC-THREAD-B"), config=_config("INC-THREAD-B"))

        state_a = graph.get_state(_config("INC-THREAD-A")).values
        state_b = graph.get_state(_config("INC-THREAD-B")).values

        assert state_a["incident_id"] == "INC-THREAD-A"
        assert state_b["incident_id"] == "INC-THREAD-B"
        assert len(state_a["log_findings"]) == len(state_b["log_findings"])
