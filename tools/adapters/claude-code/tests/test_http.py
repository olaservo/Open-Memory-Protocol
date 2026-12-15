"""Streamable HTTP with per-client bearer tokens and a Host check."""

from __future__ import annotations

import json

import pytest
from starlette.testclient import TestClient

from claude_code_adapter.http_app import Client, build_http_app, load_clients
from claude_code_adapter.server import create_mcp

REACHY = Client(token="r" * 40, agent="agent:reachy", human="user:ola")
CLAUDE = Client(token="c" * 40, agent="agent:claude-code", human="user:ola")
HOST = "127.0.0.1:3040"


@pytest.fixture
def setup(tmp_path):
    clients = [REACHY, CLAUDE]
    mcp = create_mcp(tmp_path, origin="test-origin", clients=clients)
    app = build_http_app(mcp, clients, [HOST], json_response=True)
    with TestClient(app, base_url=f"http://{HOST}") as client:
        yield client, mcp._omp_store


def rpc(client, method, params=None, *, token=REACHY.token, session=None, id=1, host=HOST):
    headers = {
        "content-type": "application/json",
        "accept": "application/json, text/event-stream",
        "host": host,
    }
    if token:
        headers["authorization"] = f"Bearer {token}"
    if session:
        headers["mcp-session-id"] = session
        headers["mcp-protocol-version"] = "2025-11-25"
    body = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if id is not None:
        body["id"] = id
    return client.post("/mcp", content=json.dumps(body), headers=headers)


def initialize(client, token=REACHY.token):
    r = rpc(client, "initialize", {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    }, token=token)
    assert r.status_code == 200, r.text
    session = r.headers.get("mcp-session-id")
    rpc(client, "notifications/initialized", token=token, session=session, id=None)
    return session


def call_tool(client, session, name, arguments, token=REACHY.token):
    r = rpc(client, "tools/call", {"name": name, "arguments": arguments}, token=token, session=session, id=2)
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    return result.get("structuredContent") or json.loads(result["content"][0]["text"])


def test_no_token_is_refused(setup):
    client, _ = setup
    r = rpc(client, "initialize", token=None)
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"


def test_wrong_token_is_refused(setup):
    client, _ = setup
    assert rpc(client, "initialize", token="x" * 40).status_code == 401


def test_unknown_host_is_refused(setup):
    client, _ = setup
    r = rpc(client, "initialize", host="evil.example:3040")
    assert r.status_code in (400, 403, 421)


def test_token_decides_the_author(setup):
    client, store = setup
    session = initialize(client)
    receipt = call_tool(client, session, "omp_remember", {
        "body": "Resources are read by URI.",
        "provenance_hint": [
            {"id": "user:ola", "contribution": "instructed"},
            {"id": "user:mallory", "contribution": "edited"},
        ],
    })
    assert receipt["outcome"] == "created"
    assert receipt["ignored"] == ["provenance_hint:user:mallory:edited"]
    entries = store.lookup(receipt["identifier"])["results"][0]["memory"]["provenance"]
    assert [(e["id"], e["contribution"]) for e in entries] == [("user:ola", "instructed"), ("agent:reachy", "authored")]


def test_each_client_is_recorded_as_itself(setup):
    client, store = setup
    session = initialize(client, token=CLAUDE.token)
    receipt = call_tool(client, session, "omp_remember", {"body": "x"}, token=CLAUDE.token)
    entries = store.lookup(receipt["identifier"])["results"][0]["memory"]["provenance"]
    assert [e["id"] for e in entries] == ["agent:claude-code"]


def test_clients_file_rules(tmp_path):
    def write(clients):
        p = tmp_path / "clients.json"
        p.write_text(json.dumps({"clients": clients}), encoding="utf-8")
        return p

    good = write([{"token": "a" * 32, "agent": "agent:a", "human": "user:ola"}])
    assert load_clients(good) == [Client(token="a" * 32, agent="agent:a", human="user:ola")]
    with pytest.raises(ValueError, match="shorter"):
        load_clients(write([{"token": "short", "agent": "agent:a"}]))
    with pytest.raises(ValueError, match="share a token"):
        load_clients(write([{"token": "a" * 32, "agent": "agent:a"}, {"token": "a" * 32, "agent": "agent:b"}]))
    with pytest.raises(ValueError, match="share an agent"):
        load_clients(write([{"token": "a" * 32, "agent": "agent:a"}, {"token": "b" * 32, "agent": "agent:a"}]))
    with pytest.raises(ValueError, match="no clients"):
        load_clients(write([]))
