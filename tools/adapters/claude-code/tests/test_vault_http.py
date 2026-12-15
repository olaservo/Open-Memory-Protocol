"""The vault server over HTTP: who a token is decides where saves go and who may forget."""

from __future__ import annotations

import logging

import pytest
from starlette.testclient import TestClient

from claude_code_adapter.http_app import Client, build_http_app
from claude_code_adapter.vault import VaultStore
from claude_code_adapter.vault_server import create_vault_mcp
from test_http import HOST, call_tool, initialize

CLAUDE = Client(token="c" * 40, agent="agent:claude-code", human="user:ola", can_forget=True)
REACHY = Client(token="r" * 40, agent="agent:reachy", human="user:ola", needs_approval=True)


@pytest.fixture
def setup(tmp_path):
    clients = [CLAUDE, REACHY]
    store = VaultStore(
        tmp_path,
        origin="test-vault",
        file_editor="user:ola",
        approval_agents={c.agent for c in clients if c.needs_approval},
        forget_agents={c.agent for c in clients if c.can_forget},
        quiet_seconds=0,
    )
    app = build_http_app(create_vault_mcp(store, clients=clients), clients, [HOST], json_response=True)
    with TestClient(app, base_url=f"http://{HOST}") as client:
        yield client, store


def test_claude_saves_to_memories_and_reachy_recalls(setup, caplog):
    client, store = setup
    caplog.set_level(logging.INFO, logger="claude_code_adapter.vault_server")
    s = initialize(client, token=CLAUDE.token)
    saved = call_tool(client, s, "omp_remember", {
        "body": "MCP resources are read by URI.",
        "title": "MCP resources are read by URI",
        "source": "book://9798341639553/ch05.html#server_primitives",
        "source_title": "AI Agents with MCP, ch. 5, Using Server Primitives",
    }, token=CLAUDE.token)
    assert saved["path"].startswith("memories/")

    r = initialize(client, token=REACHY.token)
    hits = call_tool(client, r, "omp_recall", {"query": "resources"}, token=REACHY.token)["results"]
    assert hits[0]["source_title"] == "AI Agents with MCP, ch. 5, Using Server Primitives"
    full = call_tool(client, r, "omp_lookup", {"identifier": saved["identifier"]}, token=REACHY.token)
    assert full["results"][0]["memory"]["saved_by"] == "agent:claude-code"
    calls = [rec.getMessage() for rec in caplog.records]
    assert "omp_remember from agent:claude-code" in calls and "omp_recall from agent:reachy" in calls


def test_reachy_saves_are_proposals(setup):
    client, store = setup
    r = initialize(client, token=REACHY.token)
    saved = call_tool(client, r, "omp_remember", {"body": "Tools are called by the model."}, token=REACHY.token)
    assert saved["status"] == "proposed" and saved["path"].startswith("inbox/")
    assert call_tool(client, r, "omp_recall", {"query": "tools"}, token=REACHY.token)["results"] == []


def test_only_claude_may_forget(setup):
    client, store = setup
    c = initialize(client, token=CLAUDE.token)
    saved = call_tool(client, c, "omp_remember", {"body": "x y z"}, token=CLAUDE.token)
    r = initialize(client, token=REACHY.token)
    denied = call_tool(client, r, "omp_forget", {"identifier": saved["identifier"]}, token=REACHY.token)
    assert denied["reason"] == "forbidden"
    done = call_tool(client, c, "omp_forget", {"identifier": saved["identifier"]}, token=CLAUDE.token)
    assert done["outcome"] == "forgotten"


def test_info_names_the_caller_and_a_hint_with_that_id_is_kept(setup):
    client, store = setup
    c = initialize(client, token=CLAUDE.token)
    info = call_tool(client, c, "omp_info", {}, token=CLAUDE.token)
    assert info["caller"]["agent"] == "agent:claude-code" and info["caller"]["human"] == "user:ola"
    saved = call_tool(client, c, "omp_remember", {
        "body": "Hints name the human by id.",
        "provenance_hint": [{"id": info["caller"]["human"], "contribution": "instructed"}],
    }, token=CLAUDE.token)
    assert "ignored" not in saved
    m = call_tool(client, c, "omp_lookup", {"identifier": saved["identifier"]}, token=CLAUDE.token)
    assert [p["contribution"] for p in m["results"][0]["memory"]["provenance"]] == ["instructed", "authored"]
