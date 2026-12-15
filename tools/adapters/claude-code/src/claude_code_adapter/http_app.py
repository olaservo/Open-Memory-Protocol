"""Streamable HTTP transport with one bearer token per client.

Each token names the agent that uses it and the human that agent acts for.
The server records the agent as the author of what it writes (runtime 3.3).
"""

from __future__ import annotations

import hmac
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from starlette.types import ASGIApp, Receive, Scope, Send

MIN_TOKEN_LENGTH = 32


@dataclass(frozen=True)
class Client:
    token: str
    agent: str
    human: str | None = None
    needs_approval: bool = False  # vault mode: saves wait in inbox/
    can_forget: bool = False  # vault mode: may call omp_forget

    def principal(self) -> dict[str, str]:
        p = {"agent": self.agent}
        if self.human:
            p["human"] = self.human
        return p


def load_clients(path: str | Path) -> list[Client]:
    """Read `{"clients": [{"token", "agent", "human"?, "needs_approval"?, "can_forget"?}, ...]}`."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    clients = []
    for entry in data.get("clients", []):
        token = entry.get("token", "")
        agent = entry.get("agent", "")
        if len(token) < MIN_TOKEN_LENGTH:
            raise ValueError(f"token for {agent or '?'} is shorter than {MIN_TOKEN_LENGTH} characters")
        if not agent:
            raise ValueError("every client needs an agent id")
        clients.append(Client(
            token=token,
            agent=agent,
            human=entry.get("human"),
            needs_approval=bool(entry.get("needs_approval", False)),
            can_forget=bool(entry.get("can_forget", False)),
        ))
    if not clients:
        raise ValueError(f"no clients in {path}")
    if len({c.token for c in clients}) != len(clients):
        raise ValueError("two clients share a token")
    if len({c.agent for c in clients}) != len(clients):
        raise ValueError("two clients share an agent id; approval and forget rights are per agent")
    return clients


def client_for_authorization(clients: list[Client], authorization: str | None) -> Client | None:
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    for c in clients:
        if hmac.compare_digest(c.token.encode(), token.strip().encode()):
            return c
    return None


def principal_from_headers(clients: list[Client], headers: Mapping[str, str] | None) -> dict[str, str] | None:
    if headers is None:
        return None
    lowered = {k.lower(): v for k, v in headers.items()}
    client = client_for_authorization(clients, lowered.get("authorization"))
    return client.principal() if client else None


class BearerTokenMiddleware:
    """Refuse HTTP requests without a known bearer token."""

    def __init__(self, app: ASGIApp, clients: list[Client]):
        self.app = app
        self.clients = clients

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        if client_for_authorization(self.clients, headers.get("authorization")) is None:
            body = json.dumps({"error": "unauthorized"}).encode()
            await send({
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"www-authenticate", b"Bearer"),
                    (b"content-length", str(len(body)).encode()),
                ],
            })
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)


def build_http_app(mcp: Any, clients: list[Client], allowed_hosts: list[str], *, json_response: bool = False) -> ASGIApp:
    """The MCP endpoint at /mcp, behind the Host check and the token check."""
    from mcp.server.transport_security import TransportSecuritySettings

    security = TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=allowed_hosts)
    app = mcp.streamable_http_app(transport_security=security, json_response=json_response)
    return BearerTokenMiddleware(app, clients)
