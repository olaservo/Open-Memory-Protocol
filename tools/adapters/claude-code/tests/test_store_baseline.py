"""Behaviour of the store at 9a13fb6, before the Obsidian vault changes.

Later commits change some of these on purpose. Those tests move with them.
"""

from __future__ import annotations

import hashlib
import re
import uuid

import pytest

from claude_code_adapter.frontmatter import split_frontmatter
from claude_code_adapter.store import ClaudeMemoryStore

BOOK = "book://9798341639553/ch05.html#server_primitives"


@pytest.fixture
def store(tmp_path):
    s = ClaudeMemoryStore(tmp_path, origin="test-origin")
    s.ensure_dirs()
    return s


def save(store, body="MCP resources are read by URI.", **kw):
    receipt = store.remember(body, title=kw.pop("title", "Resources"), **kw)
    assert receipt["outcome"] == "created", receipt
    return receipt


def memory(store, identifier):
    result = store.lookup(identifier)
    assert "results" in result, result
    return result["results"][0]["memory"]


def test_create_mints_lowercase_uuid_and_rev(store):
    r = save(store)
    assert str(uuid.UUID(r["identifier"])) == r["identifier"]
    assert re.fullmatch(r"[0-9a-f]{8}", r["rev"])


def test_create_writes_required_fields_to_front_matter(store):
    r = save(store)
    text = (store.memory_dir / r["path"]).read_text(encoding="utf-8")
    fm, body = split_frontmatter(text)
    for field in ("identifier", "rev", "media_type", "created_at"):
        assert fm.get(field), field
    assert fm["media_type"] == "text/markdown"
    assert body.strip() == "MCP resources are read by URI."


def test_file_is_named_after_identifier_without_path(store):
    r = save(store)
    assert r["path"] == f"{r['identifier']}.md"


def test_lookup_returns_current_body_and_rev(store):
    r = save(store)
    m = memory(store, r["identifier"])
    assert m["body"].strip() == "MCP resources are read by URI."
    assert m["rev"] == r["rev"]


def test_revise_with_current_rev(store):
    r = save(store)
    u = store.remember("Resources are read by URI, tools are called.", identifier=r["identifier"], supersedes=[r["rev"]])
    assert u["outcome"] == "updated"
    assert u["rev"] != r["rev"]
    m = memory(store, r["identifier"])
    assert m["ancestors"] == [r["rev"]]
    assert {"target": r["identifier"], "rel": "supersedes", "rev": r["rev"]} in m["links"]


def test_revise_with_stale_rev_is_rejected(store):
    r = save(store)
    store.remember("second", identifier=r["identifier"], supersedes=[r["rev"]])
    stale = store.remember("third", identifier=r["identifier"], supersedes=[r["rev"]])
    assert stale["outcome"] == "rejected"
    assert stale["reason"] == "stale"


def test_revise_needs_supersedes(store):
    r = save(store)
    out = store.remember("second", identifier=r["identifier"])
    assert out == {"outcome": "rejected", "reason": "invalid", "identifier": r["identifier"], "detail": "supersedes required with identifier"}


def test_revise_unknown_identifier_is_rejected(store):
    out = store.remember("x", identifier=str(uuid.uuid4()), supersedes=["00000000"])
    assert out["reason"] == "unknown_identifier"


def test_lookup_of_earlier_rev_is_not_found(store):
    r = save(store)
    store.remember("second", identifier=r["identifier"], supersedes=[r["rev"]])
    assert store.lookup(r["identifier"], rev=r["rev"])["error"] == "not_found"


def test_head_has_one_supersedes_link_to_its_parent(store):
    r = save(store)
    u1 = store.remember("second", identifier=r["identifier"], supersedes=[r["rev"]])
    store.remember("third", identifier=r["identifier"], supersedes=[u1["rev"]])
    m = memory(store, r["identifier"])
    supersedes = [link["rev"] for link in m["links"] if link["rel"] == "supersedes"]
    assert supersedes == [u1["rev"]]
    assert m["ancestors"] == [u1["rev"], r["rev"]]


def test_supported_by_link_survives_save_and_load(store):
    link = {"rel": "supported_by", "type": "url", "target": BOOK}
    r = save(store, links=[link])
    assert link in memory(store, r["identifier"])["links"]


def test_recall_finds_by_title_and_body(store):
    r = save(store, title="Resources and URIs")
    save(store, body="Prompts are templates.", title="Prompts")
    hits = store.recall("URIs")["results"]
    assert hits and hits[0]["memory"]["identifier"] == r["identifier"]


def test_forget_leaves_tombstone_and_blocks_revision(store):
    r = save(store)
    out = store.forget(r["identifier"])
    assert out["outcome"] == "forgotten"
    assert not (store.memory_dir / r["path"]).exists()
    assert store.lookup(r["identifier"])["error"] == "not_found"
    again = store.remember("back", identifier=r["identifier"], supersedes=[r["rev"]])
    assert again["reason"] == "forgotten"
    tombstones = store.export_all()["tombstones"]
    assert [t["identifier"] for t in tombstones] == [r["identifier"]]
    assert "rev" not in tombstones[0] and "checksum" not in tombstones[0]


def test_memory_index_is_written_and_not_a_memory(store):
    r = save(store)
    index = store.memory_dir / "MEMORY.md"
    assert r["identifier"] in index.read_text(encoding="utf-8") or r["path"] in index.read_text(encoding="utf-8")
    assert [m.identifier for m in store.load_all()] == [r["identifier"]]


def test_every_other_markdown_file_is_a_memory(store):
    (store.memory_dir / "memory-format.md").write_text("# Memory format\n", encoding="utf-8")
    assert len(store.load_all()) == 1


def test_checksum_matches_spec_without_scope(store):
    r = save(store, body="Body without newline")
    fm, _ = split_frontmatter((store.memory_dir / r["path"]).read_text(encoding="utf-8"))
    lines = [fm["identifier"], fm["created_at"], fm["updated_at"], fm["media_type"]]
    expected = hashlib.sha256(("\n".join(lines) + "\n" + "Body without newline").encode()).hexdigest()
    assert fm["checksum"] == f"sha256:{expected}"


def test_unquoted_timestamps_stay_strings(store):
    (store.memory_dir / "hand.md").write_text(
        "---\nidentifier: 7d3f0c1a-1b2c-4d5e-8f90-123456789abc\ncreated_at: 2026-12-14T17:00:00Z\n---\nBody\n",
        encoding="utf-8",
    )
    assert memory(store, "7d3f0c1a-1b2c-4d5e-8f90-123456789abc")["created_at"] == "2026-12-14T17:00:00Z"


def test_body_keeps_indentation_and_checksum_covers_served_body(store):
    body = "    indented first line\n\nsecond paragraph"
    r = save(store, body=body)
    path = store.memory_dir / r["path"]
    path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n") + b"\r\n")
    m = memory(store, r["identifier"])
    assert m["body"] == body
    fm, _ = split_frontmatter(path.read_text(encoding="utf-8"))
    loaded = store.load_one_by_id(r["identifier"])
    assert loaded.checksum == fm["checksum"]


def test_text_values_round_trip(store):
    r = save(store, body="Note: true is a word here.", title="Resources: read by URI", tags=["true", "topic/mcp"])
    m = memory(store, r["identifier"])
    assert m["title"] == "Resources: read by URI"
    assert m["tags"] == ["true", "topic/mcp"]
    assert m["body"].strip() == "Note: true is a word here."
