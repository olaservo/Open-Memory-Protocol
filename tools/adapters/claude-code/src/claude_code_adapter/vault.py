"""OMP memories as notes in an Obsidian vault.

Layout of the vault:

    memories/    one note per memory
    inbox/       proposals waiting for approval (`status: proposed`)
    MEMORY.md    index, rebuilt by the server
    .omp/        state/, history/, tombstones/, idempotency.json, server.lock

A note carries flat properties that Obsidian's Properties panel can show. The
rest of each revision (every provenance entry and link, the checksum) lives in
`.omp/state/<identifier>.json`, and every revision is kept whole in
`.omp/history/<identifier>/<rev>.json`.

The vault is scanned on every call and on a timer. A note whose body, title,
tags, source or source title changed since the server last saw it becomes a
new revision. Its properties are written back once the file has been quiet
for a while, by replacing the front matter only.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import yaml

from claude_code_adapter.frontmatter import _FM_RE, _StringTimestampLoader, normalize_body
from claude_code_adapter.models import compute_checksum
from claude_code_adapter.store import MAX_ANCESTORS, provenance_for_write

MEMORIES = "memories"
INBOX = "inbox"
FOLDERS = (MEMORIES, INBOX)

# Properties the server writes, in the order they appear in a note.
NOTE_KEYS = (
    "identifier", "rev", "ancestors", "media_type", "title", "created_at", "updated_at",
    "source", "source_title", "saved_by", "edited_by", "tags", "status",
)
# Properties a person may change. A change to any of these, or to the body, is a new revision.
CONTENT_KEYS = ("title", "tags", "source", "source_title")
SERVER_KEYS = tuple(k for k in NOTE_KEYS if k not in CONTENT_KEYS)

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# A rev names a file under .omp/history, so only plain characters are accepted.
REV_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
FORGET_REASONS = ("user_request", "legal", "retention_expiry", "error")
STOP_WORDS = frozenset(
    "the and for are was were what when where which who why how that this with from have has had "
    "you your about into than then them they there their its our out not but can did does".split()
)
RECALL_BODY_CHARS = 300
NOT_FOUND = {"error": "not_found"}
# SPEC 4.4: a system SHOULD NOT write a memory containing a credential it recognizes.
CREDENTIAL_PATTERNS = [
    re.compile(p) for p in (
        r"\bsk-[A-Za-z0-9_-]{20,}",                      # OpenAI and Anthropic style API keys
        r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",                 # AWS access key ids
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----",            # PEM private keys
        r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36}\b",   # GitHub tokens
        r"\bgithub_pat_[A-Za-z0-9_]{40,}",
        r"\bhf_[A-Za-z0-9]{30,}\b",                       # Hugging Face tokens
        r"\bxox[abprs]-[A-Za-z0-9-]{10,}",               # Slack tokens
    )
]
DUPLICATE_WINDOW_SECONDS = 600
IDEMPOTENCY_SECONDS = 24 * 3600


def now_iso() -> str:
    """UTC to the second, so timestamps stay short in Obsidian's Properties."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class VaultBusy(RuntimeError):
    """Another process holds the vault's writer lock."""


class WriterLock:
    """An OS lock on `.omp/server.lock`, released when the process exits."""

    def __init__(self, vault: Path):
        self.path = vault / ".omp" / "server.lock"
        self._fh: Any = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fh.close()
            raise VaultBusy(f"another server is using {self.path.parent.parent}") from exc
        self._fh = fh

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            self._fh.close()
            self._fh = None


@dataclass
class Note:
    path: Path
    rel: str
    folder: str
    fm: dict[str, Any]
    body: str
    mtime: float


class NoteError(ValueError):
    pass


def parse_note(text: str) -> tuple[dict[str, Any], str]:
    """Front matter and normalized body. Raises NoteError when the front matter does not parse."""
    text = text.removeprefix("\ufeff")
    empty = _EMPTY_FM_RE.match(text)
    if empty:
        return {}, note_body(text[empty.end():])
    m = _FM_RE.match(text)
    if not m:
        if text.startswith("---"):
            raise NoteError("front matter is not closed")
        return {}, note_body(text)
    try:
        fm = yaml.load(m.group(1), Loader=_StringTimestampLoader) if m.group(1).strip() else {}
    except yaml.YAMLError as exc:
        raise NoteError(f"front matter does not parse: {exc.__class__.__name__}") from exc
    if fm is None:
        fm = {}
    if not isinstance(fm, dict):
        raise NoteError("front matter is not a set of properties")
    return fm, note_body(text[m.end():])


_LEADING_BLANK_LINES = re.compile(r"\A(?:[ \t]*\n)+")
_EMPTY_FM_RE = re.compile(r"\A---[ \t]*\r?\n---[ \t]*(?:\r?\n|\Z)")
_TOP_KEY_RE = re.compile(r"^([^\s#\-'\"][^:]*?|'[^']*'|\"[^\"]*\")[ \t]*:(?:[ \t]|$)")


def split_front_matter(text: str) -> tuple[str, str]:
    """(front matter text without fences, everything after the closing fence), bytes as they are."""
    text = text.removeprefix("\ufeff")
    empty = _EMPTY_FM_RE.match(text)
    if empty:
        return "", text[empty.end():]
    m = _FM_RE.match(text)
    return (m.group(1), text[m.end():]) if m else ("", text)


def merge_front_matter(raw: str, props: dict[str, Any], drop: set[str]) -> str:
    """The server's properties first, then every other property as the person wrote it.

    Top-level properties whose names are in `drop` are replaced. Other lines,
    comments included, are kept verbatim and in order.
    """
    kept: list[str] = []
    skipping = False
    for line in raw.replace("\r\n", "\n").split("\n"):
        m = _TOP_KEY_RE.match(line)
        if m:
            skipping = m.group(1).strip("'\"").strip() in drop
        if not skipping:
            kept.append(line)
    while kept and not kept[-1].strip():
        kept.pop()
    ours = dump_properties(props)
    return "\n".join([ours] + kept) if kept else ours


def note_body(text: str) -> str:
    """The body as served: normalized, without leading blank lines."""
    return _LEADING_BLANK_LINES.sub("", normalize_body(text))


