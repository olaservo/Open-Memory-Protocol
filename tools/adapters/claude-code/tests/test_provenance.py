"""Who a write is attributed to (runtime 3.3)."""

from __future__ import annotations

import pytest

from claude_code_adapter.store import ClaudeMemoryStore

REACHY = {"agent": "agent:reachy", "human": "user:ola"}


@pytest.fixture
def store(tmp_path):
    s = ClaudeMemoryStore(tmp_path, origin="test-origin")
    s.ensure_dirs()
    return s


def provenance(store, identifier):
    return store.lookup(identifier)["results"][0]["memory"]["provenance"]


def test_principal_is_the_author(store):
    r = store.remember("Resources are read by URI.", principal=REACHY)
    assert provenance(store, r["identifier"]) == [
        {"id": "agent:reachy", "kind": "agent", "contribution": "authored", "at": provenance(store, r["identifier"])[0]["at"]}
    ]
    assert "ignored" not in r


def test_hint_for_own_human_is_kept_in_order(store):
    r = store.remember(
        "Resources are read by URI.",
        principal=REACHY,
        provenance_hint=[
            {"id": "user:ola", "contribution": "approved"},
            {"id": "user:ola", "contribution": "instructed"},
        ],
    )
    entries = provenance(store, r["identifier"])
    assert [(e["id"], e["kind"], e["contribution"]) for e in entries] == [
        ("user:ola", "human", "instructed"),
        ("agent:reachy", "agent", "authored"),
        ("user:ola", "human", "approved"),
    ]


def test_hint_naming_someone_else_is_ignored(store):
    r = store.remember(
        "x",
        principal=REACHY,
        provenance_hint=[{"id": "user:mallory", "contribution": "edited"}, {"id": "user:ola", "contribution": "verified"}],
    )
    assert r["ignored"] == ["provenance_hint:user:mallory:edited", "provenance_hint:user:ola:verified"]
    assert [e["id"] for e in provenance(store, r["identifier"])] == ["agent:reachy"]


def test_without_principal_the_store_is_author_and_hints_are_ignored(store):
    r = store.remember("x", provenance_hint=[{"id": "user:ola", "contribution": "instructed"}])
    assert r["ignored"] == ["provenance_hint:user:ola:instructed"]
    entries = provenance(store, r["identifier"])
    assert [(e["id"], e["kind"]) for e in entries] == [("test-origin", "system")]


def test_revision_appends_the_reviser(store):
    r = store.remember("first", principal={"agent": "agent:claude-code", "human": "user:ola"})
    u = store.remember("second", identifier=r["identifier"], supersedes=[r["rev"]], principal=REACHY)
    assert u["outcome"] == "updated"
    assert [e["id"] for e in provenance(store, r["identifier"])] == ["agent:claude-code", "agent:reachy"]
