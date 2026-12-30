# Incident Commander

> An SRE multi-agent copilot built on **LangGraph 1.0**.  
> Investigates alerts in parallel, asks before risky fixes, and checks that they worked.
>
> The logs, metrics, changes, runbooks and rollbacks are **simulated**. Connect real ones behind
> the interfaces in `tools/base.py` before using it on a live service.

---

## What it does

When a production alert fires, Incident Commander:

1. **Investigates in parallel** — four specialist agents (log, metrics, change, runbook) run concurrently as LangGraph subgraph fan-out.
2. **Plans** — a Planner agent synthesises findings into a diagnosis, confidence score, and ranked action list.
3. **Pauses for humans** — if any action is destructive (rollback, restart), the graph interrupts and waits indefinitely at the `human_approval` node.
4. **Resumes** — after the engineer approves via `PATCH /api/v1/incidents/{id}/approve`, the graph reads its checkpoint and continues from exactly where it stopped.
5. **Executes and checks** — the Executor calls the rollback tool, then reads the metrics until the service is healthy. Only then is the incident `resolved`.
6. **Hands over when stuck** — no clear answer, a failed fix, or a run that crashes or takes too long all end as `escalated`, with the reason, and a message to `ESCALATION_WEBHOOK_URL` if you set one.

---

## See it run (one command, no API key)

```bash
make demo
```

Starts Postgres and the API, then drives the full production path end to end:
**mock PagerDuty webhook → parallel investigation → HITL interrupt → approve →
resume → resolved**, finishing with the persisted checkpoint history.

```
[2] Sending a mock PagerDuty alert
    incident_id            PD-05de5d0b
[3] Agents investigating in parallel (logs, metrics, changes, runbooks)
    status                 awaiting_approval
[4] Graph paused at the human_approval interrupt
    action[0]              rollback — DESTRUCTIVE
[5] Engineer approves — update_state + resume from checkpoint
    resumed ->             remediating
    resumed ->             resolved
[7] Checkpoint history (durable, replayable)
    checkpoints saved      7
```

It needs no secrets: the API runs with `LLM_PROVIDER=fake`, a deterministic
offline model, so the demo is reproducible and works on a fresh clone. Use a real
model with `LLM_PROVIDER=openai OPENAI_API_KEY=sk-... make demo`, and remap ports
with `API_HOST_PORT=8010 POSTGRES_HOST_PORT=5442 make demo` if 8000/5432 are taken.

The API in this demo runs on the **Postgres** checkpointer, so those 7 checkpoints
are genuinely durable — the pause survives a restart.

The script exits non-zero unless the incident pauses for approval *and* reaches
`resolved`, so it also works as a smoke test. See [docs/PRODUCTION.md](docs/PRODUCTION.md).

---

## LangGraph concepts demonstrated

| Concept | Where |
|---|---|
| `StateGraph` + `TypedDict` state | `incident_commander/core/state.py` |
| Custom reducers (parallel-safe fan-out) | `_merge_findings` in `state.py` |
| Subgraph (investigation fan-out) | `graphs/investigation_subgraph.py` |
| `interrupt_before` HITL pause | `graphs/supervisor.py` |
| `update_state` + resume | `api/routes/incidents.py` (approve endpoint) |
| Conditional routing / edges | `agents/supervisor.py` |
| MemorySaver (dev) / PostgresSaver (prod) | `services/checkpointer.py` |
| `thread_id` scoped checkpointing | Every `graph.invoke` call |
| Tool binding + tool-use loop | Every analyst node |
| SSE streaming | `api/routes/incidents.py` |
| Audit trail via an append-only-new reducer | `core/state.py` |
| Supervisor + worker multi-agent pattern | `graphs/supervisor.py` |

---

## Project structure

