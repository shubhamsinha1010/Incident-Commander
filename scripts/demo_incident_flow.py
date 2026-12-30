#!/usr/bin/env python3
"""End-to-end demo: PagerDuty alert -> parallel investigation -> HITL pause -> resume.

Run against a live API (Docker Compose starts one for you):

    make demo                       # compose: postgres + api + this script
    API_TOKEN=... PAGERDUTY_WEBHOOK_SECRET=... \\
        python scripts/demo_incident_flow.py --base-url http://localhost:8000

The script exercises the full production path an SRE would hit:

  1. POST a signed PagerDuty v3 webhook, the way PagerDuty sends it.
  2. Poll until the graph pauses itself at the ``human_approval`` interrupt.
  3. Show the diagnosis and the destructive action awaiting sign-off.
  4. Approve it (``update_state`` + resume) and stream the remaining steps.
  5. Print the checkpoint history that proves each step was persisted.

It exits non-zero if the incident does not reach ``resolved``, which makes it
usable as a smoke test in CI as well as a walkthrough.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import os
import sys
import uuid
from typing import Any

import httpx

DEFAULT_BASE_URL = "http://localhost:8000"
API = "/api/v1"


# --------------------------------------------------------------------------- #
#  Console helpers
# --------------------------------------------------------------------------- #

def step(number: int, title: str) -> None:
    print(f"\n\033[1;36m[{number}] {title}\033[0m")


def detail(label: str, value: Any) -> None:
    print(f"    {label:<22} {value}")


def fail(message: str) -> None:
    print(f"\n\033[1;31mFAILED:\033[0m {message}")
    sys.exit(1)


# --------------------------------------------------------------------------- #
#  Demo payload
# --------------------------------------------------------------------------- #

def pagerduty_payload(dedup_key: str) -> dict[str, Any]:
    """A trimmed PagerDuty v3 webhook body for a high-urgency incident."""
    return {
        "event": {
            "event_type": "incident.triggered",
            "resource_type": "incident",
            "data": {
                "id": dedup_key,
                "title": "checkout-api error rate 18% (SLO 5%)",
                "urgency": "high",
                "service": {"id": "PSVC001", "summary": "checkout-api"},
                "body": {
                    "details": (
                        "checkout-api is returning 503s. Error rate 18%, "
                        "p99 latency 2400ms. Started ~15 minutes after the "
                        "most recent deploy."
                    )
                },
            },
        }
    }


# --------------------------------------------------------------------------- #
#  Steps
# --------------------------------------------------------------------------- #

async def wait_for_api(client: httpx.AsyncClient, attempts: int = 60) -> None:
    for _ in range(attempts):
        try:
            resp = await client.get("/health")
            if resp.status_code == 200:
                detail("api", resp.json().get("status", "ok"))
                return
        except httpx.TransportError:
            pass
        await asyncio.sleep(1.0)
    fail("API did not become healthy in time.")


async def trigger_alert(client: httpx.AsyncClient) -> str:
    dedup_key = uuid.uuid4().hex[:8]
    body = json.dumps(pagerduty_payload(dedup_key)).encode()
    secret = os.environ["PAGERDUTY_WEBHOOK_SECRET"].encode()
    signature = hmac.new(secret, body, hashlib.sha256).hexdigest()
    headers = {"X-PagerDuty-Signature": f"v1={signature}", "Content-Type": "application/json"}
    resp = await client.post(f"{API}/webhooks/pagerduty", content=body, headers=headers)
    if resp.status_code != 202:
        fail(f"Webhook rejected: {resp.status_code} {resp.text}")

    created = resp.json().get("incidents_created", [])
    if not created:
        fail("Webhook accepted but created no incidents.")

    incident_id = created[0]
    detail("incident_id", incident_id)
    detail("thread_id", f"{incident_id} (checkpoint save slot)")
    return incident_id


async def wait_for_approval_gate(
    client: httpx.AsyncClient, incident_id: str, attempts: int = 90
) -> dict[str, Any]:
    """Poll until the graph parks itself at the human_approval interrupt."""
    for _ in range(attempts):
        resp = await client.get(f"{API}/incidents/{incident_id}")
        if resp.status_code == 200:
            data = resp.json()
            if data.get("awaiting_approval"):
                return data
            if data.get("status") in {"resolved", "closed", "escalated"}:
                fail(f"Incident finished as '{data['status']}' without pausing for approval.")
        await asyncio.sleep(1.0)
    fail("Incident never reached the approval gate.")
    raise AssertionError("unreachable")


async def approve_and_resume(client: httpx.AsyncClient, incident_id: str, plan_id: str) -> None:
    """Approve action 0 and consume the SSE stream produced while resuming."""
    body = {"action_index": 0, "notes": "Approved by demo on-call engineer.", "plan_id": plan_id}
    async with client.stream(
        "PATCH", f"{API}/incidents/{incident_id}/approve", json=body
    ) as resp:
        # SSE responses are sent as 200; the route's 202 applies to error paths only.
        if resp.status_code not in (200, 202):
            text = await resp.aread()
            fail(f"Approve rejected: {resp.status_code} {text!r}")

        seen: list[str] = []
        async for line in resp.aiter_lines():
            if not line.startswith("data: "):
                continue
            payload = json.loads(line.removeprefix("data: "))
            status = payload.get("status")
            if status and status not in seen:
                seen.append(status)
                detail("resumed ->", status)


async def show_history(client: httpx.AsyncClient, incident_id: str) -> None:
    resp = await client.get(f"{API}/incidents/{incident_id}/history")
    if resp.status_code != 200:
        detail("history", f"unavailable ({resp.status_code})")
        return
    history = resp.json()
    detail("checkpoints saved", len(history))
    for entry in history[-6:]:
        node = entry.get("node", "?")
        status = entry.get("status", "")
        print(f"      step {entry.get('step'):>2}  next={node:<16} status={status}")


# --------------------------------------------------------------------------- #
#  Main
# --------------------------------------------------------------------------- #

async def run_demo(base_url: str) -> None:
    print("\n\033[1mIncident Commander — end-to-end demo\033[0m")
    print(f"Target: {base_url}")

    timeout = httpx.Timeout(10.0, read=180.0)
    headers = {"Authorization": f"Bearer {os.environ['API_TOKEN']}"}
    async with httpx.AsyncClient(base_url=base_url, timeout=timeout, headers=headers) as client:
        step(1, "Waiting for the API")
        await wait_for_api(client)

        step(2, "Sending a mock PagerDuty alert")
        incident_id = await trigger_alert(client)

        step(3, "Agents investigating in parallel (logs, metrics, changes, runbooks)")
        state = await wait_for_approval_gate(client, incident_id)
        detail("status", state["status"])
        detail("diagnosis", state.get("diagnosis", "")[:88])
        detail("confidence", state.get("confidence"))

        step(4, "Graph paused at the human_approval interrupt")
        actions = state.get("proposed_actions", [])
        if not actions:
            fail("Paused for approval but proposed no actions.")
        for index, action in enumerate(actions):
            flag = "DESTRUCTIVE" if action.get("is_destructive") else "safe"
            detail(f"action[{index}]", f"{action.get('action_type')} — {flag}")
            detail("", action.get("description", ""))

        step(5, "Engineer approves — update_state + resume from checkpoint")
        await approve_and_resume(client, incident_id, state["plan_id"])

        step(6, "Final state")
        resp = await client.get(f"{API}/incidents/{incident_id}")
        final = resp.json()
        detail("status", final["status"])
        detail("approved by", final["approved_by"])
        detail("result", (final["execution_result"] or {}).get("result_summary", "none"))

        step(7, "Checkpoint history (durable, replayable)")
        await show_history(client, incident_id)

        if final["status"] != "resolved":
            fail(f"Expected 'resolved', got '{final['status']}'.")

        print("\n\033[1;32mDemo complete — investigated, paused, approved, resolved.\033[0m")
        print(f"Inspect it: {base_url}/ui\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="API base URL")
    args = parser.parse_args()
    missing = [v for v in ("API_TOKEN", "PAGERDUTY_WEBHOOK_SECRET") if not os.environ.get(v)]
    if missing:
        parser.error(f"set {' and '.join(missing)} to the values the API was started with")
    asyncio.run(run_demo(args.base_url.rstrip("/")))


if __name__ == "__main__":
    main()
