"""Runtime graph registry.

The module-level ``graph`` in ``incident_commander.graphs.supervisor`` is compiled
with ``MemorySaver`` so the module stays importable without a database — good for
tests, LangGraph Studio, and local dev.

In production the API lifespan opens a Postgres-backed checkpointer/store, compiles
a second graph against it, and registers it here. Request handlers resolve the graph
at call time via :func:`get_active_graph`, so the durable graph is used whenever it
has been wired up, and the in-memory one otherwise.
"""

from __future__ import annotations

from typing import Any

_runtime_graph: Any | None = None


def set_runtime_graph(graph: Any) -> None:
    """Register the durable graph built during application startup."""
    global _runtime_graph
    _runtime_graph = graph


def clear_runtime_graph() -> None:
    """Drop the registered graph during shutdown so tests stay isolated."""
    global _runtime_graph
    _runtime_graph = None


def get_runtime_graph() -> Any | None:
    """Return the durable graph, or None when running on the in-memory default."""
    return _runtime_graph
