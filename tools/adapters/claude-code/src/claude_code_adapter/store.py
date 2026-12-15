"""Filesystem store: maps OMP memories <-> Claude Code markdown on disk.

Profiles claimed: minimal + markdown-loading (SPEC 3.7).
Markdown loading contract (3.6.6 / U-15): root MEMORY.md deferred, topic files
one level down; frontmatter or sidecar metadata; path records place.

Claude compatibility: existing files without OMP frontmatter are still read;
identifiers are synthesised deterministically (UUID5 origin/path), checksums
are computed lazily, missing provenance means auditable=false.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import uuid

from claude_code_adapter.frontmatter import dump_frontmatter, normalize_body, split_frontmatter
from claude_code_adapter.models import (
    Memory,
    Tombstone,
    compute_checksum,
    new_rev,
    now_iso,
    synth_identifier,
    is_iso,
)

# ---------- origin + memory-dir detection ----------

def dashed_for_path(p: Path) -> str:
    """Claude's dashed-cwd: '-' + absolute path with '/' -> '-'."""
    abs_s = str(p.resolve())
    # leading '-' for root slash
    return "-" + abs_s.lstrip("/").replace("/", "-")


def detect_memory_dir(start: Path | None = None) -> Path | None:
    """Try to find the Claude auto-memory directory for the current project.

    1. Find git root from `start` (default CWD) via `git rev-parse`.
    2. Candidate = ~/.claude/projects/<dashed>/memory
    3. Fallback: ./memory, ./.claude/memory (portable / non-Claude usage)
    """
    cwd = (start or Path.cwd()).resolve()
    git_root: Path | None = None
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=cwd,
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        if out:
            git_root = Path(out).resolve()
    except Exception:
        # walk up for .git
        cur = cwd
        for _ in range(12):
            if (cur / ".git").exists():
                git_root = cur
                break
            if cur.parent == cur:
                break
            cur = cur.parent
    if git_root is not None:
        dashed = dashed_for_path(git_root)
        cand = Path.home() / ".claude" / "projects" / dashed / "memory"
        if cand.is_dir():
            return cand
        # Candidate dir missing is still a useful default (will be created on write)
        # Return it if the project is known to Claude (parent dir exists).
        parent = Path.home() / ".claude" / "projects" / dashed
        if parent.exists():
            return cand
    # portable fallbacks
    for candidate in (cwd / "memory", cwd / ".claude" / "memory", cwd / "CLAUDE" / "memory"):
        if candidate.is_dir():
            return candidate
    return None


# ---------- store ----------

WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")


def _iso_from_stat(p: Path) -> str:
    # birthtime where available (macOS st_birthtime)
    try:
        ts = p.stat().st_birthtime  # type: ignore[attr-defined]
    except AttributeError:
        ts = p.stat().st_mtime
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


HINT_CONTRIBUTIONS = ("instructed", "approved", "edited")
MAX_ANCESTORS = 32


