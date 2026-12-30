# Production operations guide

How Incident Commander is configured and run outside a laptop: durable state,
tracing, and the demo that proves the whole path works.

---

## 1. One-command demo

```bash
make demo
```

Starts Postgres, builds the API, waits for it to become healthy, then runs
`scripts/demo_incident_flow.py`, which walks the full production path:

1. Sends a **signed mock PagerDuty v3 webhook** to `POST /api/v1/webhooks/pagerduty`.
2. Four analysts investigate **in parallel** (logs, metrics, changes, runbooks).
3. The planner proposes a **destructive rollback**, so the graph **pauses itself**
   at the `human_approval` interrupt and persists a checkpoint.
4. The script **approves** it (`update_state` + resume) and consumes the SSE stream.
5. The incident reaches `resolved`, and the **checkpoint history** is printed.

The script exits non-zero if the incident never pauses or never resolves, so it
doubles as a smoke test. The login token and webhook secret are random for each run.
No API key is required: the API runs with
`LLM_PROVIDER=fake`, a deterministic offline model.

Run it against a real model instead:

```bash
LLM_PROVIDER=openai OPENAI_API_KEY=sk-... make demo
```

If ports 8000 or 5432 are already taken on your machine, remap the host side
(container-internal ports and URLs are unaffected):

```bash
API_HOST_PORT=8010 POSTGRES_HOST_PORT=5442 make demo
```

Against an already-running local API:

```bash
make dev          # terminal 1
# terminal 2, with the token and secret that API was started with
API_TOKEN=... PAGERDUTY_WEBHOOK_SECRET=... make demo-local
```

---

## 2. Durable state with Postgres

### Why it matters

An approval can arrive hours after the alert. In between, the API may be
redeployed, restarted, or scaled to several replicas. With `MemorySaver` all of
that state dies with the process, so the incident silently restarts from zero.

Postgres makes the pause outlive the process, and lets **any** replica resume
**any** incident thread.

### How it is wired

| Layer | Component | Scope |
|-------|-----------|-------|
| Checkpointer | `AsyncPostgresSaver` | One incident (`thread_id`) |
| Store | `AsyncPostgresStore` | Across incidents (long-term memory) |

The API lifespan (`api/app.py`) opens both, compiles a graph against them, and
registers it in `api/runtime.py`. Request handlers call `_graph()`, which returns
the durable graph when present and the in-memory one otherwise.

This matters because a Postgres factory that the app never calls is a common and
invisible failure: the config looks production-ready while every request still
runs on in-memory state. `tests/integration/test_persistence_wiring.py` asserts
the selection logic so that cannot regress.

### Enabling it

```bash
CHECKPOINT_BACKEND=postgres
DATABASE_URL=postgresql://incidentuser:incidentpass@localhost:5432/incident_commander
```

Both are required. If `DATABASE_URL` is blank the app logs
`app.graph_backend backend=memory` and stays in-memory rather than failing at the
first request.

> **Connection string format.** `DATABASE_URL` is passed to `psycopg`, so it must
> be a libpq conninfo string. Use `postgresql://…`, not the SQLAlchemy-style
> `postgresql+psycopg://…`; the `+driver` suffix is rejected by psycopg.

Verify which backend is live:

```bash
curl -s localhost:8000/health
# {"status":"ok","environment":"...","checkpoint_backend":"postgres"}
```

Startup logs confirm it too:

```
app.graph_backend  backend=postgres  durable=True
```

Tables are created automatically on first boot via `checkpointer.setup()`.

### When a run fails, hangs or loses its server

A run belongs to the server, not to the request that started it, so closing the page or the
stream changes nothing. Three things can still stop one:

| What happened | What the app does |
|---------------|-------------------|
| An error, such as the model being down | `escalated` straight away |
| It takes longer than `RUN_TIMEOUT_SECONDS` | Stopped, then `escalated` |
| The server died or was redeployed | With Postgres, another server (or the restarted one) marks it `escalated` once it has been quiet for `RUN_TIMEOUT_SECONDS` plus a minute. It looks every minute |

None of them is retried. After an approval the rollback may already have run, so the reason tells
the person to check the service first. With in-memory storage a dead server loses its incidents.

### After a rollback

The executor reads one minute of metrics, up to `RECOVERY_CHECKS` times. The incident is `resolved`
only if there is traffic, no anomaly, and an error rate of at most `RECOVERY_MAX_ERROR_RATE_PCT`.

---

## 3. LangSmith tracing

Checkpoints let you **resume**; traces let you **understand**. You need both.

```bash
LANGCHAIN_TRACING_V2=true
LANGCHAIN_API_KEY=ls__...
LANGCHAIN_PROJECT=incident-commander
```

`configure_tracing()` runs in the lifespan and sets both the legacy
`LANGCHAIN_*` and current `LANGSMITH_*` variables, since langsmith ≥ 0.2 reads
the latter while older LangChain releases still read the former.

Every graph call is tagged with the incident id (`thread_config` in
`services/tracing.py`), so a single incident appears as one grouped timeline
instead of unrelated runs. Individual nodes are labelled via `run_name_config`,
which turns generic UUIDs into `log_analyst [INC-123]`.

Fetch the trace link for an incident:

```bash
curl -s -H "Authorization: Bearer $API_TOKEN" \
  localhost:8000/api/v1/incidents/{incident_id}/trace
```

