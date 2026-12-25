"""Deterministic fake LLM used for offline demos and tests.

Why this exists
---------------
The Docker Compose demo must run with a single command and no secrets. A real
OpenAI key would make ``docker compose up`` fail for anyone cloning the repo,
so ``LLM_PROVIDER=fake`` swaps in this module instead.

It implements only the surface the agent nodes actually use:

  * ``bind_tools(tools)``      -> object with ``ainvoke`` returning an AIMessage
  * ``with_structured_output`` -> object with ``ainvoke`` returning a Pydantic model

Outputs are derived from the incident text, so the demo tells a coherent story
(deploy regression -> destructive rollback -> HITL pause -> resolution) while
staying fully deterministic.
"""

from __future__ import annotations

import re
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage

from incident_commander.core.output_models import (
    ChangeAnalystOutput,
    ExecutorOutput,
    LogAnalystOutput,
    MetricsAnalystOutput,
    PlannerOutput,
    ProposedAction,
    RunbookRetrieverOutput,
)

_SERVICE_RE = re.compile(r"\*\*Service:\*\*\s*(?P<service>[\w\-.]+)")
_DEFAULT_SERVICE = "unknown-service"


def _joined_text(messages: list[BaseMessage] | Any) -> str:
    if not isinstance(messages, list):
        return str(messages)
    return "\n".join(str(getattr(m, "content", m)) for m in messages)


def _service_from(messages: list[BaseMessage] | Any) -> str:
    match = _SERVICE_RE.search(_joined_text(messages))
    return match.group("service") if match else _DEFAULT_SERVICE


def _build_output(schema: type, messages: list[BaseMessage] | Any) -> Any:
    """Return a canned, schema-correct response for the requested model."""
    service = _service_from(messages)

    if schema is LogAnalystOutput:
        return LogAnalystOutput(
            findings=[
                f"Error rate for {service} is 18% — roughly 3x the SLO budget",
                "Dominant error: connection pool exhausted while acquiring a DB connection",
            ],
            error_count=1843,
            error_rate_pct=18.0,
            top_error="ConnectionPoolTimeout",
        )

    if schema is MetricsAnalystOutput:
        return MetricsAnalystOutput(
            findings=[
                "p99 latency climbed to 2400ms from a 780ms baseline",
                "Saturation rose sharply while request volume stayed flat",
            ],
            p99_latency_ms=2400.0,
            error_rate_pct=18.0,
            anomalies=["db_connection_saturation"],
            likely_cause_category="code_regression",
        )

    if schema is ChangeAnalystOutput:
        return ChangeAnalystOutput(
            findings=[
                f"Deploy deploy-abc12345 shipped to {service} 15 minutes before the alert",
                "The change window lines up with the start of the error spike",
            ],
            most_likely_culprit_change_id="deploy-abc12345",
            culprit_description="Connection pool sizing changed in the release",
            last_deploy_minutes_ago=15,
            correlation_confidence="high",
        )

    if schema is RunbookRetrieverOutput:
        return RunbookRetrieverOutput(
            findings=["Runbook 'Post-Deploy Error Spike' recommends rolling back first"],
            best_runbook_id="RB-014",
            best_runbook_title="Post-Deploy Error Spike",
            recommended_steps=[
                "Roll back to the previous known-good version",
                "Confirm error rate returns to baseline",
            ],
            estimated_resolution_minutes=8,
        )

    if schema is PlannerOutput:
        return PlannerOutput(
            diagnosis=(
                f"Deploy deploy-abc12345 exhausted the {service} database connection pool, "
                "which is producing timeouts and a sustained 18% error rate."
            ),
            confidence=0.88,
            proposed_actions=[
                ProposedAction(
                    action_type="rollback",
                    description=f"Roll back {service} to the previous known-good version",
                    service=service,
                    is_destructive=True,
                    priority=1,
                )
            ],
            needs_more_investigation=False,
        )

    if schema is ExecutorOutput:
        return ExecutorOutput(
            action_taken=f"Rolled back {service} to the previous version",
            tool_called="rollback_to_previous_version",
            success=True,
            result_summary="Rollback completed; error rate returned to baseline.",
            next_step="resolve",
        )

    raise TypeError(f"FakeChatModel has no canned response for schema {schema!r}")


class _FakeStructuredRunnable:
    """Stands in for ``llm.with_structured_output(Schema)``."""

    def __init__(self, schema: type) -> None:
        self._schema = schema

    async def ainvoke(self, messages: Any, **_: Any) -> Any:
        return _build_output(self._schema, messages)

    def invoke(self, messages: Any, **_: Any) -> Any:
        return _build_output(self._schema, messages)


class _FakeToolBoundRunnable:
    """Stands in for ``llm.bind_tools(tools)``.

    The demo path skips real tool calls: returning an AIMessage with no
    ``tool_calls`` ends ``run_tool_loop`` after a single round, and the
    structured synthesis pass supplies the findings.
    """

    async def ainvoke(self, messages: Any, **_: Any) -> AIMessage:
        return AIMessage(content="Investigation complete; synthesising findings.")

    def invoke(self, messages: Any, **_: Any) -> AIMessage:
        return AIMessage(content="Investigation complete; synthesising findings.")


class FakeChatModel:
    """Offline stand-in for ChatOpenAI covering the agent-facing API."""

    def bind_tools(self, tools: Any, **_: Any) -> _FakeToolBoundRunnable:
        return _FakeToolBoundRunnable()

    def with_structured_output(self, schema: type, **_: Any) -> _FakeStructuredRunnable:
        return _FakeStructuredRunnable(schema)

    async def ainvoke(self, messages: Any, **_: Any) -> AIMessage:
        return AIMessage(content="Investigation complete; synthesising findings.")

    def invoke(self, messages: Any, **_: Any) -> AIMessage:
        return AIMessage(content="Investigation complete; synthesising findings.")