def _q(value: str) -> str:
    # A JSON string is a valid YAML double-quoted scalar.
    return json.dumps(value, ensure_ascii=False)


def dump_properties(values: dict[str, Any]) -> str:
    """Front matter text, without the --- fences. Strings are always double-quoted."""
    lines: list[str] = []
    for key in NOTE_KEYS:
        value = values.get(key)
        if value is None or value == [] or value == "":
            continue
        if isinstance(value, list):
            lines.append(f"{key}:")
            lines.extend(f"  - {_q(str(v))}" for v in value)
        else:
            lines.append(f"{key}: {_q(str(value))}")
    return "\n".join(lines)


def _as_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _as_tags(value: Any) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, list):
        tags = [str(v).strip() for v in value if v is not None and str(v).strip()]
    else:
        # Obsidian also reads a comma-separated string as a list of tags.
        tags = [t.strip() for t in str(value).split(",") if t.strip()]
    return tags or None


def fingerprint(body: str, title: str | None, tags: list[str] | None, source: str | None, source_title: str | None) -> str:
    blob = json.dumps([body, title, tags or [], source, source_title], ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def derive_rev(parent: str | None, checksum: str) -> str:
    """16 hex characters over the parent rev and the new checksum.

    A revert gets a new rev, because its parent differs.
    """
    return hashlib.sha256(f"{parent or ''}\n{checksum}".encode("utf-8")).hexdigest()[:16]


def slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:60].rstrip("-") or "memory"


def _tokens(query: str) -> list[str]:
    return [t for t in re.findall(r"\w+", query.lower()) if len(t) >= 3 and t not in STOP_WORDS]