```
incident-commander/
├── incident_commander/
│   ├── core/
│   │   ├── config.py          # pydantic-settings singleton
│   │   ├── constants.py       # enums + node name constants
│   │   ├── exceptions.py      # typed domain exceptions
│   │   ├── logging.py         # structlog configuration
│   │   └── state.py           # IncidentStateDict + reducers
│   ├── agents/
│   │   ├── base.py            # shared prompt loading + JSON parsing
│   │   ├── log_analyst.py
│   │   ├── metrics_analyst.py
│   │   ├── change_analyst.py
│   │   ├── runbook_retriever.py
│   │   ├── planner.py
│   │   ├── executor.py
│   │   ├── supervisor.py      # routing functions + supervisor node
│   │   └── resolver.py
│   ├── graphs/
│   │   ├── investigation_subgraph.py   # parallel fan-out subgraph
│   │   └── supervisor.py              # top-level graph + HITL compile
│   ├── tools/
│   │   ├── base.py                    # ABCs for all backends
│   │   ├── fake_adapters.py           # deterministic in-memory adapters
│   │   └── langchain_tools.py         # @tool wrappers + tool groups
│   ├── services/
│   │   ├── backends.py        # service locator — swap real for fake here
│   │   ├── checkpointer.py    # MemorySaver / AsyncPostgresSaver factory
│   │   ├── memory_store.py    # confirmed fixes, remembered across incidents
│   │   ├── notify.py          # tells a person when one is needed
│   │   └── llm_factory.py     # provider-agnostic LLM construction
│   └── prompts/               # markdown system prompts per agent
├── api/
│   ├── app.py                 # FastAPI factory + lifespan
│   ├── middleware/logging.py  # structured request logging
│   ├── security.py            # tokens, roles, webhook signatures
│   ├── routes/
│   │   ├── health.py
│   │   ├── incidents.py       # CRUD + approve + background runs + SSE stream
│   │   └── webhooks.py        # PagerDuty and Datadog alerts
│   └── schemas/incident.py    # Pydantic request/response models
├── tests/
│   ├── fixtures/              # shared pytest fixtures
│   ├── unit/
│   │   ├── agents/            # supervisor, planner, executor (mocked LLM)
│   │   └── tools/             # fake adapter unit tests
│   └── integration/           # full graph routing + HITL tests
├── docker/Dockerfile
├── docker-compose.yml
├── langgraph.json             # LangGraph Cloud manifest
├── pyproject.toml
└── Makefile
```

---

## Quick start

```bash
# 1. Clone and install
git clone https://github.com/shubhamsinha1010/Incident-Commander.git
cd Incident-Commander
pip install -e ".[dev]"

# 2. Configure
cp .env.example .env
# Set OPENAI_API_KEY in .env, then make yourself a token
# and put the API_USERS line it prints in .env:
python -m api.security alice approver

# 3. Run the API
make dev
# or: python main.py

# 4. Open the docs
open http://localhost:8000/docs
```

### Trigger an incident (curl)

```bash
API_TOKEN=<your-token>

# Start an incident — returns SSE stream
curl -N -X POST http://localhost:8000/api/v1/incidents \
  -H "Authorization: Bearer $API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "title": "checkout-api: high error rate (18%)",
    "description": "checkout-api p99 latency spiked to 2.4s. Error rate is 18%. Payments are failing.",
    "severity": "critical",
    "affected_service": "checkout-api",
    "alert_source": "datadog"
  }'

# The stream will pause when awaiting approval.
# Grab the incident_id from the SSE events, then approve:
INCIDENT_ID=<paste-id-here>

curl -X PATCH http://localhost:8000/api/v1/incidents/$INCIDENT_ID/approve \
  -H "Authorization: Bearer $API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"action_index": 0, "notes": "Looks good, proceed with rollback."}'
```

---

## Who can do what

- **The code decides what is risky.** Only `investigate_more` and `escalate` need no
  approval. The model's own opinion is ignored, since text in a log line could influence it.
