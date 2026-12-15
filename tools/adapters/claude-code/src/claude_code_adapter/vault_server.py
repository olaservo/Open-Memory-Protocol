"""MCP server for memories kept as notes in an Obsidian vault (see vault.py)."""

from __future__ import annotations

import logging
import os
import sys
import threading
from pathlib import Path
from typing import Any

try:  # mcp 2.x where FastMCP was renamed to MCPServer
    from mcp.server.mcpserver import MCPServer as FastMCP  # type: ignore[attr-defined]
    from mcp.server.mcpserver.context import Context  # type: ignore[attr-defined]
except (ModuleNotFoundError, ImportError):
    from mcp.server.fastmcp import Context, FastMCP  # type: ignore[no-redef]

from claude_code_adapter.http_app import Client, build_http_app, load_clients, principal_from_headers
from claude_code_adapter.vault import VaultBusy, VaultStore, WriterLock

log = logging.getLogger(__name__)


def create_vault_mcp(
    store: VaultStore,
    *,
    clients: list[Client] | None = None,
    default_principal: dict[str, str] | None = None,
) -> FastMCP:
    mcp = FastMCP(
        name="omp-obsidian-vault",
        instructions=(
            "Open Memory Protocol memories kept as notes in an Obsidian vault. "
            "omp_recall searches and returns short results. omp_lookup reads one memory in full, "
            "or an earlier revision by rev. omp_remember saves or revises. "
            "To revise, pass identifier and supersedes with the current rev; a stale rejection means "
            "the note changed or is still being edited, so look it up again. "
            "A note the vault owner edits in Obsidian becomes a new revision once it has been unchanged "
            "for a few seconds, and edited_by says who edited it. "
            "Saves from a client that needs approval go to inbox/ as proposals until the owner moves them "
            "to memories/; such a client can revise only its own proposals."
        ),
    )

    def principal(ctx: Context | None, tool: str) -> dict[str, str] | None:
        if clients:
            who = principal_from_headers(clients, ctx.headers if ctx is not None else None)
        else:
            who = default_principal
        log.info("%s from %s", tool, (who or {}).get("agent", "(no token)"))
        return who

    @mcp.tool()
    def omp_info(ctx: Context | None = None) -> dict[str, Any]:
        """Store status: counts, missing notes and notes that could not be read, and `caller`:
        the agent this connection saves as and the human it acts for."""
        who = principal(ctx, "omp_info")
        return {**store.info(), "caller": who}

    @mcp.tool()
    def omp_recall(
        query: str,
        tags: list[str] | None = None,
        limit: int = 5,
        include_proposals: bool = False,
        valid_at: str | None = None,
        created_after: str | None = None,
        created_before: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Search memories. Each result has identifier, rev, title, source, source_title, updated_at,
        saved_by, edited_by and the first 300 characters of the body. Use omp_lookup for the full memory."""
        principal(ctx, "omp_recall")
        return store.recall(
            query, tags=tags, limit=limit, include_proposals=include_proposals,
            valid_at=valid_at, created_after=created_after, created_before=created_before,
        )

    @mcp.tool()
    def omp_lookup(
        identifier: str,
        rev: str | None = None,
        include_proposals: bool = False,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Read one memory in full, with provenance, ancestors and links.
        Pass rev to read an earlier revision, for example the first entry in ancestors."""
        principal(ctx, "omp_lookup")
        return store.lookup(identifier, rev=rev, include_proposals=include_proposals)

    @mcp.tool()
    def omp_remember(
        body: str,
        title: str | None = None,
        tags: list[str] | None = None,
        source: str | None = None,
        source_title: str | None = None,
        identifier: str | None = None,
        supersedes: list[str] | None = None,
        links: list[dict[str, Any]] | None = None,
        media_type: str | None = None,
        valid_from: str | None = None,
        valid_until: str | None = None,
        idempotency_key: str | None = None,
        provenance_hint: list[dict[str, str]] | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Save a memory, or revise one by passing identifier and supersedes=[its current rev].

        source is the address the memory is based on, such as a book:// URI, and source_title its
        human-readable name. Some callers' saves wait for approval and come back with status proposed.
        The caller is recorded as the author. Each provenance_hint entry is
        {"id": "<human id>", "contribution": "instructed" | "approved" | "edited"}, for example
        {"id": "user:ola", "contribution": "instructed"} when that person asked for the save. An entry is kept
        only when its id is the human the caller acts for (omp_info gives it as caller.human).
        """
        return store.remember(
            body,
            title=title,
            tags=tags,
            source=source,
            source_title=source_title,
            identifier=identifier,
            supersedes=supersedes,
            links=links,
            media_type=media_type,
            valid_from=valid_from,
            valid_until=valid_until,
            idempotency_key=idempotency_key,
            provenance_hint=provenance_hint,
            principal=principal(ctx, "omp_remember"),
        )

    @mcp.tool()
    def omp_forget(
        identifier: str,
        reason: str = "user_request",
        rev: str | None = None,
        idempotency_key: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Erase a memory and its history, leaving a tombstone. With rev, erase that revision only; if it is
        the current one, the memory serves nothing until a new revision supersedes it.
        reason: user_request, legal, retention_expiry or error."""
        return store.forget(identifier, reason, rev=rev, principal=principal(ctx, "omp_forget"), idempotency_key=idempotency_key)

    @mcp.tool()
    def omp_list_memories(
        limit: int = 50, offset: int = 0, include_proposals: bool = False, ctx: Context | None = None
    ) -> dict[str, Any]:
        """List memories, most recently changed first, in the short recall shape."""
        principal(ctx, "omp_list_memories")
        return store.list_memories(limit=limit, offset=offset, include_proposals=include_proposals)

    @mcp.tool()
    def omp_export(history: bool = False, include_proposals: bool = False, ctx: Context | None = None) -> dict[str, Any]:
        """Export as an OMP manifest with memories and tombstones. history=True includes every kept revision."""
        principal(ctx, "omp_export")
        return store.export_all(history=history, include_proposals=include_proposals)

    mcp._omp_store = store  # type: ignore[attr-defined]
    return mcp


def _scan_loop(store: VaultStore, interval: float, stop: threading.Event) -> None:
    while not stop.wait(interval):
        try:
            store.scan()
        except Exception:  # keep scanning after a bad file or a transient error
            log.exception("scan failed")


def run_vault(
    vault: str,
    *,
    origin: str | None = None,
    file_editor: str | None = None,
    scan_interval: float = 5.0,
    quiet_seconds: float = 10.0,
    transport: str = "stdio",
    host: str = "127.0.0.1",
    port: int = 3040,
    allowed_hosts: list[str] | None = None,
    clients_file: str | None = None,
) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if os.environ.get("OMP_LOG_FILE"):
        handlers.append(logging.FileHandler(os.environ["OMP_LOG_FILE"], encoding="utf-8"))
    logging.basicConfig(
        level=os.environ.get("OMP_LOG_LEVEL", "INFO").upper(),
        handlers=handlers,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    vault_path = Path(vault).expanduser().resolve()
    lock = WriterLock(vault_path)
    try:
        lock.acquire()
    except VaultBusy as exc:
        raise SystemExit(str(exc)) from None

    clients: list[Client] | None = None
    if transport == "http":
        clients_file = clients_file or os.environ.get("OMP_CLIENTS_FILE")
        if not clients_file:
            raise SystemExit("HTTP needs a clients file (--clients-file or OMP_CLIENTS_FILE)")
        clients = load_clients(clients_file)
    elif transport != "stdio":
        raise SystemExit(f"unknown transport: {transport}")

    store = VaultStore(
        vault_path,
        origin=origin,
        file_editor=file_editor,
        approval_agents={c.agent for c in clients or [] if c.needs_approval},
        forget_agents={c.agent for c in clients if c.can_forget} if clients else None,
        quiet_seconds=quiet_seconds,
    )
    store.scan()
    stop = threading.Event()
    threading.Thread(target=_scan_loop, args=(store, scan_interval, stop), daemon=True, name="vault-scan").start()
    log.info("omp-obsidian-vault: vault=%s origin=%s file_editor=%s", vault_path, store.origin, file_editor or "(none)")
    mcp = create_vault_mcp(store, clients=clients)
    try:
        if transport == "stdio":
            mcp.run(transport="stdio")
            return
        hosts = allowed_hosts or [f"127.0.0.1:{port}", f"localhost:{port}"]
        app = build_http_app(mcp, clients or [], hosts)
        log.info("omp-obsidian-vault: http://%s:%d/mcp, hosts %s, %d clients", host, port, ", ".join(hosts), len(clients or []))
        import uvicorn

        uvicorn.run(app, host=host, port=port, log_level=os.environ.get("OMP_LOG_LEVEL", "info").lower())
    finally:
        stop.set()
        lock.release()