class VaultStore:
    def __init__(
        self,
        vault: str | Path,
        *,
        origin: str | None = None,
        file_editor: str | None = None,
        approval_agents: set[str] | frozenset[str] = frozenset(),
        forget_agents: set[str] | frozenset[str] | None = None,
        quiet_seconds: float = 10.0,
    ):
        """
        file_editor: who edits notes by hand (for example `user:ola`). Outside
            edits, hand-written notes and approvals are recorded under this id.
            When unset no provenance entry is added for them (SPEC 3.1).
        approval_agents: agents whose saves wait in inbox/.
        forget_agents: agents allowed to forget; None allows every caller.
        quiet_seconds: how long a note must be unchanged before the server
            writes its properties back.
        """
        self.vault = Path(vault).expanduser().resolve()
        self.origin = origin or f"obsidian:{self.vault.name}"
        self.file_editor = file_editor
        self.approval_agents = frozenset(approval_agents)
        self.forget_agents = None if forget_agents is None else frozenset(forget_agents)
        self.quiet_seconds = quiet_seconds
        self._omp = self.vault / ".omp"
        self._state_dir = self._omp / "state"
        self._history_dir = self._omp / "history"
        self._tombstone_dir = self._omp / "tombstones"
        self._idempotency_file = self._omp / "idempotency.json"
        self._lock = threading.RLock()
        self._problems: list[dict[str, str]] = []
        self._missing: set[str] = set()
        self._unreadable: dict[str, str] = {}
        self._recent_saves: dict[tuple[str, str | None, str], tuple[float, dict[str, Any]]] = {}
        for d in (self.vault / MEMORIES, self.vault / INBOX, self._state_dir, self._history_dir, self._tombstone_dir):
            d.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ files

    def _state_path(self, identifier: str) -> Path:
        return self._state_dir / f"{identifier}.json"

    def _history_path(self, identifier: str, rev: str) -> Path:
        if not UUID_RE.fullmatch(identifier) or not REV_RE.fullmatch(rev):
            raise ValueError("not a valid identifier and rev")
        return self._history_dir / identifier / f"{rev}.json"

    def _read_json(self, path: Path) -> Any:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def _write_json(self, path: Path, data: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)

    def _state(self, identifier: str) -> dict[str, Any] | None:
        return self._read_json(self._state_path(identifier))

    def _all_states(self) -> list[dict[str, Any]]:
        out = []
        for p in sorted(self._state_dir.glob("*.json")):
            s = self._read_json(p)
            if isinstance(s, dict) and s.get("identifier"):
                out.append(s)
        return out

    def _retired(self, identifier: str) -> bool:
        return (self._tombstone_dir / f"{identifier}.json").is_file()

    def _drop_keys(self, folder: str, fm: dict[str, Any]) -> set[str]:
        """Properties the server replaces. A person's own `status` in memories/ is theirs."""
        drop = set(NOTE_KEYS)
        if folder == MEMORIES and fm.get("status") not in (None, "proposed"):
            drop.discard("status")
        return drop

    def _rev_forgotten(self, identifier: str, rev: str) -> bool:
        return (self._tombstone_dir / f"{identifier}@{rev}.json").is_file()

    def _read_notes(self) -> tuple[list[Note], list[dict[str, str]]]:
        notes: list[Note] = []
        problems: list[dict[str, str]] = []
        for folder in FOLDERS:
            root = self.vault / folder
            for path in sorted(root.rglob("*.md")):
                rel = path.relative_to(self.vault).as_posix()
                if any(part.startswith(".") for part in path.relative_to(self.vault).parts):
                    continue
                try:
                    if not path.is_file():
                        continue
                    raw = path.read_bytes()
                    mtime = path.stat().st_mtime
                    fm, body = parse_note(raw.decode("utf-8"))
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    problems.append({"path": rel, "problem": f"cannot read: {exc.__class__.__name__}"})
                    self._unreadable[rel] = exc.__class__.__name__
                    continue
                except (UnicodeDecodeError, NoteError) as exc:
                    problems.append({"path": rel, "problem": str(exc) or exc.__class__.__name__})
                    self._unreadable[rel] = str(exc)
                    continue
                notes.append(Note(path=path, rel=rel, folder=folder, fm=fm, body=body, mtime=mtime))
        return notes, problems

    # ------------------------------------------------------------ revisions

    def _record(self, state: dict[str, Any], body: str) -> dict[str, Any]:
        """The full memory object for one revision (interchange form)."""
        links: list[dict[str, Any]] = []
        if state.get("source"):
            link: dict[str, Any] = {"rel": "supported_by", "type": "url", "target": state["source"]}
            if state.get("source_title"):
                link["title"] = state["source_title"]
            links.append(link)
        links.extend(state.get("links") or [])
        rec: dict[str, Any] = {
            "identifier": state["identifier"],
            "rev": state["rev"],
            "ancestors": state.get("ancestors") or None,
            "media_type": state["media_type"],
            "title": state.get("title"),
            "tags": state.get("tags"),
            "created_at": state["created_at"],
            "updated_at": state.get("updated_at"),
            "valid_from": state.get("valid_from"),
            "valid_until": state.get("valid_until"),
            "checksum": state["checksum"],
            "provenance": state.get("provenance") or None,
            "links": links or None,
            "path": state.get("path"),  # SPEC 1.2: where the memory sits in the store
            "body": body,
        }
        return {k: v for k, v in rec.items() if v is not None}

    def _new_revision(
        self,
        *,
        identifier: str,
        parent: dict[str, Any] | None,
        body: str,
        title: str | None,
        tags: list[str] | None,
        source: str | None,
        source_title: str | None,
        media_type: str,
        provenance: list[dict[str, Any]],
        links: list[dict[str, Any]] | None,
        path: str,
        status: str,
        created_at: str | None = None,
        parent_rev: str | None = None,
        ancestors: list[str] | None = None,
        valid_from: str | None = None,
        valid_until: str | None = None,
    ) -> dict[str, Any]:
        """Record a revision in state and history and return its state."""
        now = now_iso()
        if parent is not None:
            parent_rev = parent["rev"]
            ancestors = [parent_rev] + (parent.get("ancestors") or [])
            created_at = parent["created_at"]
        ancestors = list(dict.fromkeys(ancestors or []))[:MAX_ANCESTORS]
        created_at = created_at or now
        updated_at = now if parent_rev else None
        checksum = compute_checksum(
            identifier=identifier, version=None, created_at=created_at, updated_at=updated_at,
            media_type=media_type, body=body,
        )
        rev = derive_rev(parent_rev, checksum)
        kept = [
            link for link in (links or [])
            if not (link.get("rel") == "supersedes" and link.get("target") == identifier)
        ]
        if parent_rev:
            kept.append({"rel": "supersedes", "target": identifier, "rev": parent_rev})
        state = {
            "identifier": identifier,
            "rev": rev,
            "ancestors": ancestors,
            "media_type": media_type,
            "title": title,
            "tags": tags,
            "source": source,
            "source_title": source_title,
            "created_at": created_at,
            "updated_at": updated_at,
            "valid_from": valid_from,
            "valid_until": valid_until,
            "checksum": checksum,
            "provenance": provenance,
            "links": kept,
            "fingerprint": fingerprint(body, title, tags, source, source_title),
            "path": path,
            "status": status,
            "writeback": False,
        }
        self._write_json(self._history_path(identifier, rev), self._record(state, body))
        self._write_json(self._state_path(identifier), state)
        return state

    def _properties(self, state: dict[str, Any]) -> dict[str, Any]:
        saved_by, edited_by = _authors(state.get("provenance"))
        return {
            "identifier": state["identifier"],
            "rev": state["rev"],
            "ancestors": state.get("ancestors") or None,
            "media_type": state["media_type"],
            "title": state.get("title"),
            "created_at": state["created_at"],
            "updated_at": state.get("updated_at"),
            "source": state.get("source"),
            "source_title": state.get("source_title"),
            "saved_by": saved_by,
            "edited_by": edited_by,
            "tags": state.get("tags"),
            "status": "proposed" if state.get("status") == "proposed" else None,
        }

    def _write_note(self, path: Path, state: dict[str, Any], body: str, raw_fm: str = "", fm: dict[str, Any] | None = None) -> None:
        folder = state["path"].split("/", 1)[0]
        props = merge_front_matter(raw_fm, self._properties(state), self._drop_keys(folder, fm or {}))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"---\n{props}\n---\n{body}\n".encode("utf-8"))

    def _write_back(self, note: Note, state: dict[str, Any]) -> bool:
        """Replace the note's front matter with the server's properties. The body bytes stay as they are."""
        try:
            if note.path.stat().st_mtime != note.mtime:
                return False
            text = note.path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            return False
        raw, rest = split_front_matter(text)
        props = merge_front_matter(raw, self._properties(state), self._drop_keys(note.folder, note.fm))
        try:
            note.path.write_bytes(f"---\n{props}\n---\n{rest}".encode("utf-8"))
        except OSError as exc:
            self._problems.append({"path": note.rel, "problem": f"cannot write properties: {exc.__class__.__name__}"})
            return False
        return True

    def _quiet(self, note: Note) -> bool:
        return time.time() - note.mtime >= self.quiet_seconds

    def _file_entry(self, contribution: str) -> list[dict[str, Any]]:
        if not self.file_editor:
            return []
        return [{"id": self.file_editor, "kind": "human", "contribution": contribution, "at": now_iso()}]

    def _unique_path(self, folder: str, title: str | None, body: str, identifier: str) -> Path:
        base = slug(title or " ".join(body.split()[:8]))
        path = self.vault / folder / f"{base}.md"
        if not path.exists():
            return path
        for n in (4, 8, 12, 36):
            path = self.vault / folder / f"{base}-{identifier.replace('-', '')[:n]}.md"
            if not path.exists():
                return path
        return self.vault / folder / f"{identifier}.md"

    # ----------------------------------------------------------------- scan

    def scan(self) -> bool:
        """Bring state in line with the notes. Returns True when anything changed."""
        with self._lock:
            self._unreadable = {}
            notes, problems = self._read_notes()
            self._problems = problems
            changed = False
            seen: set[str] = set()
            by_id: dict[str, list[Note]] = {}
            for note in notes:
                ident = note.fm.get("identifier")
                if ident is None:
                    adopted = self._adopt_handwritten(note)
                    if adopted:
                        seen.add(adopted)
                        changed = True
                    continue
                ident = str(ident)
                if not UUID_RE.fullmatch(ident):
                    problems.append({"path": note.rel, "problem": "identifier is not a lowercase UUID"})
                    continue
                if self._retired(ident):
                    problems.append({"path": note.rel, "problem": f"identifier {ident} was forgotten; note ignored"})
                    continue
                by_id.setdefault(ident, []).append(note)

            for ident, group in by_id.items():
                state = self._state(ident)
                own_path = (state or {}).get("path")
                seen.add(ident)
                if own_path in self._unreadable:
                    # The memory's own note is there but unreadable; a copy must not take its place.
                    for dup in group:
                        problems.append({"path": dup.rel, "problem": f"same identifier as {own_path}; copy ignored"})
                    continue
                group.sort(key=lambda n: (n.rel != own_path, n.rel))
                for dup in group[1:]:
                    problems.append({"path": dup.rel, "problem": f"same identifier as {group[0].rel}; copy ignored"})
                note = group[0]
                if state is None:
                    changed |= self._adopt(ident, note)
                else:
                    changed |= self._sync(state, note)

            missing = set()
            for state in self._all_states():
                ident = state["identifier"]
                if ident in seen or self._retired(ident) or state.get("head_forgotten"):
                    continue
                if state.get("path") in self._unreadable:
                    continue  # served from history until the note parses again
                missing.add(ident)
            if missing != self._missing:
                changed = True
            self._missing = missing
            self._problems = problems
            if changed or not (self.vault / "MEMORY.md").exists():
                self._write_index()
            return changed

    def _note_values(self, note: Note) -> dict[str, Any]:
        return {
            "title": _as_text(note.fm.get("title")),
            "tags": _as_tags(note.fm.get("tags")),
            "source": _as_text(note.fm.get("source")),
            "source_title": _as_text(note.fm.get("source_title")),
        }

    def _status_for(self, folder: str) -> str:
        return "proposed" if folder == INBOX else "memory"

    def _adopt_handwritten(self, note: Note) -> str | None:
        """A note without an identifier, written by hand. Adopted once it is quiet and has a body.

        Returns the new identifier, or None when the note was not adopted.
        """
        if not note.body or not self._quiet(note):
            return None
        ident = str(uuid.uuid4())
        values = self._note_values(note)
        state = self._new_revision(
            identifier=ident, parent=None, body=note.body,
            title=values["title"] or note.path.stem, tags=values["tags"],
            source=values["source"], source_title=values["source_title"],
            media_type="text/markdown", provenance=self._file_entry("authored"),
            links=None, path=note.rel, status=self._status_for(note.folder),
        )
        if not self._write_back(note, state):
            # Without its identifier in the note the next scan would adopt it again.
            self._state_path(ident).unlink(missing_ok=True)
            shutil.rmtree(self._history_dir / ident, ignore_errors=True)
            return None
        return ident

    def _adopt(self, ident: str, note: Note) -> bool:
        """A note with an identifier but no state: copied in, or state was lost.

        Its properties cannot be verified, so it becomes a new revision whose
        parent is the rev in its front matter. Who wrote it is unknown.
        """
        values = self._note_values(note)
        parent_rev = _as_text(note.fm.get("rev"))
        ancestors = _as_tags(note.fm.get("ancestors")) or []
        created_at = _as_text(note.fm.get("created_at"))
        state = self._new_revision(
            identifier=ident, parent=None, body=note.body, **values,
            media_type=_as_text(note.fm.get("media_type")) or "text/markdown",
            provenance=[], links=None, path=note.rel, status=self._status_for(note.folder),
            created_at=created_at, parent_rev=parent_rev,
            ancestors=([parent_rev] if parent_rev else []) + ancestors,
        )
        state["writeback"] = True
        self._write_json(self._state_path(ident), state)
        self._maybe_write_back(note, state)
        return True

    def _sync(self, state: dict[str, Any], note: Note) -> bool:
        changed = False
        values = self._note_values(note)
        status = self._status_for(note.folder)
        fp = fingerprint(note.body, values["title"], values["tags"], values["source"], values["source_title"])
        if fp in (state.get("forgotten_fingerprints") or []):
            self._problems.append({"path": note.rel, "problem": "content of a forgotten revision; note ignored"})
            return False
        approved = state.get("status") == "proposed" and status == "memory"
        if fp != state.get("fingerprint") and not self._quiet(note):
            return False  # still being edited; recorded once the note is quiet
        edited = fp != state.get("fingerprint")
        if edited or (approved and self.file_editor):
            # Revisions are never changed after the fact, so an approval is a revision of its own.
            provenance = list(state.get("provenance") or [])
            if edited:
                provenance += self._file_entry("edited")
            if approved:
                provenance += self._file_entry("approved")
            new = self._new_revision(
                identifier=state["identifier"], parent=state, body=note.body, **values,
                media_type=state["media_type"], provenance=provenance, links=state.get("links"),
                path=note.rel, status=status,
                valid_from=state.get("valid_from"), valid_until=state.get("valid_until"),
            )
            new["writeback"] = True
            self._write_json(self._state_path(state["identifier"]), new)
            state = new
            changed = True
        elif state.get("status") != status or state.get("path") != note.rel:
            if state.get("status") != status:
                state["writeback"] = True
            state["status"] = status
            state["path"] = note.rel
            self._write_json(self._state_path(state["identifier"]), state)
            changed = True
        if not state.get("writeback"):
            expected = self._properties(state)
            actual = dict(note.fm)
            if "status" not in self._drop_keys(note.folder, note.fm):
                actual.pop("status", None)
            for key in SERVER_KEYS:
                if _norm(actual.get(key)) != _norm(expected.get(key)):
                    state["writeback"] = True
                    self._write_json(self._state_path(state["identifier"]), state)
                    break
        self._maybe_write_back(note, state)
        return changed

    def _maybe_write_back(self, note: Note, state: dict[str, Any]) -> None:
        if state.get("writeback") and self._quiet(note) and self._write_back(note, state):
            state["writeback"] = False
            self._write_json(self._state_path(state["identifier"]), state)

    def _write_index(self) -> None:
        lines = ["# Memories", "", "Written by the memory server. Changes here are overwritten.", ""]
        states = [s for s in self._all_states() if s["identifier"] not in self._missing and not s.get("head_forgotten")]
        for status, heading in (("memory", None), ("proposed", "## Inbox")):
            group = sorted((s for s in states if s.get("status") == status), key=lambda s: (s.get("title") or "").lower())
            if heading and group:
                lines += ["", heading, ""]
            for s in group:
                lines.append(f"- [{s.get('title') or s['identifier']}]({quote(s['path'])})")
        text = "\n".join(lines) + "\n"
        index = self.vault / "MEMORY.md"
        try:
            if index.read_text(encoding="utf-8") == text:
                return
        except OSError:
            pass
        index.write_bytes(text.encode("utf-8"))

    # ------------------------------------------------------------- serving

    def _current(self, state: dict[str, Any]) -> dict[str, Any] | None:
        rec = self._read_json(self._history_path(state["identifier"], state["rev"]))
        return rec if isinstance(rec, dict) else None

    def _runtime(self, rec: dict[str, Any], state: dict[str, Any] | None) -> dict[str, Any]:
        """Runtime shape: the memory without its checksum, with the note's properties beside it."""
        out = {k: v for k, v in rec.items() if k != "checksum"}
        source = next((l for l in rec.get("links") or [] if l.get("rel") == "supported_by" and l.get("type") == "url"), None)
        if source:
            out["source"] = source["target"]
            if source.get("title"):
                out["source_title"] = source["title"]
        # Derived at read time (SPEC I-13): traceable to a person.
        out["auditable"] = any(p.get("kind") == "human" for p in rec.get("provenance") or [])
        saved_by, edited_by = _authors(rec.get("provenance"))
        if saved_by:
            out["saved_by"] = saved_by
        if edited_by:
            out["edited_by"] = edited_by
        if state is not None:
            out["path"] = state.get("path")
            if state.get("status") == "proposed":
                out["status"] = "proposed"
        return out

    def _visible(self, state: dict[str, Any], include_proposals: bool) -> bool:
        if state["identifier"] in self._missing or self._retired(state["identifier"]) or state.get("head_forgotten"):
            return False
        return include_proposals or state.get("status") != "proposed"

    def lookup(self, identifier: str, *, rev: str | None = None, include_proposals: bool = False) -> dict[str, Any]:
        with self._lock:
            self.scan()
            # Runtime 4.3: one not_found for unknown, forgotten and hidden alike.
            if not UUID_RE.fullmatch(identifier or "") or (rev and not REV_RE.fullmatch(rev)):
                return dict(NOT_FOUND)
            state = None if self._retired(identifier) else self._state(identifier)
            if state is None:
                return dict(NOT_FOUND)
            if rev and rev != state["rev"]:
                if self._rev_forgotten(identifier, rev) or state.get("status") == "proposed" and not include_proposals:
                    return dict(NOT_FOUND)
                rec = self._read_json(self._history_path(identifier, rev))
                if not isinstance(rec, dict):
                    return dict(NOT_FOUND)
                out = self._runtime(rec, None)
                out["current_rev"] = state["rev"]
                return {"results": [{"memory": out}]}
            if not self._visible(state, include_proposals):
                return dict(NOT_FOUND)
            rec = self._current(state)
            if rec is None:
                return dict(NOT_FOUND)
            return {"results": [{"memory": self._runtime(rec, state)}]}

    def recall(
        self,
        query: str,
        *,
        tags: list[str] | None = None,
        limit: int = 5,
        include_proposals: bool = False,
        valid_at: str | None = None,
        path_prefix: str | None = None,
        created_after: str | None = None,
        created_before: str | None = None,
    ) -> dict[str, Any]:
        """Short results for voice: the first 300 characters of each body. Lookup gives the rest.

        Filters follow runtime 4.2: every tag must match, and a memory is valid at
        `valid_at` (default now) when valid_from <= valid_at < valid_until.
        """
        at = _ts(valid_at) or _ts(now_iso())
        after, before = _ts(created_after), _ts(created_before)
        with self._lock:
            self.scan()
            candidates = []
            for state in self._all_states():
                if not self._visible(state, include_proposals):
                    continue
                if tags and not set(tags) <= set(state.get("tags") or []):
                    continue
                if path_prefix and not (state.get("path") or "").startswith(path_prefix):
                    continue
                created = _ts(state["created_at"])
                if (after and created and created < after) or (before and created and created >= before):
                    continue
                start, end = _ts(state.get("valid_from")), _ts(state.get("valid_until"))
                if (start and at < start) or (end and at >= end):
                    continue
                rec = self._current(state)
                if rec is not None:
                    candidates.append((state, rec))
        tokens = _tokens(query or "")
        scored = []
        for state, rec in candidates:
            if tokens:
                title = (state.get("title") or "").lower()
                hay = " ".join([rec.get("body", ""), " ".join(state.get("tags") or []), state.get("source_title") or ""]).lower()
                score = sum(2 if t in title else 1 if t in hay else 0 for t in tokens)
                if score == 0:
                    continue
            else:
                score = 0
            scored.append((score, state.get("updated_at") or state["created_at"], state, rec))
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        results = []
        for score, _, state, rec in scored[: max(1, min(limit, 50))]:
            props = self._properties(state)
            body = rec.get("body", "")
            item = {
                "identifier": state["identifier"],
                "rev": state["rev"],
                "title": state.get("title"),
                "source": state.get("source"),
                "source_title": state.get("source_title"),
                "updated_at": state.get("updated_at") or state["created_at"],
                "saved_by": props.get("saved_by"),
                "edited_by": props.get("edited_by"),
                "body": body[:RECALL_BODY_CHARS],
                "truncated": len(body) > RECALL_BODY_CHARS or None,
                "status": "proposed" if state.get("status") == "proposed" else None,
                "score": score,
            }
            results.append({k: v for k, v in item.items() if v is not None})
        return {"results": results}

    def list_memories(self, *, limit: int = 50, offset: int = 0, include_proposals: bool = False) -> dict[str, Any]:
        found = self.recall("", limit=10_000, include_proposals=include_proposals)["results"]
        return {"total": len(found), "offset": offset, "memories": found[offset: offset + max(1, min(limit, 500))]}

    # ------------------------------------------------------------- writing

    def _idempotent(self, agent: str, key: str | None) -> dict[str, Any] | None:
        if not key:
            return None
        data = self._read_json(self._idempotency_file) or {}
        hit = data.get(f"{agent}\x1f{key}")
        if hit and time.time() - hit.get("at", 0) < IDEMPOTENCY_SECONDS:
            return hit["result"]
        return None

    def _remember_key(self, agent: str, key: str | None, result: dict[str, Any]) -> None:
        if not key or result.get("outcome") == "rejected":
            return
        now = time.time()
        data = self._read_json(self._idempotency_file) or {}
        data = {k: v for k, v in data.items() if now - v.get("at", 0) < IDEMPOTENCY_SECONDS}
        data[f"{agent}\x1f{key}"] = {"result": result, "at": now}
        self._write_json(self._idempotency_file, data)

    def remember(
        self,
        body: str,
        *,
        title: str | None = None,
        tags: list[str] | None = None,
        source: str | None = None,
        source_title: str | None = None,
        media_type: str | None = None,
        links: list[dict[str, Any]] | None = None,
        valid_from: str | None = None,
        valid_until: str | None = None,
        identifier: str | None = None,
        supersedes: list[str] | None = None,
        provenance_hint: list[dict[str, str]] | None = None,
        idempotency_key: str | None = None,
        principal: dict[str, str] | None = None,
        path: str | None = None,
        origin: str | None = None,
    ) -> dict[str, Any]:
        """Create or revise. `path` is ignored: the server names files. `origin` addresses
        the memory on a revise (runtime 4.1) and is ignored on a create."""
        agent = (principal or {}).get("agent") or self.origin
        if identifier and not UUID_RE.fullmatch(identifier):
            return {"outcome": "rejected", "reason": "unknown_identifier", "identifier": identifier}
        if identifier and origin and origin != self.origin:
            return {"outcome": "rejected", "reason": "unknown_identifier", "identifier": identifier}
        body = note_body(body or "")
        if not body:
            return {"outcome": "rejected", "reason": "invalid", "detail": "body is empty"}
        if supersedes and not identifier:
            return {"outcome": "rejected", "reason": "invalid", "detail": "supersedes needs identifier"}
        if any(looks_like_credential(t) for t in (body, title or "", source or "")):
            return {"outcome": "rejected", "reason": "invalid", "detail": "looks like a credential; credentials are not memory"}
        links = [dict(link) for link in links or [] if isinstance(link, dict)]
        ignored_links = [
            l for l in links
            if l.get("rel") == "supersedes" and (not identifier or l.get("target") == identifier)
        ]
        links = [l for l in links if l not in ignored_links]
        if source is None:
            # Only a plain URL citation becomes the note's source; any other link is kept whole.
            cited = next((
                l for l in links
                if l.get("rel") == "supported_by" and l.get("target") and l.get("type") in (None, "url")
                and set(l) <= {"rel", "type", "target", "title"}
            ), None)
            if cited:
                links.remove(cited)
                source, source_title = str(cited["target"]), source_title or cited.get("title")
        else:
            links = [l for l in links if not (l.get("rel") == "supported_by" and l.get("target") == source)]
        title, source, source_title = _as_text(title), _as_text(source), _as_text(source_title)
        tags = _as_tags(tags)

        with self._lock:
            cached = self._idempotent(agent, idempotency_key)
            if cached:
                return cached
            self.scan()
            if identifier:
                result = self._revise(
                    identifier, supersedes, body=body, title=title, tags=tags, source=source,
                    source_title=source_title, media_type=media_type, links=links,
                    valid_from=valid_from, valid_until=valid_until,
                    provenance_hint=provenance_hint, principal=principal,
                )
            else:
                dup_key = (agent, title, body)
                now = time.monotonic()
                self._recent_saves = {
                    k: v for k, v in self._recent_saves.items() if now - v[0] < DUPLICATE_WINDOW_SECONDS
                }
                if dup_key in self._recent_saves:
                    first = self._recent_saves[dup_key][1]
                    if self._state(first["identifier"]) is not None and first["identifier"] not in self._missing:
                        return first
                result = self._create(
                    body=body, title=title, tags=tags, source=source, source_title=source_title,
                    media_type=media_type, links=links, valid_from=valid_from, valid_until=valid_until,
                    provenance_hint=provenance_hint, principal=principal,
                )
                if result["outcome"] == "created":
                    self._recent_saves[dup_key] = (now, result)
            if path is not None:
                result.setdefault("ignored", []).append("path")
            if origin is not None and not identifier:
                result.setdefault("ignored", []).append("origin")
            if ignored_links:
                # Revision order comes from supersedes; the store writes that link itself.
                result.setdefault("ignored", []).append("links:supersedes")
            self._remember_key(agent, idempotency_key, result)
            return result

    def _create(self, *, body, title, tags, source, source_title, media_type, links, valid_from, valid_until,
                provenance_hint, principal) -> dict[str, Any]:
        ident = str(uuid.uuid4())
        created_at = now_iso()
        provenance, ignored = provenance_for_write(principal, provenance_hint, created_at, self.origin)
        agent = (principal or {}).get("agent")
        folder = INBOX if agent in self.approval_agents else MEMORIES
        path = self._unique_path(folder, title, body, ident)
        state = self._new_revision(
            identifier=ident, parent=None, body=body, title=title, tags=tags, source=source,
            source_title=source_title, media_type=media_type or "text/markdown", provenance=provenance,
            links=links, path=path.relative_to(self.vault).as_posix(), status=self._status_for(folder),
            created_at=created_at, valid_from=valid_from, valid_until=valid_until,
        )
        self._write_note(path, state, body)
        self._write_index()
        result: dict[str, Any] = {"outcome": "created", "identifier": ident, "rev": state["rev"], "path": state["path"]}
        if folder == INBOX:
            result["status"] = "proposed"
        if ignored:
            result["ignored"] = ignored
        return result

    def _revise(self, identifier, supersedes, *, body, title, tags, source, source_title, media_type, links,
                valid_from, valid_until, provenance_hint, principal) -> dict[str, Any]:
        if self._retired(identifier):
            return {"outcome": "rejected", "reason": "forgotten", "identifier": identifier}
        state = self._state(identifier)
        if state is None or identifier in self._missing:
            return {"outcome": "rejected", "reason": "unknown_identifier", "identifier": identifier}
        if not supersedes:
            return {"outcome": "rejected", "reason": "invalid", "identifier": identifier,
                    "detail": "supersedes required with identifier"}
        if supersedes != [state["rev"]]:
            return {"outcome": "rejected", "reason": "stale", "identifier": identifier, "current_rev": state["rev"]}
        if (principal or {}).get("agent") in self.approval_agents and state.get("status") != "proposed":
            return {"outcome": "rejected", "reason": "forbidden", "identifier": identifier,
                    "detail": "changes from this caller need approval; save a new memory instead"}
        note_path = self.vault / state["path"]
        raw_fm, fm = "", {}
        if note_path.is_file():
            try:
                text = note_path.read_bytes().decode("utf-8")
                fm, body_now = parse_note(text)
                raw_fm = split_front_matter(text)[0]
            except (OSError, UnicodeDecodeError, NoteError):
                return {"outcome": "rejected", "reason": "stale", "identifier": identifier, "current_rev": state["rev"],
                        "detail": "the note has changes that cannot be read yet"}
            v = {"title": _as_text(fm.get("title")), "tags": _as_tags(fm.get("tags")),
                 "source": _as_text(fm.get("source")), "source_title": _as_text(fm.get("source_title"))}
            if fingerprint(body_now, v["title"], v["tags"], v["source"], v["source_title"]) != state.get("fingerprint"):
                return {"outcome": "rejected", "reason": "stale", "identifier": identifier, "current_rev": state["rev"],
                        "detail": "the note is being edited"}
        updated_at = now_iso()
        entries, ignored = provenance_for_write(principal, provenance_hint, updated_at, self.origin)
        new = self._new_revision(
            identifier=identifier, parent=state, body=body,
            title=title if title is not None else state.get("title"),
            tags=tags if tags is not None else state.get("tags"),
            source=source if source is not None else state.get("source"),
            source_title=source_title if source_title is not None else state.get("source_title"),
            media_type=media_type or state["media_type"],
            provenance=list(state.get("provenance") or []) + entries,
            links=links or state.get("links"),
            path=state["path"], status=state["status"],
            valid_from=valid_from if valid_from is not None else state.get("valid_from"),
            valid_until=valid_until if valid_until is not None else state.get("valid_until"),
        )
        self._write_note(note_path, new, body, raw_fm, fm)
        self._write_index()
        result: dict[str, Any] = {"outcome": "updated", "identifier": identifier, "rev": new["rev"], "path": new["path"]}
        if ignored:
            result["ignored"] = ignored
        return result

    def forget(
        self,
        identifier: str,
        reason: str = "user_request",
        *,
        rev: str | None = None,
        principal: dict[str, str] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        agent = (principal or {}).get("agent")
        if self.forget_agents is not None and agent not in self.forget_agents:
            return {"outcome": "rejected", "reason": "forbidden", "identifier": identifier}
        if reason not in FORGET_REASONS:
            return {"outcome": "rejected", "reason": "invalid", "detail": f"reason must be one of {', '.join(FORGET_REASONS)}"}
        if not UUID_RE.fullmatch(identifier or ""):
            return {"outcome": "rejected", "reason": "not_found", "identifier": identifier}
        if rev is not None and not REV_RE.fullmatch(rev):
            return {"outcome": "rejected", "reason": "invalid", "identifier": identifier,
                    "detail": "rev names no revision of this memory"}
        with self._lock:
            cached = self._idempotent(agent or self.origin, idempotency_key)
            if cached:
                return cached
            self.scan()
            now = now_iso()
            by = [{"id": agent or self.origin, "kind": "agent" if agent else "system", "contribution": "forgot", "at": now}]
            if self._retired(identifier):
                return {"outcome": "forgotten", "identifier": identifier, "already": True}
            state = self._state(identifier)
            if state is None:
                return {"outcome": "rejected", "reason": "not_found", "identifier": identifier}
            if rev:
                if rev == state["rev"]:
                    result = self._forget_head(state, reason, by, now)
                    self._remember_key(agent or self.origin, idempotency_key, result)
                    return result
                hist = self._history_path(identifier, rev)
                rec = self._read_json(hist)
                if not isinstance(rec, dict):
                    if self._rev_forgotten(identifier, rev):
                        return {"outcome": "forgotten", "identifier": identifier, "rev": rev, "already": True}
                    return {"outcome": "rejected", "reason": "invalid", "identifier": identifier,
                            "detail": "rev names no revision of this memory"}
                hist.unlink()
                state["forgotten_fingerprints"] = list(state.get("forgotten_fingerprints") or []) + [_record_fingerprint(rec)]
                self._write_json(self._state_path(identifier), state)
                tomb = {"identifier": identifier, "rev": rev, "checksum": rec.get("checksum"),
                        "forgotten_at": now, "reason": reason, "provenance": by}
                self._write_json(self._tombstone_dir / f"{identifier}@{rev}.json", tomb)
                result = {"outcome": "forgotten", "identifier": identifier, "rev": rev, "forgotten_at": now}
            else:
                self._delete_note(state)
                shutil.rmtree(self._history_dir / identifier, ignore_errors=True)
                for old in self._tombstone_dir.glob(f"{identifier}@*.json"):
                    old.unlink()
                self._state_path(identifier).unlink(missing_ok=True)
                self._purge_receipts(identifier)
                tomb = {"identifier": identifier, "forgotten_at": now, "reason": reason, "provenance": by}
                self._write_json(self._tombstone_dir / f"{identifier}.json", tomb)
                self._missing.discard(identifier)
                self._write_index()
                result = {"outcome": "forgotten", "identifier": identifier, "forgotten_at": now}
            self._remember_key(agent or self.origin, idempotency_key, result)
            return result

    def _delete_note(self, state: dict[str, Any]) -> None:
        """Delete the memory's note and any copy of it.

        The note at the memory's path is deleted even when its properties do not
        parse, since it still holds the content.
        """
        own = self.vault / state["path"]
        for folder in FOLDERS:
            for path in (self.vault / folder).rglob("*.md"):
                try:
                    if not path.is_file():
                        continue
                    text = path.read_bytes().decode("utf-8", errors="replace")
                    try:
                        ident = str(parse_note(text)[0].get("identifier"))
                    except NoteError:
                        ident = state["identifier"] if path == own else None
                    if ident == state["identifier"]:
                        path.unlink()
                except OSError as exc:
                    self._problems.append({"path": path.relative_to(self.vault).as_posix(),
                                           "problem": f"could not delete forgotten note: {exc.__class__.__name__}"})

    def _purge_receipts(self, identifier: str) -> None:
        data = self._read_json(self._idempotency_file) or {}
        kept = {k: v for k, v in data.items() if (v.get("result") or {}).get("identifier") != identifier}
        if kept != data:
            self._write_json(self._idempotency_file, kept)
        self._recent_saves = {k: v for k, v in self._recent_saves.items() if v[1].get("identifier") != identifier}

    def _forget_head(self, state: dict[str, Any], reason: str, by: list[dict[str, Any]], now: str) -> dict[str, Any]:
        """Forget the current revision (runtime 3.3 rule 3).

        No earlier revision becomes current again. The memory serves nothing until
        a new revision supersedes the forgotten one. The note is deleted, and the
        state keeps no title, tags, source or links of the forgotten revision.
        """
        identifier, rev = state["identifier"], state["rev"]
        if state.get("head_forgotten"):
            return {"outcome": "forgotten", "identifier": identifier, "rev": rev, "already": True}
        rec = self._current(state) or {}
        self._delete_note(state)
        self._history_path(identifier, rev).unlink(missing_ok=True)
        tomb = {"identifier": identifier, "rev": rev, "checksum": rec.get("checksum", state.get("checksum")),
                "forgotten_at": now, "reason": reason, "provenance": by}
        self._write_json(self._tombstone_dir / f"{identifier}@{rev}.json", tomb)
        folder = state["path"].split("/", 1)[0]
        state.update({
            "head_forgotten": True,
            "forgotten_fingerprints": list(state.get("forgotten_fingerprints") or []) + [state.get("fingerprint")],
            "fingerprint": None,
            "title": None, "tags": None, "source": None, "source_title": None,
            "links": [], "checksum": None, "writeback": False,
            # The file name came from the title; the next revision gets a neutral one.
            "path": f"{folder}/{identifier}.md",
        })
        self._write_json(self._state_path(identifier), state)
        self._purge_receipts(identifier)
        self._write_index()
        return {"outcome": "forgotten", "identifier": identifier, "rev": rev, "forgotten_at": now}

    # ------------------------------------------------------------- export

    def manifest(self) -> dict[str, Any]:
        return {
            "protocol_version": "0.6",
            "profiles": ["minimal"],
            "origin": self.origin,
            "exported_at": now_iso(),
            "selection": "snapshot",
            "intent": "copy",
            "media_types": ["text/markdown"],
        }

    def export_all(self, *, history: bool = False, include_proposals: bool = False) -> dict[str, Any]:
        with self._lock:
            self.scan()
            memories = []
            for state in self._all_states():
                if self._retired(state["identifier"]):
                    continue
                if state.get("status") == "proposed" and not include_proposals:
                    continue
                if history:
                    for p in sorted((self._history_dir / state["identifier"]).glob("*.json")):
                        rec = self._read_json(p)
                        if isinstance(rec, dict):
                            memories.append(rec)
                elif state.get("head_forgotten"):
                    for rev in state.get("ancestors") or []:
                        rec = self._read_json(self._history_path(state["identifier"], rev)) if REV_RE.fullmatch(rev) else None
                        if isinstance(rec, dict):
                            memories.append(rec)
                            break
                elif state["identifier"] not in self._missing:
                    rec = self._current(state)
                    if rec is not None:
                        memories.append({**rec, "path": state["path"]})
            tombstones = [t for t in (self._read_json(p) for p in sorted(self._tombstone_dir.glob("*.json"))) if t]
            manifest = self.manifest()
            if history:
                manifest["selection"] = "history"
            return {"manifest": manifest, "memories": memories, "tombstones": tombstones}

    def info(self) -> dict[str, Any]:
        with self._lock:
            self.scan()
            states = [s for s in self._all_states() if not self._retired(s["identifier"]) and not s.get("head_forgotten")]
            return {
                "protocol_version": "0.6",
                "origin": self.origin,
                "vault": str(self.vault),
                "store": "obsidian-vault",
                "memories": sum(1 for s in states if s.get("status") != "proposed" and s["identifier"] not in self._missing),
                "proposals": sum(1 for s in states if s.get("status") == "proposed" and s["identifier"] not in self._missing),
                "missing": sorted(f"{s['identifier']} ({s.get('path')})" for s in states if s["identifier"] in self._missing),
                "problems": self._problems,
                "file_editor": self.file_editor,
            }


def _ts(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def looks_like_credential(text: str) -> bool:
    return any(p.search(text) for p in CREDENTIAL_PATTERNS)


def _record_fingerprint(rec: dict[str, Any]) -> str:
    source = next((l for l in rec.get("links") or [] if l.get("rel") == "supported_by" and l.get("type") == "url"), {})
    return fingerprint(rec.get("body", ""), rec.get("title"), rec.get("tags"), source.get("target"), source.get("title"))


def _authors(provenance: list[dict[str, Any]] | None) -> tuple[str | None, str | None]:
    """The first `authored` id and the latest `edited` id."""
    prov = provenance or []
    saved_by = next((p.get("id") for p in prov if p.get("contribution") == "authored"), None)
    edited_by = next((p.get("id") for p in reversed(prov) if p.get("contribution") == "edited"), None)
    return saved_by, edited_by


def _norm(value: Any) -> Any:
    if isinstance(value, list):
        return [str(v) for v in value] or None
    if value is None or value == "":
        return None
    return str(value)
