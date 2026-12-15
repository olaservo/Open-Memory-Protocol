"""MCP server exposing OMP runtime tools over Claude Code's markdown store."""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Any

try:  # mcp 2.x where FastMCP was renamed to MCPServer
    from mcp.server.mcpserver import MCPServer as FastMCP  # type: ignore[attr-defined]
    from mcp.server.mcpserver.context import Context  # type: ignore[attr-defined]
except (ModuleNotFoundError, ImportError):
    from mcp.server.fastmcp import Context, FastMCP  # type: ignore[no-redef]

from claude_code_adapter.http_app import Client, build_http_app, load_clients, principal_from_headers
from claude_code_adapter.store import ClaudeMemoryStore, detect_memory_dir

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# MCP setup
# ---------------------------------------------------------------------------

def _resolve_memory_dir(cli_dir: str | None) -> Path:
    if cli_dir:
        return Path(cli_dir).expanduser().resolve()
    env_dir = os.environ.get("CLAUDE_MEMORY_DIR") or os.environ.get("OMP_MEMORY_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    detected = detect_memory_dir()
    if detected:
        return detected
    # fallback: local ./memory
    return (Path.cwd() / "memory").resolve()


def create_mcp(
    memory_dir: Path,
    origin: str | None = None,
    scope_default: str | None = None,
    *,
    clients: list[Client] | None = None,
    default_principal: dict[str, str] | None = None,
) -> FastMCP:
    """Build the server.

    Over HTTP, `clients` maps each bearer token to the agent writing and the
    human it acts for. Over stdio there are no headers, so `default_principal`
    names the caller, if anyone does.
    """
    store = ClaudeMemoryStore(memory_dir, origin=origin, scope_default=scope_default)

    def principal(ctx: Context | None) -> dict[str, str] | None:
        if clients:
            headers = ctx.headers if ctx is not None else None
            return principal_from_headers(clients, headers)
        return default_principal

    mcp = FastMCP(
        name="omp-claude-code",
        instructions=(
            "Open Memory Protocol (OMP) adapter for Claude Code's markdown-on-disk memory. "
            "Implements SPEC.md v0.6 minimal + markdown-loading profiles: remember (create/revise), "
            "recall (search), lookup (exact fetch by id), forget (tombstone). "
            "Backed by ~/.claude/projects/<dashed>/memory/ (auto-detected) or --memory-dir. "
            "Use omp_remember to store, omp_recall to search, omp_lookup for exact id, omp_forget to erase."
        ),
    )

    # ---------- helpers for tool responses ----------
    # FastMCP tools may be sync or async; keep them sync (store is sync).

    @mcp.tool()
    def omp_info(ctx: Context | None = None) -> dict[str, Any]:
        """Capability declaration and store status (protocol_version, profiles, origin, memory_dir)."""
        info = store.capability()
        info["memory_count"] = len(store.load_all())
        info["memory_dir_exists"] = store.memory_dir.is_dir()
        return info

    @mcp.tool()
    def omp_list_memories(
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """List all stored memories (interchange metadata + runtime body). Paginated by offset/limit."""
        all_mems = store.load_all()
        # sort most-recent first
        all_mems.sort(key=lambda m: m.updated_at or m.created_at, reverse=True)
        total = len(all_mems)
        slice_mems = all_mems[offset: offset + max(1, min(limit, 500))]
        return {
            "total": total,
            "offset": offset,
            "limit": limit,
            "origin": store.origin,
            "memories": [m.to_runtime(harness=True) for m in slice_mems],
        }

    @mcp.tool()
    def omp_recall(
        query: str,
        tags: list[str] | None = None,
        path_prefix: str | None = None,
        created_after: str | None = None,
        created_before: str | None = None,
        valid_at: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Search memories by free text + filters. Returns {results: [{memory, score, highlight}]}.

        Filters: tags (all must match), path_prefix, created_after/before (ISO-8601),
        valid_at (exclude expired at that timestamp; default now).
        """
        return store.recall(
            query=query,
            tags=tags,
            path_prefix=path_prefix,
            created_after=created_after,
            created_before=created_before,
            valid_at=valid_at,
            limit=max(1, min(limit, 100)),
        )

    @mcp.tool()
    def omp_lookup(
        identifier: str,
        rev: str | None = None,
        origin: str | None = None,
    ) -> dict[str, Any]:
        """Exact fetch by identifier (and optional rev/origin). Returns {results: [{memory}]} or {error: not_found}."""
        result = store.lookup(identifier, rev=rev, origin=origin)
        if not result:
            return {"error": "not_found", "identifier": identifier}
        return result

    @mcp.tool()
    def omp_remember(
        body: str,
        title: str | None = None,
        tags: list[str] | None = None,
        path: str | None = None,
        media_type: str | None = None,
        valid_from: str | None = None,
        valid_until: str | None = None,
        links: list[dict[str, Any]] | None = None,
        evidence: list[Any] | None = None,
        identifier: str | None = None,
        supersedes: list[str] | None = None,
        idempotency_key: str | None = None,
        # provenance is system-controlled; only hint accepted
        provenance_hint: list[dict[str, str]] | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Create or revise a memory.

        Create: omit identifier. Returns {outcome: created, identifier, rev}.
        Revise: provide identifier + supersedes=[current rev]. Returns {outcome: updated, identifier, rev}
                or {outcome: rejected, reason: stale|unknown_identifier|forbidden|forgotten|invalid}.
        System fields (scope, provenance, checksum, rev) are server-assigned and any agent-supplied values are ignored.
        The caller is recorded as the author. A provenance_hint entry is kept only when it names the human the
        caller acts for, with contribution instructed, approved or edited; others are listed in `ignored`.
        """
        return store.remember(
            body=body,
            media_type=media_type,
            title=title,
            tags=tags,
            path=path,
            valid_from=valid_from,
            valid_until=valid_until,
            links=links,
            evidence=evidence,
            identifier=identifier,
            supersedes=supersedes,
            provenance_hint=provenance_hint,
            idempotency_key=idempotency_key,
            principal=principal(ctx),
        )

    @mcp.tool()
    def omp_forget(
        identifier: str,
        reason: str = "user_request",
        rev: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Erase a memory (tombstone + anti-resurrection). reason: user_request|legal|retention_expiry|error.

        When rev is omitted the whole memory is retired; with rev only that revision's content is erased
        (keeps identifier for this minimal store). Subsequent remember with same identifier is rejected.
        """
        return store.forget(identifier, reason=reason, rev=rev, idempotency_key=idempotency_key)

    @mcp.tool()
    def omp_export(
        include_bodies: bool = True,
    ) -> dict[str, Any]:
        """Export all memories + tombstones as OMP snapshot manifest (copy intent)."""
        data = store.export_all()
        if not include_bodies:
            for m in data["memories"]:
                m["body"] = f"[stub: {len(m.get('body',''))} chars; media_type={m.get('media_type')}]"
                m["stub"] = True
        return data

    # Keep the store reachable for testing / lifespan-less usage
    mcp._omp_store = store  # type: ignore[attr-defined]
    return mcp


def run(
    memory_dir: str | None = None,
    origin: str | None = None,
    scope_default: str | None = None,
    *,
    transport: str = "stdio",
    host: str = "127.0.0.1",
    port: int = 3040,
    allowed_hosts: list[str] | None = None,
    clients_file: str | None = None,
) -> None:
    """Start the MCP server over stdio, or over streamable HTTP at /mcp."""
    logging.basicConfig(
        level=os.environ.get("OMP_LOG_LEVEL", "INFO").upper(),
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    dir_path = _resolve_memory_dir(memory_dir)
    log.info("omp-claude-code: memory_dir=%s origin=%s transport=%s", dir_path, origin or "(auto)", transport)
    if transport == "stdio":
        mcp = create_mcp(dir_path, origin=origin, scope_default=scope_default)
        mcp.run(transport="stdio")
        return
    if transport != "http":
        raise SystemExit(f"unknown transport: {transport}")
    clients_file = clients_file or os.environ.get("OMP_CLIENTS_FILE")
    if not clients_file:
        raise SystemExit("HTTP needs a clients file (--clients-file or OMP_CLIENTS_FILE)")
    clients = load_clients(clients_file)
    hosts = allowed_hosts or [f"127.0.0.1:{port}", f"localhost:{port}"]
    mcp = create_mcp(dir_path, origin=origin, scope_default=scope_default, clients=clients)
    app = build_http_app(mcp, clients, hosts)
    log.info("omp-claude-code: http://%s:%d/mcp, hosts %s, %d clients", host, port, ", ".join(hosts), len(clients))

    import uvicorn

    uvicorn.run(app, host=host, port=port, log_level=os.environ.get("OMP_LOG_LEVEL", "info").lower())
