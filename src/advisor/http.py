"""Hosted mode: the MCP server over Streamable HTTP, behind bearer tokens.

Tokens come from SOLAR_ADVISOR_TOKENS (comma-separated, one per pilot or client, so one can
be revoked without the others). Clients send `Authorization: Bearer <token>`. GET /healthz is
open, for the host's health checks.

SOLAR_ADVISOR_PUBLIC_HOSTS (comma-separated, e.g. "advisor.example.fr") turns on the SDK's
Host-header check for the public name; the localhost check is on by default when binding to
127.0.0.1.
"""

from __future__ import annotations

import hmac
import json
import os
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

from mcp.server.transport_security import TransportSecuritySettings

Scope = MutableMapping[str, Any]
ASGIApp = Callable[[Scope, Callable, Callable], Awaitable[None]]
OPEN_PATHS = {"/healthz", "/admin/nightly"}  # /admin checks its own admin token


def tokens_from_env() -> list[str]:
    raw = os.environ.get("SOLAR_ADVISOR_TOKENS", "")
    return [t.strip() for t in raw.split(",") if t.strip()]


class BearerAuth:
    """Pure ASGI middleware: every HTTP request except OPEN_PATHS needs a known bearer token."""

    def __init__(self, app: ASGIApp, tokens: list[str]):
        if not tokens:
            raise ValueError("BearerAuth needs at least one token")
        self.app = app
        self.tokens = [t.encode() for t in tokens]

    def _ok(self, scope: Scope) -> bool:
        headers = dict(scope.get("headers") or [])
        value = headers.get(b"authorization", b"")
        scheme, _, token = value.partition(b" ")
        if scheme.lower() != b"bearer" or not token:
            return False
        # Compare against every token so timing doesn't reveal which one nearly matched.
        ok = False
        for t in self.tokens:
            ok |= hmac.compare_digest(token.strip(), t)
        return ok

    async def __call__(self, scope: Scope, receive: Callable, send: Callable) -> None:
        if scope["type"] != "http" or scope.get("path") in OPEN_PATHS or self._ok(scope):
            await self.app(scope, receive, send)
            return
        body = json.dumps({"error": "unauthorized",
                           "detail": "Send 'Authorization: Bearer <token>'"}).encode()
        await send({"type": "http.response.start", "status": 401, "headers": [
            (b"content-type", b"application/json"),
            (b"www-authenticate", b'Bearer realm="solar-advisor"'),
            (b"content-length", str(len(body)).encode()),
        ]})
        await send({"type": "http.response.body", "body": body})


def build_app(host: str, tokens: list[str] | None, public_hosts: list[str] | None = None) -> ASGIApp:
    """The Starlette app for `mcp` at /mcp, plus /healthz, wrapped in BearerAuth if tokens are given."""
    from advisor.server import mcp  # /healthz is registered there

    security = None
    if public_hosts:
        security = TransportSecuritySettings(
            allowed_hosts=[*public_hosts, *(f"{h}:*" for h in public_hosts), "127.0.0.1:*", "localhost:*"],
            allowed_origins=[f"https://{h}" for h in public_hosts],
        )
    # Stateless: each request stands alone, so restarts and several instances need no shared session state.
    app = mcp.streamable_http_app(host=host, stateless_http=True, transport_security=security)
    return BearerAuth(app, tokens) if tokens else app


def is_loopback(host: str) -> bool:
    return host in ("127.0.0.1", "localhost", "::1")
