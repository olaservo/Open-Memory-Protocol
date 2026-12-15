"""The Obsidian vault store."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time

import pytest

from claude_code_adapter.vault import VaultBusy, VaultStore, WriterLock, parse_note

BOOK = "book://9798341639553/ch05.html#server_primitives"
BOOK_TITLE = "AI Agents with MCP, ch. 5, Using Server Primitives"
CLAUDE = {"agent": "agent:claude-code", "human": "user:ola"}
REACHY = {"agent": "agent:reachy", "human": "user:ola"}


def make(tmp_path, **kw):
    kw.setdefault("file_editor", "user:ola")
    kw.setdefault("approval_agents", {"agent:reachy"})
    kw.setdefault("quiet_seconds", 0)
    return VaultStore(tmp_path, origin="test-vault", **kw)


@pytest.fixture
def vault(tmp_path):
    return make(tmp_path)


def save(vault, body="MCP resources are read by URI.", principal=CLAUDE, **kw):
    kw.setdefault("title", "MCP resources are read by URI")
    kw.setdefault("source", BOOK)
    kw.setdefault("source_title", BOOK_TITLE)
    r = vault.remember(body, principal=principal, **kw)
    assert r["outcome"] == "created", r
    return r


def note(vault, receipt):
    return vault.vault / receipt["path"]


def props(path):
    return parse_note(path.read_bytes().decode("utf-8"))


def current(vault, identifier, **kw):
    out = vault.lookup(identifier, **kw)
    assert "results" in out, out
    return out["results"][0]["memory"]


def edit_body(path, new_body):
    text = path.read_bytes().decode("utf-8")
    head, _, _ = text.partition("\n---\n")
    path.write_bytes(f"{head}\n---\n{new_body}\n".encode("utf-8"))


# ---------------------------------------------------------------- saving


def test_save_writes_flat_properties_under_memories(vault):
    r = save(vault, tags=["omp-memory", "topic/mcp"])
    assert r["path"] == "memories/mcp-resources-are-read-by-uri.md"
    fm, body = props(note(vault, r))
    assert list(fm) == ["identifier", "rev", "media_type", "title", "created_at", "source", "source_title", "saved_by", "tags"]
    assert fm["identifier"] == r["identifier"] and fm["rev"] == r["rev"]
    assert re.fullmatch(r"[0-9a-f]{16}", r["rev"])
    assert fm["saved_by"] == "agent:claude-code"
    assert fm["source"] == BOOK and fm["source_title"] == BOOK_TITLE
    assert body == "MCP resources are read by URI."


def test_lookup_joins_note_and_state(vault):
    r = save(vault, provenance_hint=[{"id": "user:ola", "contribution": "instructed"}])
    m = current(vault, r["identifier"])
    assert m["source"] == BOOK and m["source_title"] == BOOK_TITLE
    assert {"rel": "supported_by", "type": "url", "target": BOOK, "title": BOOK_TITLE} in m["links"]
    assert [(p["id"], p["contribution"]) for p in m["provenance"]] == [("user:ola", "instructed"), ("agent:claude-code", "authored")]
    assert m["media_type"] == "text/markdown"
    assert "checksum" not in m


def test_source_can_come_from_links(vault):
    r = vault.remember("x", title="t", principal=CLAUDE, links=[{"rel": "supported_by", "type": "url", "target": BOOK, "title": BOOK_TITLE}])
    fm, _ = props(note(vault, r))
    assert fm["source"] == BOOK and fm["source_title"] == BOOK_TITLE


def test_file_names_do_not_clash(vault):
    a = save(vault)
    b = save(vault, body="Another body.")
    assert a["path"] != b["path"] and b["path"].startswith("memories/mcp-resources-are-read-by-uri-")


def test_path_is_ignored(vault):
    r = save(vault, path="../elsewhere.md")
    assert r["path"].startswith("memories/")
    assert "path" in r["ignored"]


def test_checksum_follows_spec(vault):
    r = save(vault)
    rec = vault.export_all()["memories"][0]
    fm, body = props(note(vault, r))
    blob = f"{fm['identifier']}\n{fm['created_at']}\n{fm['media_type']}\n{body}"
    assert rec["checksum"] == "sha256:" + hashlib.sha256(blob.encode()).hexdigest()


def test_text_values_round_trip(vault):
    r = save(vault, body="true", title="Resources: read by URI", tags=["true", "2026-12-14"])
    fm, body = props(note(vault, r))
    assert fm["title"] == "Resources: read by URI"
    assert fm["tags"] == ["true", "2026-12-14"]
    assert isinstance(fm["created_at"], str) and fm["created_at"].endswith("Z")
    assert body == "true"
    assert vault.scan() is False


# -------------------------------------------------------------- revising


def test_revise_with_current_rev_and_one_supersedes_link(vault):
    r = save(vault)
    u1 = vault.remember("second", identifier=r["identifier"], supersedes=[r["rev"]], principal=CLAUDE)
    u2 = vault.remember("third", identifier=r["identifier"], supersedes=[u1["rev"]], principal=CLAUDE)
    m = current(vault, r["identifier"])
    assert m["rev"] == u2["rev"] and m["ancestors"] == [u1["rev"], r["rev"]]
    assert [l["rev"] for l in m["links"] if l["rel"] == "supersedes"] == [u1["rev"]]
    assert m["source"] == BOOK
    assert props(note(vault, r))[1] == "third"


def test_stale_revise_is_rejected(vault):
    r = save(vault)
    vault.remember("second", identifier=r["identifier"], supersedes=[r["rev"]], principal=CLAUDE)
    out = vault.remember("third", identifier=r["identifier"], supersedes=[r["rev"]], principal=CLAUDE)
    assert out["outcome"] == "rejected" and out["reason"] == "stale"


def test_revise_after_an_obsidian_edit_is_stale(vault):
    r = save(vault)
    edit_body(note(vault, r), "Edited in Obsidian.")
    out = vault.remember("agent text", identifier=r["identifier"], supersedes=[r["rev"]], principal=CLAUDE)
    assert out["reason"] == "stale"
    assert current(vault, r["identifier"])["body"] == "Edited in Obsidian."


def test_revise_keeps_other_properties_people_added(vault):
    r = save(vault)
    path = note(vault, r)
    text = path.read_text(encoding="utf-8").replace("---\nMCP", "aliases:\n- resources\n---\nMCP")
    path.write_bytes(text.encode("utf-8"))
    vault.scan()
    vault.remember("second", identifier=r["identifier"], supersedes=[r["rev"]], principal=CLAUDE)
    assert props(path)[0]["aliases"] == ["resources"]


# ------------------------------------------------------- edits in Obsidian


def test_body_edit_is_a_new_revision_with_editor(vault):
    r = save(vault)
    edit_body(note(vault, r), "Resources are read by URI. Tools are called.")
    assert vault.scan() is True
    m = current(vault, r["identifier"])
    assert m["rev"] != r["rev"] and m["ancestors"] == [r["rev"]]
    assert [l["rev"] for l in m["links"] if l["rel"] == "supersedes"] == [r["rev"]]
    assert m["provenance"][-1]["id"] == "user:ola" and m["provenance"][-1]["contribution"] == "edited"
    assert m["edited_by"] == "user:ola" and m["saved_by"] == "agent:claude-code"
    assert vault.scan() is False
    assert current(vault, r["identifier"])["rev"] == m["rev"]


def test_write_back_updates_properties_and_keeps_body_bytes(vault):
    r = save(vault)
    path = note(vault, r)
    edit_body(path, "Line one  \r\nLine two")
    before = path.read_bytes().split(b"\n---\n", 1)[1]
    vault.scan()
    fm, _ = props(path)
    m = current(vault, r["identifier"])
    assert fm["rev"] == m["rev"] and fm["ancestors"] == [r["rev"]] and fm["edited_by"] == "user:ola"
    assert fm["updated_at"] == m["updated_at"]
    assert path.read_bytes().split(b"\n---\n", 1)[1] == before


def test_edit_is_recorded_once_the_note_is_quiet(tmp_path):
    vault = make(tmp_path, quiet_seconds=3600)
    r = save(vault)
    path = note(vault, r)
    for text in ("Typ", "Typing", "Typing done."):
        edit_body(path, text)
        vault.scan()
    assert props(path)[0]["rev"] == r["rev"]
    assert current(vault, r["identifier"])["rev"] == r["rev"]
    old = time.time() - 7200
    os.utime(path, (old, old))
    vault.scan()
    m = current(vault, r["identifier"])
    assert m["body"] == "Typing done." and m["ancestors"] == [r["rev"]]
    assert props(path)[0]["rev"] == m["rev"]


def test_edit_without_file_editor_adds_no_provenance(tmp_path):
    vault = make(tmp_path, file_editor=None)
    r = save(vault)
    edit_body(note(vault, r), "Changed.")
    m = current(vault, r["identifier"])
    assert [p["contribution"] for p in m["provenance"]] == ["authored"]
    assert "edited_by" not in m and "edited_by" not in props(note(vault, r))[0]


def test_title_and_source_edits_are_revisions(vault):
    r = save(vault)
    path = note(vault, r)
    path.write_bytes(path.read_bytes().replace(b"MCP resources are read by URI\"", b"Resources use URIs\""))
    vault.scan()
    m = current(vault, r["identifier"])
    assert m["title"] == "Resources use URIs" and m["rev"] != r["rev"]


def test_line_endings_and_trailing_newlines_are_not_edits(vault):
    r = save(vault)
    path = note(vault, r)
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n") + b"\r\n\r\n")
    assert vault.scan() is False
    assert current(vault, r["identifier"])["rev"] == r["rev"]


def test_server_property_typo_is_repaired_without_a_revision(vault):
    r = save(vault)
    path = note(vault, r)
    path.write_bytes(path.read_bytes().replace(r["rev"].encode(), b"0000"))
    vault.scan()
    assert props(path)[0]["rev"] == r["rev"]
    assert current(vault, r["identifier"])["rev"] == r["rev"]


def test_revert_gets_a_new_rev(vault):
    r = save(vault)
    path = note(vault, r)
    edit_body(path, "Changed.")
    vault.scan()
    edit_body(path, "MCP resources are read by URI.")
    vault.scan()
    m = current(vault, r["identifier"])
    assert m["body"] == "MCP resources are read by URI."
    assert m["rev"] != r["rev"] and len(m["ancestors"]) == 2


def test_earlier_rev_is_served_from_history(vault):
    r = save(vault)
    edit_body(note(vault, r), "Changed.")
    vault.scan()
    old = current(vault, r["identifier"], rev=r["rev"])
    assert old["body"] == "MCP resources are read by URI." and old["rev"] == r["rev"]
    assert old["current_rev"] != r["rev"]


def test_export_with_history_has_every_revision(vault):
    r = save(vault)
    edit_body(note(vault, r), "Changed.")
    out = vault.export_all(history=True)
    assert out["manifest"]["selection"] == "history"
    assert len({m["rev"] for m in out["memories"]}) == 2


# ------------------------------------------------------- notes by hand


def test_handwritten_note_is_adopted(vault):
    path = vault.vault / "memories" / "My own note.md"
    path.write_text("Prompts are templates the user picks.\n", encoding="utf-8")
    vault.scan()
    fm, body = props(path)
    assert fm["title"] == "My own note" and fm["saved_by"] == "user:ola"
    assert body == "Prompts are templates the user picks."
    assert vault.recall("templates")["results"][0]["identifier"] == fm["identifier"]
    assert vault.scan() is False


def test_handwritten_note_waits_while_typing(tmp_path):
    vault = make(tmp_path, quiet_seconds=3600)
    path = vault.vault / "memories" / "Untitled.md"
    path.write_text("Half a thought", encoding="utf-8")
    vault.scan()
    assert "identifier" not in props(path)[0]
    assert vault.recall("thought")["results"] == []


def test_note_with_identifier_and_no_state_is_adopted(tmp_path):
    first = make(tmp_path / "a")
    r = save(first)
    other = make(tmp_path / "b")
    target = other.vault / "memories" / "copied.md"
    target.write_bytes(note(first, r).read_bytes())
    other.scan()
    m = current(other, r["identifier"])
    assert m["ancestors"] == [r["rev"]] and m["rev"] != r["rev"]
    assert "provenance" not in m


def test_rename_keeps_the_memory(vault):
    r = save(vault)
    path = note(vault, r)
    path.rename(vault.vault / "memories" / "renamed.md")
    vault.scan()
    m = current(vault, r["identifier"])
    assert m["rev"] == r["rev"] and m["path"] == "memories/renamed.md"


def test_missing_note_is_listed_not_forgotten(vault):
    r = save(vault)
    path = note(vault, r)
    data = path.read_bytes()
    path.unlink()
    assert vault.recall("resources")["results"] == []
    assert r["identifier"] in vault.info()["missing"][0]
    assert vault.export_all()["tombstones"] == []
    path.write_bytes(data)
    assert current(vault, r["identifier"])["rev"] == r["rev"]


def test_unparseable_note_is_reported_and_last_good_revision_served(vault):
    r = save(vault)
    path = note(vault, r)
    path.write_bytes(path.read_bytes().replace(b"title:", b"title: [unclosed", 1))
    info = vault.info()
    assert info["problems"] and info["problems"][0]["path"] == r["path"]
    assert info["missing"] == []
    assert current(vault, r["identifier"])["body"] == "MCP resources are read by URI."


def test_copy_with_same_identifier_is_reported(vault):
    r = save(vault)
    (vault.vault / "memories" / "copy.md").write_bytes(note(vault, r).read_bytes())
    problems = vault.info()["problems"]
    assert problems == [{"path": "memories/copy.md", "problem": f"same identifier as {r['path']}; copy ignored"}]


def test_other_files_are_not_memories(vault):
    (vault.vault / "memory-format.md").write_text("# Format\n", encoding="utf-8")
    (vault.vault / "Memories.base").write_text("views: []\n", encoding="utf-8")
    save(vault)
    assert vault.info()["memories"] == 1
    assert "MCP resources are read by URI" in (vault.vault / "MEMORY.md").read_text(encoding="utf-8")


# ------------------------------------------------------------- approval


def test_reachy_saves_wait_in_inbox(vault):
    r = save(vault, principal=REACHY)
    assert r["path"].startswith("inbox/") and r["status"] == "proposed"
    assert props(note(vault, r))[0]["status"] == "proposed"
    assert vault.recall("resources")["results"] == []
    assert vault.lookup(r["identifier"]) == {"error": "not_found"}
    assert vault.recall("resources", include_proposals=True)["results"][0]["status"] == "proposed"


def test_moving_a_proposal_into_memories_records_approval(vault):
    r = save(vault, principal=REACHY)
    path = note(vault, r)
    moved = vault.vault / "memories" / path.name
    path.rename(moved)
    vault.scan()
    m = current(vault, r["identifier"])
    assert m["rev"] != r["rev"] and m["ancestors"] == [r["rev"]] and m["body"] == "MCP resources are read by URI."
    assert [(p["id"], p["contribution"]) for p in m["provenance"]] == [("agent:reachy", "authored"), ("user:ola", "approved")]
    proposal = current(vault, r["identifier"], rev=r["rev"])
    assert [p["contribution"] for p in proposal["provenance"]] == ["authored"]
    assert "status" not in props(moved)[0]
    assert vault.recall("resources")["results"][0]["identifier"] == r["identifier"]


def test_repeated_save_returns_first_receipt(vault):
    a = save(vault, principal=REACHY)
    b = vault.remember("MCP resources are read by URI.", title="MCP resources are read by URI", principal=REACHY)
    assert a == b
    assert vault.info()["proposals"] == 1


def test_idempotency_keys_are_per_agent(vault):
    a = save(vault, idempotency_key="k1")
    b = save(vault, body="Other body.", principal=REACHY, idempotency_key="k1")
    assert a["identifier"] != b["identifier"]
    assert save(vault, body="Third.", idempotency_key="k1") == a


# ------------------------------------------------------------ forgetting


def test_forget_purges_history_and_state(vault):
    r = save(vault)
    edit_body(note(vault, r), "Changed.")
    vault.scan()
    out = vault.forget(r["identifier"], principal=CLAUDE)
    assert out["outcome"] == "forgotten"
    assert not note(vault, r).exists()
    assert not (vault.vault / ".omp" / "history" / r["identifier"]).exists()
    assert not (vault.vault / ".omp" / "state" / f"{r['identifier']}.json").exists()
    assert vault.lookup(r["identifier"], rev=r["rev"])["error"] == "not_found"
    tomb = vault.export_all()["tombstones"]
    assert tomb[0]["identifier"] == r["identifier"] and "checksum" not in tomb[0] and "rev" not in tomb[0]
    leftovers = [p for p in (vault.vault / ".omp").rglob("*") if p.is_file() and b"Changed." in p.read_bytes()]
    assert leftovers == []


def test_forgotten_identifier_found_again_is_reported(vault):
    r = save(vault)
    data = note(vault, r).read_bytes()
    vault.forget(r["identifier"], principal=CLAUDE)
    note(vault, r).write_bytes(data)
    assert "was forgotten" in vault.info()["problems"][0]["problem"]
    assert vault.recall("resources")["results"] == []


def test_forget_one_earlier_revision(vault):
    r = save(vault)
    edit_body(note(vault, r), "Changed.")
    vault.scan()
    out = vault.forget(r["identifier"], rev=r["rev"], principal=CLAUDE)
    assert out["outcome"] == "forgotten"
    assert vault.lookup(r["identifier"], rev=r["rev"])["error"] == "not_found"
    tomb = [t for t in vault.export_all()["tombstones"] if t.get("rev") == r["rev"]][0]
    assert tomb["checksum"].startswith("sha256:")
    assert current(vault, r["identifier"])["body"] == "Changed."


def test_only_allowed_agents_forget(tmp_path):
    vault = make(tmp_path, forget_agents={"agent:claude-code"})
    r = save(vault)
    assert vault.forget(r["identifier"], principal=REACHY)["reason"] == "forbidden"
    assert vault.forget(r["identifier"], principal=CLAUDE)["outcome"] == "forgotten"


# ---------------------------------------------------------------- recall


def test_recall_is_short_and_skips_short_tokens(vault):
    long_body = "Resources are read by URI. " + "x" * 400
    r = save(vault, body=long_body)
    save(vault, body="Prompts are templates.", title="Prompts")
    hits = vault.recall("what is a URI")["results"]
    assert [h["identifier"] for h in hits] == [r["identifier"]]
    assert len(hits[0]["body"]) == 300 and hits[0]["truncated"] is True
    assert set(hits[0]) <= {"identifier", "rev", "title", "source", "source_title", "updated_at", "saved_by", "edited_by", "body", "truncated", "status", "score"}
    assert vault.recall("is a")["results"]  # only short tokens: most recent first


# ------------------------------------------------------------ one writer


def test_second_writer_is_refused(tmp_path):
    first = WriterLock(tmp_path)
    first.acquire()
    try:
        with pytest.raises(VaultBusy):
            WriterLock(tmp_path).acquire()
    finally:
        first.release()
    again = WriterLock(tmp_path)
    again.acquire()
    again.release()


def test_state_is_plain_json(vault):
    r = save(vault)
    state = json.loads((vault.vault / ".omp" / "state" / f"{r['identifier']}.json").read_text(encoding="utf-8"))
    assert state["rev"] == r["rev"] and state["path"] == r["path"]


# ------------------------------------------------------- runtime details


def test_not_found_is_one_shape(vault):
    r = save(vault, principal=REACHY)
    import uuid as _uuid

    assert vault.lookup(str(_uuid.uuid4())) == {"error": "not_found"}
    assert vault.lookup(r["identifier"]) == {"error": "not_found"}


def test_auditable_when_a_person_is_in_provenance(tmp_path):
    vault = make(tmp_path, file_editor=None)
    agent_only = save(vault)
    instructed = save(vault, body="Other.", provenance_hint=[{"id": "user:ola", "contribution": "instructed"}])
    assert current(vault, agent_only["identifier"])["auditable"] is False
    assert current(vault, instructed["identifier"])["auditable"] is True


def test_credentials_are_not_saved(vault):
    for secret in ("key sk-proj1234567890abcdefghijklmnop", "AKIAIOSFODNN7EXAMPLE", "-----BEGIN RSA PRIVATE KEY-----\nMIIE"):
        out = vault.remember(secret, principal=CLAUDE)
        assert out["outcome"] == "rejected" and out["reason"] == "invalid"
    assert list((vault.vault / "memories").iterdir()) == []


def test_supersedes_without_identifier_is_invalid(vault):
    out = vault.remember("x", supersedes=["abc"], principal=CLAUDE)
    assert out["outcome"] == "rejected" and out["reason"] == "invalid"


def test_caller_supersedes_links_are_ignored_and_listed(vault):
    r = save(vault)
    u = vault.remember("second", identifier=r["identifier"], supersedes=[r["rev"]], principal=CLAUDE,
                       links=[{"rel": "supersedes", "target": r["identifier"], "rev": "forged"}])
    assert u["outcome"] == "updated" and "links:supersedes" in u["ignored"]
    m = current(vault, r["identifier"])
    assert [l["rev"] for l in m["links"] if l["rel"] == "supersedes"] == [r["rev"]]


def test_recall_validity_window_is_half_open(vault):
    a = save(vault, body="Window alpha.", valid_from="2026-01-01T00:00:00Z", valid_until="2026-02-01T00:00:00Z")
    ids = lambda at: [h["identifier"] for h in vault.recall("window", valid_at=at)["results"]]
    assert ids("2026-01-01T00:00:00Z") == [a["identifier"]]
    assert ids("2026-02-01T00:00:00Z") == []
    assert ids("2025-12-31T23:59:59Z") == []


def test_forgetting_the_current_revision_does_not_roll_back(vault):
    r = save(vault)
    path = note(vault, r)
    edit_body(path, "Changed.")
    vault.scan()
    head = current(vault, r["identifier"])["rev"]
    out = vault.forget(r["identifier"], rev=head, principal=CLAUDE)
    assert out["outcome"] == "forgotten"
    assert not path.exists()
    assert vault.lookup(r["identifier"]) == {"error": "not_found"}
    assert vault.lookup(r["identifier"], rev=head) == {"error": "not_found"}
    assert vault.recall("resources")["results"] == [] and vault.info()["missing"] == []
    assert current(vault, r["identifier"], rev=r["rev"])["body"] == "MCP resources are read by URI."
    leftovers = [p for p in (vault.vault / ".omp").rglob("*") if p.is_file() and b"Changed." in p.read_bytes()]
    assert leftovers == []
    stale = vault.remember("again", identifier=r["identifier"], supersedes=[r["rev"]], principal=CLAUDE)
    assert stale["reason"] == "stale"
    new = vault.remember("Written after the forget.", identifier=r["identifier"], supersedes=[head], principal=CLAUDE)
    assert new["outcome"] == "updated"
    assert current(vault, r["identifier"])["body"] == "Written after the forget."


def test_forgotten_head_restored_from_trash_is_ignored(vault):
    r = save(vault)
    path = note(vault, r)
    data = path.read_bytes()
    vault.forget(r["identifier"], rev=r["rev"], principal=CLAUDE)
    path.write_bytes(data)
    assert vault.lookup(r["identifier"]) == {"error": "not_found"}
    assert "forgotten revision" in vault.info()["problems"][0]["problem"]


def test_origin_addresses_a_revise_and_is_ignored_on_create(vault):
    r = vault.remember("x", title="t", principal=CLAUDE, origin="somewhere-else")
    assert r["outcome"] == "created" and "origin" in r["ignored"]
    other = vault.remember("y", identifier=r["identifier"], supersedes=[r["rev"]], origin="somewhere-else", principal=CLAUDE)
    assert other["reason"] == "unknown_identifier"
    ok = vault.remember("y", identifier=r["identifier"], supersedes=[r["rev"]], origin=vault.origin, principal=CLAUDE)
    assert ok["outcome"] == "updated" and "ignored" not in ok


# ------------------------------------------------------ review findings


def test_rev_cannot_reach_outside_history(vault, tmp_path):
    r = save(vault)
    outside = tmp_path / "settings.json"
    outside.write_text("{}", encoding="utf-8")
    assert vault.lookup(r["identifier"], rev="../../../settings") == {"error": "not_found"}
    out = vault.forget(r["identifier"], rev="..\\..\\..\\settings", principal=CLAUDE)
    assert out["outcome"] == "rejected" and out["reason"] == "invalid"
    assert outside.exists()
    assert vault.lookup("../state/x") == {"error": "not_found"}


def test_restoring_a_forgotten_earlier_revision_is_ignored(vault):
    r = save(vault)
    path = note(vault, r)
    first = path.read_bytes()
    edit_body(path, "Second version.")
    vault.scan()
    vault.forget(r["identifier"], rev=r["rev"], principal=CLAUDE)
    path.write_bytes(first)
    vault.scan()
    assert current(vault, r["identifier"])["body"] == "Second version."
    assert "forgotten revision" in vault.info()["problems"][0]["problem"]


def test_forget_deletes_broken_notes_copies_and_receipts(vault):
    r = save(vault, body="Ola's passport number is in the blue folder", title=None, idempotency_key="k")
    path = note(vault, r)
    copy = vault.vault / "memories" / "copy.md"
    copy.write_bytes(path.read_bytes())
    path.write_bytes(path.read_bytes().replace(b"title:", b"title: [unclosed", 1) if b"title:" in path.read_bytes()
                     else path.read_bytes().replace(b"rev:", b"rev: [unclosed", 1))
    assert vault.forget(r["identifier"], principal=CLAUDE)["outcome"] == "forgotten"
    assert not path.exists() and not copy.exists()
    leftovers = [p for p in vault.vault.rglob("*") if p.is_file() and b"passport" in p.read_bytes()]
    assert leftovers == []


def test_folder_named_like_a_note_is_skipped(vault):
    (vault.vault / "memories" / "Archive.md").mkdir()
    save(vault)
    assert vault.recall("resources")["results"]


def test_unwritable_handwritten_note_is_adopted_once(vault):
    path = vault.vault / "memories" / "locked.md"
    path.write_text("A note I cannot write to.", encoding="utf-8")
    os.chmod(path, 0o444)
    try:
        for _ in range(3):
            vault.recall("note")
        assert list((vault.vault / ".omp" / "state").iterdir()) == []
        assert any("cannot write" in p["problem"] for p in vault.info()["problems"])
    finally:
        os.chmod(path, 0o644)
    vault.scan()
    assert len(list((vault.vault / ".omp" / "state").iterdir())) == 1


def test_caller_needing_approval_cannot_revise_a_memory(vault):
    r = save(vault)
    out = vault.remember("Changed by Reachy.", identifier=r["identifier"], supersedes=[r["rev"]], principal=REACHY)
    assert out["outcome"] == "rejected" and out["reason"] == "forbidden"
    p = save(vault, body="A proposal.", title="Proposal", principal=REACHY)
    ok = vault.remember("A better proposal.", identifier=p["identifier"], supersedes=[p["rev"]], principal=REACHY)
    assert ok["outcome"] == "updated" and note(vault, ok).parent.name == "inbox"


def test_yaml_12_values_stay_as_written(vault):
    r = save(vault)
    path = note(vault, r)
    text = path.read_text(encoding="utf-8")
    text = text.replace('title: "MCP resources are read by URI"', "title: Yes")
    text = text.replace("---\nMCP", "duration: 1:30\nflag: yes  # keep me\n---\nMCP")
    path.write_bytes(text.encode("utf-8"))
    vault.scan()
    fm, _ = props(path)
    assert fm["title"] == "Yes" and fm["duration"] == "1:30" and fm["flag"] == "yes"
    assert "flag: yes  # keep me" in path.read_text(encoding="utf-8")


def test_own_status_property_is_kept_in_memories(vault):
    r = save(vault)
    path = note(vault, r)
    path.write_bytes(path.read_bytes().replace(b"---\nMCP", b"status: done\n---\nMCP"))
    vault.scan()
    vault.remember("second", identifier=r["identifier"], supersedes=[r["rev"]], principal=CLAUDE)
    assert props(path)[0]["status"] == "done"


def test_revise_does_not_overwrite_an_unrecorded_edit(tmp_path):
    vault = make(tmp_path, quiet_seconds=3600)
    r = save(vault)
    path = note(vault, r)
    edit_body(path, "Ola is typing this paragraph.")
    out = vault.remember("agent text", identifier=r["identifier"], supersedes=[r["rev"]], principal=CLAUDE)
    assert out["reason"] == "stale"
    assert props(path)[1] == "Ola is typing this paragraph."
    path.write_bytes(path.read_bytes().replace(b"title:", b"title: [broken", 1))
    out = vault.remember("agent text", identifier=r["identifier"], supersedes=[r["rev"]], principal=CLAUDE)
    assert out["reason"] == "stale" and b"Ola is typing" in path.read_bytes()


def test_other_supported_by_links_are_kept_whole(vault):
    other = "3c1d4e5f-0a1b-4c2d-8e3f-4a5b6c7d8e9f"
    link = {"rel": "supported_by", "type": "memory", "target": other, "rev": "abc", "at": "2026-12-14T00:00:00Z"}
    r = vault.remember("x", title="t", principal=CLAUDE, links=[link])
    m = current(vault, r["identifier"])
    assert link in m["links"] and "source" not in m


def test_saving_again_after_the_note_was_deleted_writes_a_new_note(vault):
    r = save(vault)
    note(vault, r).unlink()
    again = save(vault)
    assert again["identifier"] != r["identifier"] and note(vault, again).exists()


def test_byte_order_mark_and_empty_front_matter(vault):
    bom = vault.vault / "memories" / "bom.md"
    bom.write_bytes(b"\xef\xbb\xbf---\ntitle: With BOM\n---\nBody with a BOM.\n")
    empty = vault.vault / "memories" / "empty.md"
    empty.write_bytes(b"---\n---\nBody under empty properties.\n")
    vault.scan()
    titles = sorted(h["title"] for h in vault.recall("body")["results"])
    assert titles == ["With BOM", "empty"]
    assert vault.info()["problems"] == []
    assert bom.read_bytes().count(b"---\n") == 2


def test_comma_separated_tags(vault):
    path = vault.vault / "memories" / "tagged.md"
    path.write_text("---\ntags: a, b\n---\nTagged body.\n", encoding="utf-8")
    vault.scan()
    assert props(path)[0]["tags"] == ["a", "b"]
    assert vault.scan() is False


def test_export_after_forgetting_the_head_has_the_latest_remaining_revision(vault):
    r = save(vault)
    edit_body(note(vault, r), "Changed.")
    vault.scan()
    head = current(vault, r["identifier"])["rev"]
    vault.forget(r["identifier"], rev=head, principal=CLAUDE)
    exported = vault.export_all()
    assert [m["rev"] for m in exported["memories"]] == [r["rev"]]
    assert {t.get("rev") for t in exported["tombstones"]} == {head}
