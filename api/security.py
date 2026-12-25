"""Who is calling, and may they do this?

People send a token: ``Authorization: Bearer <token>``. The config holds only the SHA-256 of
each token, so a leaked config can't be used to log in. Plain SHA-256 is enough here because
the tokens are long and random. Passwords would need a slow hash.

Webhooks prove who sent them: PagerDuty signs the body, Datadog sends a shared token.

Nothing is open by default. With no users or no secret configured, every request is refused.

Make a token:  python -m api.security alice approver
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sys
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from incident_commander.core.config import ApiUser, get_settings

_bearer = HTTPBearer(auto_error=False)


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> ApiUser:
    user = get_settings().api_users.get(_digest(credentials.credentials)) if credentials else None
    if user is None:
        raise HTTPException(
            401, "A valid API token is required.", headers={"WWW-Authenticate": "Bearer"}
        )
    return user


async def approver(user: Annotated[ApiUser, Depends(current_user)]) -> ApiUser:
    if user.role != "approver":
        raise HTTPException(403, f"'{user.name}' may look but not approve, edit or close.")
    return user


async def pagerduty_signature(
    request: Request, x_pagerduty_signature: Annotated[str, Header()] = ""
) -> None:
    """Check the HMAC of the raw body. PagerDuty sends several while a secret is being changed."""
    secret = get_settings().pagerduty_webhook_secret
    digest = hmac.new(secret.encode(), await request.body(), hashlib.sha256).hexdigest()
    expected = f"v1={digest}".encode()
    sent = [part.strip().encode() for part in x_pagerduty_signature.split(",")]
    if not secret or not any(hmac.compare_digest(expected, s) for s in sent):
        raise HTTPException(401, "Missing or wrong PagerDuty signature.")


async def datadog_token(x_webhook_token: Annotated[str, Header()] = "") -> None:
    """Datadog's webhook docs describe custom headers but no signature, so use a shared token."""
    expected = get_settings().datadog_webhook_token
    if not expected or not hmac.compare_digest(expected.encode(), x_webhook_token.encode()):
        raise HTTPException(401, "Missing or wrong webhook token.")


if __name__ == "__main__":
    user = ApiUser(name=sys.argv[1], role=sys.argv[2])  # type: ignore[arg-type]
    token = secrets.token_urlsafe(32)
    print(f"Token for {user.name} (shown once): {token}")
    print(f"API_USERS={json.dumps({_digest(token): user.model_dump()})}")