Returns `{"trace_url": null, "tracing_enabled": "false"}` when tracing is off,
so the endpoint is safe to call in every environment.

---

## 4. Configuration reference

| Variable | Default | Purpose |
|----------|---------|---------|
| `API_USERS` | none | SHA-256 of each token, with a name and role. Make one with `python -m api.security alice approver` |
| `PAGERDUTY_WEBHOOK_SECRET` | none | Checks PagerDuty's signature |
| `DATADOG_WEBHOOK_TOKEN` | none | Must match the `X-Webhook-Token` header set in Datadog |
| `LLM_PROVIDER` | `openai` | `fake` runs offline and deterministically |
| `OPENAI_API_KEY` | — | Required when `LLM_PROVIDER=openai` |
| `LLM_MODEL` | `gpt-4o-mini` | Model name |
| `CHECKPOINT_BACKEND` | `memory` | `postgres` for durable HITL |
| `DATABASE_URL` | — | libpq conninfo; required for Postgres |
| `MEMORY_BACKEND` | follows checkpoint backend | Store backend override |
| `LANGCHAIN_TRACING_V2` | `false` | Enable LangSmith |
| `LANGCHAIN_API_KEY` | — | LangSmith key |
| `LANGCHAIN_PROJECT` | `incident-commander` | LangSmith project |
| `MAX_INVESTIGATION_CYCLES` | `5` | Caps investigate → plan loops |
| `ROLLBACK_ENABLED` | `true` | Kill switch for destructive tools |
| `RECOVERY_MAX_ERROR_RATE_PCT` | `1.0` | Highest error rate that counts as recovered |
| `RECOVERY_CHECKS` | `5` | How often to look after a rollback before giving up |
| `RECOVERY_WAIT_SECONDS` | `30` | Wait between those checks |
| `RUN_TIMEOUT_SECONDS` | `900` | Longest a run may take. Keep it above the slowest rollback plus all recovery checks |
| `ESCALATION_WEBHOOK_URL` | none | Gets `{"text": ...}` when a person has to take over, for example a Slack incoming webhook. Without it, nobody is told |
| `ENVIRONMENT` | `development` | `production` tightens CORS |
| `LOG_LEVEL` | `INFO` | Structured log level |

---

## 5. Tests

```bash
make test              # everything
make test-unit         # fast, isolated
make test-integration  # real graph execution
```

The integration suite covers what unit tests structurally cannot:

| File | Covers |
|------|--------|
| `tests/integration/test_graph_semantics.py` | Fan-out concurrency, reducer merges, interrupt/resume, thread isolation |
| `tests/integration/test_persistence_wiring.py` | Durable vs in-memory graph selection, settings resolution |
| `tests/integration/test_risk_policy.py` | Risk decided in code, executor limited to the approved action |
| `tests/unit/api/test_security.py` | Tokens, roles, webhook signatures, repeated alerts, approving twice |
| `tests/integration/test_graph_routing.py` | Routing decisions and escalation |
| `tests/integration/test_runs.py` | Leaving the stream, failed and stalled runs, evidence, changed plans. Set `TEST_DATABASE_URL` to include the Postgres one |
| `tests/unit/agents/test_executor.py` | A fix counts only if the tool ran and the metrics recovered |

Notable cases worth knowing about:

- **Fan-out is asserted by concurrency, not output.** The real subgraph is built around probes
  that record how many run at once; if LangGraph ever ran the analysts sequentially the
  peak would be 1 and the test fails. Checking only that all four fields were
  populated would pass either way.
- **Resume must not redo work.** After approval the findings count and cycle
  count are asserted unchanged, which is the actual promise of checkpointing.
- **Restart safety.** A second graph object is built over the same checkpointer
  to simulate a process restart, then resumed to completion.
- **The executor guard is the last line of defence.** Compiled without a
  checkpointer there is no interrupt, and the executor raises
  `ApprovalRequiredError` rather than performing an unapproved rollback.

---

## 6. Operational endpoints

| Endpoint | Use |
|----------|-----|
| `GET /health` | Liveness plus the active checkpoint backend |
| `GET /ready` | Readiness |
| `GET /api/v1/incidents/{id}` | Current state, findings, audit trail and result |
| `GET /api/v1/incidents/{id}/history` | Every persisted superstep, oldest first |
| `GET /api/v1/incidents/{id}/trace` | LangSmith link |
| `/ui` | Demo dashboard |
| `/docs` | OpenAPI |

---

## 7. Production checklist

- [ ] `CHECKPOINT_BACKEND=postgres` **and** `DATABASE_URL` set
- [ ] Startup log shows `app.graph_backend backend=postgres durable=True`
- [ ] `LLM_PROVIDER=openai` with a funded key
- [ ] LangSmith tracing enabled
- [ ] `ENVIRONMENT=production` (restricts CORS)
- [ ] `API_USERS` holds one token per person, and only people who may approve are `approver`
- [ ] Webhook secrets set for the alert sources in use
- [ ] HTTPS in front of the API, since tokens travel in a header
- [ ] Real backends implemented behind `tools/base.py` interfaces
- [ ] Idempotency keys honoured by the rollback adapter
- [ ] `ESCALATION_WEBHOOK_URL` set, or nobody hears about an escalation
- [ ] `make test` green in CI