- **Approving needs a named person.** Every incident route needs a token. A `viewer` can read
  and start investigations. Only an `approver` can approve, edit or close, and the name is
  saved with the incident.
- **The executor gets only what was approved.** Rollback tools exist only for an approved
  rollback, only for that service, and run once. `ROLLBACK_ENABLED=false` switches them off.
- **The model can't declare success.** The result comes from the rollback tool and the metrics.
- **Approvers see the evidence.** `GET /incidents/{id}` and the live stream include the findings,
  the audit trail and the result. Send back the `plan_id` you were shown, and an approval is
  refused if the plan has changed since.
- **Webhooks are checked.** PagerDuty's signature, or a shared token for Datadog. A repeated
  alert doesn't start a second investigation, and a copied PagerDuty event expires.
- **Closed by default.** With no users or secrets set, every request is refused.

---

## Run tests

```bash
make test              # all tests
make test-unit         # unit tests only (no LLM calls, instant)
make test-integration  # integration tests (real graph execution)
```

The integration suite asserts the behaviour that only exists once LangGraph is
driving the workflow:

- **Fan-out concurrency** — the real subgraph is built around probes that record how many
  run at once, so a regression to sequential analysts fails the test. Asserting only that
  all four findings fields were populated would pass either way.
- **Runs outlive their viewers** — closing the stream doesn't stop the work, and a run that
  fails or hangs is handed to a person.
- **Reducer merges** — parallel writes to one key are combined and de-duplicated
  rather than overwritten.
- **Interrupt / resume** — the graph parks at `human_approval`, and resuming with
  `ainvoke(None)` continues without re-running the investigation.
- **Restart safety** — a rebuilt graph over the same checkpointer resumes a paused
  incident to completion.

---

## Production deployment

```bash
make docker-up
```

Set `CHECKPOINT_BACKEND=postgres` and `DATABASE_URL` (a libpq conninfo string,
not a SQLAlchemy URL). The API lifespan then opens `AsyncPostgresSaver` plus
`AsyncPostgresStore`, compiles the graph against them, and serves every request
from that durable graph — so a paused approval survives restarts and any replica
can resume any incident thread. If a server dies mid-run, another hands the incident to
a person after about 17 minutes. It isn't resumed, because a rollback may already have run. Startup logs confirm it:

```
app.graph_backend  backend=postgres  durable=True
```

Enable tracing with `LANGCHAIN_TRACING_V2=true` and a `LANGCHAIN_API_KEY`; runs
are tagged with the incident id so each incident is one grouped LangSmith timeline.

Full configuration reference and operational checklist: [docs/PRODUCTION.md](docs/PRODUCTION.md).

---

## Design principles

- **SOLID** — each class/module has one reason to change; backends depend on ABCs not concretions.
- **DRY** — prompt loading, JSON parsing, and tool-use loops are in `agents/base.py`, not repeated per agent.
- **Dependency Inversion** — all five backends (`logs`, `metrics`, `changes`, `runbooks`, `rollback`) are injected via `services/backends.py`. Swap to real Datadog/K8s without touching agent code.
- **Open/Closed** — add a new specialist agent by adding a node + prompt; no existing code changes.
- **Idempotency** — every rollback carries the incident id as `task_id`, and an approved rollback is tried once. A real adapter must return the first result for a repeated `task_id`; the simulated one does.

---

## Extending to real infrastructure

| Component | How to swap |
|---|---|
| Logs | Implement `LogBackend` ABC, point at Datadog/CloudWatch |
| Metrics | Implement `MetricsBackend` ABC, point at Prometheus/Datadog |
| Changes | Implement `ChangeBackend` ABC, point at GitHub Deployments/ArgoCD |
| Rollback | Implement `RollbackBackend` ABC, call `kubectl rollout undo`, and honour `task_id` |
| Runbooks | Implement `RunbookBackend` ABC, search Confluence/Notion |

Change only `services/backends.py` — every agent automatically uses the new implementation.