def provenance_for_write(
    principal: dict[str, str] | None,
    hints: list[dict[str, str]] | None,
    at: str,
    fallback_id: str,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Provenance entries for one write, per runtime 3.3.

    The authenticated principal is written as `authored` with `kind: agent`.
    A hint is kept only when it names the human the principal belongs to and
    its contribution is `instructed`, `approved` or `edited`; any other hint is
    dropped and listed in the receipt's `ignored`. Without a principal the store
    itself is the author and every hint is dropped.
    """
    human = (principal or {}).get("human")
    instructed: list[dict[str, Any]] = []
    after: list[dict[str, Any]] = []
    ignored: list[str] = []
    for h in hints or []:
        hid = h.get("id")
        contribution = h.get("contribution")
        if not human or hid != human or contribution not in HINT_CONTRIBUTIONS:
            ignored.append(f"provenance_hint:{hid}:{contribution}")
            continue
        entry = {"id": hid, "kind": "human", "contribution": contribution, "at": at}
        (instructed if contribution == "instructed" else after).append(entry)
    if principal and principal.get("agent"):
        author = {"id": principal["agent"], "kind": "agent", "contribution": "authored", "at": at}
    else:
        author = {"id": fallback_id, "kind": "system", "contribution": "authored", "at": at}
    return instructed + [author] + after, ignored


def _parse_scope(scope_val: Any) -> list[str] | None:
    if scope_val is None:
        return None
    if isinstance(scope_val, list):
        return [str(x) for x in scope_val]
    if isinstance(scope_val, str):
        return [scope_val]
    return None


class ClaudeMemoryStore:
    """Backed by one directory of markdown files + optional MEMORY.md index.

    - Unknown/dot-prefixed fields preserved per I-21.
    - Tombstones live under <memory_dir>/.omp/tombstones/<identifier>.json
    - Idempotency keys under <memory_dir>/.omp/idempotency.json (24h TTL in prod;
      here persisted forever until manual cleanup — caller can evict).
    """

    def __init__(
        self,
        memory_dir: str | Path,
        *,
        origin: str | None = None,
        scope_default: str | None = None,
    ):
        self.memory_dir = Path(memory_dir).expanduser().resolve()
        self.scope_default = scope_default
        # origin: manifest origin (global key origin + identifier). If not set,
        # derive from dir path.
        if origin:
            self.origin = origin
        else:
            # Use dashed name if inside ~/.claude/projects, else hash of dir
            try:
                # relative to ~/.claude/projects/<dashed>
                if ".claude/projects" in str(self.memory_dir):
                    parts = str(self.memory_dir).split("/")
                    idx = parts.index("projects")
                    self.origin = f"claude-code:{parts[idx + 1]}"
                else:
                    h = hashlib.sha256(str(self.memory_dir).encode()).hexdigest()[:12]
                    self.origin = f"claude-code:local-{h}"
            except ValueError:
                h = hashlib.sha256(str(self.memory_dir).encode()).hexdigest()[:12]
                self.origin = f"claude-code:local-{h}"

        self._omp_dir = self.memory_dir / ".omp"
        self._tombstone_dir = self._omp_dir / "tombstones"
        self._idempotency_file = self._omp_dir / "idempotency.json"

    # ----- filesystem helpers -----

    def ensure_dirs(self) -> None:
        self.memory_dir.mkdir(parents=True, exist_ok=True)
        self._tombstone_dir.mkdir(parents=True, exist_ok=True)

    def _is_memory_file(self, p: Path) -> bool:
        if not p.is_file():
            return False
        if p.suffix.lower() != ".md":
            return False
        if p.name == "MEMORY.md":
            return False  # index, not a memory
        # skip tombstone dir (not inside memory_dir/.omp anyway)
        if ".omp" in p.parts:
            return False
        return True

    def _iter_files(self) -> list[Path]:
        if not self.memory_dir.is_dir():
            return []
        return sorted(p for p in self.memory_dir.rglob("*.md") if self._is_memory_file(p))

    def _path_for(self, rel: str) -> Path:
        # sanitize: no leading slash, no .., no empty segments
        rel = rel.lstrip("/").strip()
        if not rel or ".." in rel.split("/"):
            raise ValueError(f"invalid path: {rel!r}")
        return self.memory_dir / rel

    def _rel_for(self, abs_path: Path) -> str:
        try:
            return str(abs_path.resolve().relative_to(self.memory_dir.resolve()))
        except ValueError:
            return abs_path.name

    # ----- idempotency -----

    def _load_idempotency(self) -> dict[str, Any]:
        if not self._idempotency_file.is_file():
            return {}
        try:
            return json.loads(self._idempotency_file.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_idempotency(self, data: dict[str, Any]) -> None:
        self.ensure_dirs()
        self._idempotency_file.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def check_idempotency(self, key: str) -> Any | None:
        if not key:
            return None
        data = self._load_idempotency()
        return data.get(key)

    def put_idempotency(self, key: str, result: Any) -> None:
        if not key:
            return
        data = self._load_idempotency()
        data[key] = {"result": result, "at": now_iso()}
        self._save_idempotency(data)

    # ----- tombstones -----

    def _tombstone_path(self, identifier: str) -> Path:
        return self._tombstone_dir / f"{identifier}.json"

    def _read_tombstone(self, identifier: str) -> Tombstone | None:
        p = self._tombstone_path(identifier)
        if not p.is_file():
            return None
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            return Tombstone(
                identifier=raw["identifier"],
                created_at=raw.get("created_at", raw.get("forgotten_at", "")),
                forgotten_at=raw["forgotten_at"],
                reason=raw.get("reason", "user_request"),
                provenance=raw.get("provenance", []),
                rev=raw.get("rev"),
                origin=raw.get("origin", self.origin),
                checksum=raw.get("checksum"),
            )
        except Exception:
            return None

    def is_forgotten(self, identifier: str, rev: str | None = None) -> bool:
        ts = self._read_tombstone(identifier)
        if not ts:
            return False
        if ts.rev is None:
            # whole-memory tombstone: always forgotten
            return True
        if rev is None:
            # caller wants whole memory, but only one rev forgotten
            return False
        return ts.rev == rev

    # ----- parsing -----

    def _load_one(self, path: Path) -> Memory | None:
        try:
            text = path.read_text(encoding="utf-8")
        except Exception:
            return None
        fm, body = split_frontmatter(text)
        body = normalize_body(body)
        rel = self._rel_for(path)
        # Preserve extensions + legacy Claude fields
        # OMP standard keys (SPEC 1.3 + runtime)
        standard_keys = {
            "identifier", "protocol_version", "path", "title", "media_type", "stub",
            "tags", "scope", "created_at", "valid_from", "valid_until", "version",
            "rev", "ancestors", "updated_at", "checksum", "provenance", "evidence",
            "links", "weight", "body", "consent", "risk", "access", "use_constraints",
            "body_encoding", "body_uri", "body_schema", "body_checksum",
            "previous_checksum", "origin", "tombstone", "forgotten_at", "reason",
            "auditable",
        }
        # Separate OMP vs extra
        identifier = fm.get("identifier")
        if not identifier and fm.get("name"):
            # Claude's `name` is often a slug; treat as fallback path hint, not id
            pass
        if not identifier:
            identifier = synth_identifier(self.origin, rel)

        media_type = fm.get("media_type") or ("text/markdown" if path.suffix == ".md" else "text/plain")
        created_at = fm.get("created_at") or fm.get("created") or fm.get("modified") or _iso_from_stat(path)
        if not is_iso(str(created_at)):
            created_at = _iso_from_stat(path)
        updated_at = fm.get("updated_at") or fm.get("modified") or None
        version = fm.get("version")
        rev = fm.get("rev")
        ancestors = fm.get("ancestors")
        title = fm.get("title") or fm.get("description") or None
        tags = fm.get("tags")
        # Claude's type -> tags mapping
        if not tags:
            t = fm.get("type") or (fm.get("metadata") or {}).get("type")
            if t:
                tags = [str(t)]
        else:
            if isinstance(tags, str):
                tags = [tags]
            else:
                tags = [str(x) for x in tags]
        scope = _parse_scope(fm.get("scope")) or (self.scope_default and [self.scope_default]) or None
        valid_from = fm.get("valid_from")
        valid_until = fm.get("valid_until")
        weight = fm.get("weight")
        stub = fm.get("stub")
        provenance = fm.get("provenance")
        evidence = fm.get("evidence")
        links = fm.get("links")
        # WikiLinks in body -> links extraction if not already present
        if not links and body:
            wlinks = WIKILINK_RE.findall(body)
            if wlinks:
                links = [{"target": w.strip(), "rel": "relates_to"} for w in wlinks]
        consent = fm.get("consent")
        risk = fm.get("risk")
        access = fm.get("access")
        use_constraints = fm.get("use_constraints")

        # Derive path field: explicit fm path or rel
        path_field = fm.get("path") or rel

        # Infer title from MEMORY.md? leave None if missing
        # Collect extras: legacy + extensions
        extra: dict[str, Any] = {}
        for k, v in fm.items():
            if k not in standard_keys:
                extra[k] = v

        mem = Memory(
            identifier=str(identifier),
            body=body,
            created_at=str(created_at),
            media_type=str(media_type),
            path=str(path_field) if path_field else None,
            title=str(title) if title else None,
            protocol_version=str(fm.get("protocol_version") or "0.6"),
            tags=tags,
            scope=scope,
            valid_from=str(valid_from) if valid_from else None,
            valid_until=str(valid_until) if valid_until else None,
            version=version,
            rev=str(rev) if rev else None,
            ancestors=list(ancestors) if ancestors else None,
            updated_at=str(updated_at) if updated_at else None,
            provenance=provenance,
            evidence=evidence,
            links=links,
            weight=float(weight) if weight is not None else None,
            stub=bool(stub) if stub is not None else None,
            consent=str(consent) if consent else None,
            risk=str(risk) if risk else None,
            access=access,
            use_constraints=use_constraints,
            extra=extra,
            _file=path,
            _origin=self.origin,
        )
        # Computed over the body as served, so an edit made outside the store is covered.
        mem.checksum = compute_checksum(
            identifier=mem.identifier,
            version=mem.version,
            created_at=mem.created_at,
            updated_at=mem.updated_at,
            media_type=mem.media_type,
            body=mem.body,
            scope=mem.scope,
            access=mem.access,
        )
        return mem

    def load_all(self) -> list[Memory]:
        files = self._iter_files()
        out: list[Memory] = []
        for f in files:
            m = self._load_one(f)
            if m:
                # skip if tombstoned (whole-memory)
                if self.is_forgotten(m.identifier):
                    continue
                out.append(m)
        return out

    def load_one_by_id(self, identifier: str) -> Memory | None:
        # Check tombstone first (whole-memory)
        if self.is_forgotten(identifier):
            return None
        for f in self._iter_files():
            m = self._load_one(f)
            if m and m.identifier == identifier:
                return m
        return None

    # ----- writing -----

    def _write_memory_file(self, mem: Memory) -> Path:
        # Determine file path
        if mem.path:
            try:
                dest = self._path_for(mem.path)
            except ValueError:
                dest = self.memory_dir / f"{mem.identifier}.md"
        else:
            dest = self.memory_dir / f"{mem.identifier}.md"
        dest.parent.mkdir(parents=True, exist_ok=True)
        fm = mem.to_frontmatter()
        body = mem.body or ""
        text = f"---\n{dump_frontmatter(fm)}\n---\n\n{body}"
        if not body.endswith("\n"):
            text += "\n"
        dest.write_text(text, encoding="utf-8")
        mem._file = dest
        mem.path = self._rel_for(dest)
        # Update MEMORY.md index
        self._upsert_memory_index(mem)
        return dest

    def _upsert_memory_index(self, mem: Memory) -> None:
        """Maintain MEMORY.md as ` - [Title](path) — snippet ` index.

        Keeps first 200 lines / 25KB budget respected by preserving one line per
        memory and truncating snippet to ~80 chars.
        """
        index_path = self.memory_dir / "MEMORY.md"
        title = mem.title or (mem.tags and ", ".join(mem.tags)) or mem.identifier[:8]
        snippet = (mem.body or "").strip().splitlines()[0][:100] if mem.body else ""
        snippet = snippet.replace("\n", " ").strip()
        rel = mem.path or (mem._file and self._rel_for(mem._file)) or f"{mem.identifier}.md"
        line = f"- [{title}]({rel})"
        if snippet:
            line += f" — {snippet}"
        try:
            if index_path.is_file():
                existing = index_path.read_text(encoding="utf-8").splitlines()
                # Replace existing entry for same path/identifier
                found = False
                new_lines: list[str] = []
                for ln in existing:
                    if f"]({rel})" in ln or mem.identifier in ln:
                        new_lines.append(line)
                        found = True
                    else:
                        new_lines.append(ln)
                if not found:
                    new_lines.append(line)
                index_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
            else:
                index_path.write_text(line + "\n", encoding="utf-8")
        except Exception:
            # Index update is best-effort; don't fail the write
            pass

    def _remove_from_index(self, identifier: str, path: str | None = None) -> None:
        index_path = self.memory_dir / "MEMORY.md"
        if not index_path.is_file():
            return
        try:
            lines = index_path.read_text(encoding="utf-8").splitlines()
            keep = []
            for ln in lines:
                if identifier in ln:
                    continue
                if path and path in ln:
                    continue
                keep.append(ln)
            index_path.write_text("\n".join(keep) + ("\n" if keep else ""), encoding="utf-8")
        except Exception:
            pass

    # ----- public API (runtime calls) -----

    def remember(
        self,
        body: str,
        *,
        media_type: str | None = None,
        title: str | None = None,
        tags: list[str] | None = None,
        path: str | None = None,
        valid_from: str | None = None,
        valid_until: str | None = None,
        links: list[dict[str, Any]] | None = None,
        evidence: list[Any] | None = None,
        identifier: str | None = None,
        supersedes: list[str] | None = None,
        provenance_hint: list[dict[str, str]] | None = None,
        extra: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        principal: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Runtime `remember` (suggested signature, runtime 4.1).

        Returns receipt dict: {outcome, identifier, rev, heads?, conflict?, reason?, ignored?}
        """
        body = normalize_body(body) if body is not None else body
        # Idempotency
        if idempotency_key:
            cached = self.check_idempotency(idempotency_key)
            if cached:
                return cached["result"]

        ignored: list[str] = []

        # CREATE path: no identifier
        if not identifier:
            new_id = str(uuid.uuid4())
            rev = new_rev()
            created_at = now_iso()
            media_type = media_type or "text/markdown"
            provenance, ignored = provenance_for_write(principal, provenance_hint, created_at, self.origin)

            # scope is system-determined; ignore caller scope attempts
            scope = [self.scope_default] if self.scope_default else None

            rel_path = path or f"{new_id}.md"
            mem = Memory(
                identifier=new_id,
                body=body,
                created_at=created_at,
                media_type=media_type,
                path=rel_path,
                title=title,
                tags=tags,
                valid_from=valid_from,
                valid_until=valid_until,
                links=links,
                evidence=evidence,
                scope=scope,
                provenance=provenance or None,
                rev=rev,
                ancestors=None,
                updated_at=created_at,
                extra=extra or {},
            )
            mem.checksum = compute_checksum(
                identifier=mem.identifier,
                version=mem.version,
                created_at=mem.created_at,
                updated_at=mem.updated_at,
                media_type=mem.media_type,
                body=mem.body,
                scope=mem.scope,
                access=mem.access,
            )
            dest = self._write_memory_file(mem)
            result = {"outcome": "created", "identifier": new_id, "rev": rev, "path": mem.path}
            if ignored:
                result["ignored"] = ignored
            if idempotency_key:
                self.put_idempotency(idempotency_key, result)
            return result

        # REVISE path: identifier present -> supersedes required
        if identifier:
            if self.is_forgotten(identifier):
                return {"outcome": "rejected", "reason": "forgotten", "identifier": identifier}
            existing = self.load_one_by_id(identifier)
            if not existing:
                return {"outcome": "rejected", "reason": "unknown_identifier", "identifier": identifier}
            if not supersedes:
                return {"outcome": "rejected", "reason": "invalid", "identifier": identifier, "detail": "supersedes required with identifier"}
            # Stale check: supersedes must include current head rev
            current_rev = existing.rev
            if current_rev and current_rev not in supersedes:
                # Allow ancestors-based check: if supersedes contains an ancestor, it's still stale
                # without full rev graph we do strict check
                return {"outcome": "rejected", "reason": "stale", "identifier": identifier, "current_rev": current_rev}
            if not current_rev and supersedes != []:
                # existing has no rev; can't match
                return {"outcome": "rejected", "reason": "stale", "identifier": identifier}
            # Apply revision
            new_rev_id = new_rev()
            # ancestors = parents' ancestors + supersedes (runtime 3.2: breadth-first)
            ancestors = []
            if existing.ancestors:
                ancestors.extend(existing.ancestors)
            # nearest first, bounded (SPEC 3.3.1 recommends at least 32)
            ancestors = list(dict.fromkeys(list(supersedes) + ancestors))[:MAX_ANCESTORS]
            updated_at = now_iso()
            # Carry over unchanged fields unless caller overrides
            mem = Memory(
                identifier=identifier,
                body=body if body is not None else existing.body,
                created_at=existing.created_at,
                media_type=media_type or existing.media_type,
                path=path if path is not None else existing.path,
                title=title if title is not None else existing.title,
                tags=tags if tags is not None else existing.tags,
                scope=existing.scope,  # system field preserved
                valid_from=valid_from if valid_from is not None else existing.valid_from,
                valid_until=valid_until if valid_until is not None else existing.valid_until,
                version=existing.version,
                rev=new_rev_id,
                ancestors=ancestors,
                updated_at=updated_at,
                provenance=existing.provenance,  # system maintains; append hint if needed
                evidence=evidence if evidence is not None else existing.evidence,
                links=links if links is not None else existing.links,
                weight=existing.weight,
                stub=existing.stub,
                consent=existing.consent,
                risk=existing.risk,
                access=existing.access,
                use_constraints=existing.use_constraints,
                extra=existing.extra.copy(),
            )
            entries, ignored = provenance_for_write(principal, provenance_hint, updated_at, self.origin)
            mem.provenance = list(mem.provenance or []) + entries

            # Self-targeting supersedes links name this revision's parents only (SPEC 3.3.1);
            # links to older revisions are not carried over, or the head would read as a merge.
            mem.links = [
                link for link in (mem.links or [])
                if not (link.get("rel") == "supersedes" and link.get("target") == identifier)
            ]
            for s in supersedes:
                mem.links.append({"target": identifier, "rel": "supersedes", "rev": s})

            mem.checksum = compute_checksum(
                identifier=mem.identifier,
                version=mem.version,
                created_at=mem.created_at,
                updated_at=mem.updated_at,
                media_type=mem.media_type,
                body=mem.body,
                scope=mem.scope,
                access=mem.access,
            )
            # Remove old file if path changed (rename)
            old_path = existing._file
            dest = self._write_memory_file(mem)
            if old_path and old_path != dest and old_path.is_file():
                try:
                    old_path.unlink()
                except Exception:
                    pass
            result = {"outcome": "updated", "identifier": identifier, "rev": new_rev_id, "path": mem.path}
            if ignored:
                result["ignored"] = ignored
            if idempotency_key:
                self.put_idempotency(idempotency_key, result)
            return result

        return {"outcome": "rejected", "reason": "invalid"}

    def lookup(
        self,
        identifier: str,
        *,
        rev: str | None = None,
        origin: str | None = None,
        valid_at: str | None = None,  # not filtered per SPEC 4.3, but accepted
    ) -> dict[str, Any] | None:
        """Exact read by identity. Returns Memory.to_runtime() or error shape."""
        if self.is_forgotten(identifier):
            return {"error": "not_found", "identifier": identifier}
        # Origin check: if origin != self.origin, not found (no federation)
        if origin and origin != self.origin:
            return {"error": "not_found", "identifier": identifier, "origin": origin}
        mem = self.load_one_by_id(identifier)
        if not mem:
            return {"error": "not_found", "identifier": identifier}
        # rev filter: if rev mismatch, not_found (no history store to return old rev)
        if rev and mem.rev != rev:
            # Could check ancestors but no history; return not_found
            return {"error": "not_found", "identifier": identifier, "rev": rev}
        # Validity is NOT filtered per 4.3, but caller can inspect valid_until
        return {"results": [{"memory": mem.to_runtime(harness=True)}]}

    def recall(
        self,
        query: str,
        *,
        tags: list[str] | None = None,
        path_prefix: str | None = None,
        created_after: str | None = None,
        created_before: str | None = None,
        valid_at: str | None = None,
        limit: int = 10,
        spaces: list[str] | None = None,  # ignored (single-space store)
        cursor: str | None = None,  # not implemented
    ) -> dict[str, Any]:
        """Full-text search with ranking (naive BM25-ish via token counts + recency).

        Filters: tags (all must match), path_prefix, created range, valid_at.
        """
        all_mems = self.load_all()
        # Early filter
        filtered: list[Memory] = []
        for m in all_mems:
            if tags:
                mt = set(m.tags or [])
                if not all(t in mt for t in tags):
                    continue
            if path_prefix and not (m.path or "").startswith(path_prefix):
                continue
            if created_after:
                try:
                    if datetime.fromisoformat(m.created_at.replace("Z", "+00:00")) < datetime.fromisoformat(created_after.replace("Z", "+00:00")):
                        continue
                except ValueError:
                    pass
            if created_before:
                try:
                    if datetime.fromisoformat(m.created_at.replace("Z", "+00:00")) > datetime.fromisoformat(created_before.replace("Z", "+00:00")):
                        continue
                except ValueError:
                    pass
            if valid_at is not None:
                # Exclude expired at valid_at; valid_until in past relative to valid_at
                if m.is_expired(at=valid_at):
                    continue
            else:
                # Default: exclude currently expired (runtime 4.2)
                if m.is_expired():
                    continue
            filtered.append(m)

        # Query matching: tokenize query lower, check body/title/tags/path
        q = (query or "").strip()
        if not q:
            # No query -> return most recent
            filtered.sort(key=lambda m: m.created_at, reverse=True)
            results = [{"memory": m.to_runtime(harness=True), "score": 0.0} for m in filtered[:limit]]
            return {"results": results, "next_cursor": None}

        q_tokens = q.lower().split()
        scored: list[tuple[float, Memory, str | None]] = []
        for m in filtered:
            hay = " ".join(filter(None, [
                m.title or "",
                m.body or "",
                " ".join(m.tags or []),
                m.path or "",
            ])).lower()
            hits = 0
            for tok in q_tokens:
                if tok in hay:
                    # weight title > tags > body
                    if m.title and tok in m.title.lower():
                        hits += 2
                    elif tok in (hay):
                        hits += 1
            if hits == 0:
                continue
            # recency bonus (newer slightly higher)
            try:
                age_days = (datetime.now(timezone.utc) - datetime.fromisoformat(m.created_at.replace("Z", "+00:00"))).days
                rec = max(0, 1 - age_days / 365)
            except Exception:
                rec = 0
            score = hits + rec * 0.5
            # highlight: first snippet containing first token
            hl = None
            body_l = (m.body or "")
            low_body = body_l.lower()
            for tok in q_tokens:
                idx = low_body.find(tok)
                if idx != -1:
                    start = max(0, idx - 40)
                    end = min(len(body_l), idx + 60)
                    hl = body_l[start:end].replace("\n", " ").strip()
                    break
            scored.append((score, m, hl))
        scored.sort(key=lambda x: x[0], reverse=True)
        results = []
        for score, m, hl in scored[:limit]:
            entry: dict[str, Any] = {"memory": m.to_runtime(harness=True), "score": round(float(score), 3)}
            if hl:
                entry["highlight"] = hl
            results.append(entry)
        return {"results": results, "next_cursor": None}

    def forget(
        self,
        identifier: str,
        reason: str = "user_request",
        *,
        rev: str | None = None,
        origin: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Erase content, leave tombstone (SPEC 3.3.6 / runtime 4.4)."""
        allowed = {"user_request", "legal", "retention_expiry", "error"}
        if reason not in allowed:
            return {"outcome": "rejected", "reason": "invalid", "detail": f"reason must be one of {allowed}"}
        if idempotency_key:
            cached = self.check_idempotency(idempotency_key)
            if cached:
                return cached["result"]  # type: ignore
        if origin and origin != self.origin:
            return {"outcome": "rejected", "reason": "not_found", "identifier": identifier}
        mem = self.load_one_by_id(identifier)
        tomb = self._read_tombstone(identifier)
        if tomb:
            # Already forgotten — idempotent
            result = {"outcome": "forgotten", "identifier": identifier, "already": True}
            if idempotency_key:
                self.put_idempotency(idempotency_key, result)
            return result
        if not mem:
            return {"outcome": "rejected", "reason": "not_found", "identifier": identifier}
        # Rev-scoped forget: only that rev (keeps memory but empties that rev's content)
        # Without history store we can't keep older rev content; treat rev-scoped as
        # emptied file with tombstone referencing that rev.
        # Whole-memory forget: retire identifier.
        if rev and mem.rev != rev:
            return {"outcome": "rejected", "reason": "invalid", "detail": "rev mismatch"}
        # Build tombstone
        now = now_iso()
        tombstone = Tombstone(
            identifier=identifier,
            created_at=mem.created_at,
            forgotten_at=now,
            reason=reason,
            provenance=[{"id": self.origin, "kind": "system", "contribution": "forgot", "at": now}],
            rev=rev,
            origin=self.origin,
            # SPEC 3.3.4: checksum only on a tombstone for one revision
            checksum=mem.checksum if rev else None,
        )
        # Persist tombstone
        self.ensure_dirs()
        self._tombstone_path(identifier).write_text(
            json.dumps(tombstone.to_dict(), indent=2), encoding="utf-8"
        )
        # Delete file
        if mem._file and mem._file.is_file():
            try:
                mem._file.unlink()
            except Exception:
                pass
        # Update MEMORY.md index
        self._remove_from_index(identifier, mem.path)
        result = {"outcome": "forgotten", "identifier": identifier, "forgotten_at": now, "rev": rev}
        if idempotency_key:
            self.put_idempotency(idempotency_key, result)
        return result

    # ----- capability + manifest -----

    def capability(self) -> dict[str, Any]:
        return {
            "protocol_version": "0.6",
            "origin": self.origin,
            "memory_dir": str(self.memory_dir),
            "profiles": ["minimal", "markdown-loading"],
            "runtime": {
                "calls": {
                    "remember": True,
                    "recall": True,
                    "lookup": True,
                    "forget": True,
                    "observe": False,
                    "decorate": False,
                },
                "bindings": ["mcp"],
                "system_fields": "reject",
                "recall": {"shape": False, "extra_parameters": [], "risk_assessed": False},
                "async_remember": False,
            },
            "store": {
                "kind": "claude-code-markdown",
                "media_types": ["text/markdown", "text/plain"],
                "path_roots": [str(self.memory_dir)],
            },
        }

    def manifest(self) -> dict[str, Any]:
        return {
            "protocol_version": "0.6",
            "profiles": ["minimal", "markdown-loading"],
            "origin": self.origin,
            "exported_at": now_iso(),
            "selection": "snapshot",
            "intent": "copy",
            "media_types": ["text/markdown", "text/plain"],
        }

    def export_all(self) -> dict[str, Any]:
        memories = [m.to_interchange() for m in self.load_all()]
        # Tombstones as separate array (SPEC example)
        tombstones = []
        if self._tombstone_dir.is_dir():
            for p in sorted(self._tombstone_dir.glob("*.json")):
                try:
                    tombstones.append(json.loads(p.read_text(encoding="utf-8")))
                except Exception:
                    continue
        return {"manifest": self.manifest(), "memories": memories, "tombstones": tombstones}
