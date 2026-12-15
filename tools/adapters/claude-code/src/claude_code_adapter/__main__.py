"""CLI entrypoint: omp-claude-code — parity with MCP tools.

Provides the same functionality via shell as via MCP, so users can drive
the Claude Code markdown backend without an MCP client.

Global options (before subcommand): --memory-dir, --origin, --scope
Subcommands:                         serve, info, doctor, list, recall/search,
                                     lookup/get, remember/add, forget/delete, export

Exit codes: 0 on success, 1 on logical rejection (stale, not_found, invalid, forgotten),
            2 on argument/usage error.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any


from claude_code_adapter import __version__
from claude_code_adapter.store import detect_memory_dir, dashed_for_path

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _store_from_args(args: argparse.Namespace):
    from claude_code_adapter.store import ClaudeMemoryStore
    from claude_code_adapter.server import _resolve_memory_dir

    md = _resolve_memory_dir(args.memory_dir)
    return ClaudeMemoryStore(md, origin=getattr(args, "origin", None), scope_default=getattr(args, "scope", None))


def _jprint(obj: Any, pretty: bool = True) -> None:
    json.dump(obj, sys.stdout, indent=2 if pretty else None, ensure_ascii=False)
    sys.stdout.write("\n")


def _parse_tags(s: str | None) -> list[str] | None:
    if not s:
        return None
    # allow "a,b" and repeated --tags via caller already joining
    parts = [p.strip() for p in s.split(",") if p.strip()]
    return parts or None


def _parse_tags_multi(values: list[str] | None) -> list[str] | None:
    if not values:
        return None
    out: list[str] = []
    for v in values:
        out.extend([p.strip() for p in v.split(",") if p.strip()])
    return out or None


def _parse_json_arg(raw: str | None, label: str) -> Any | None:
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        sys.stderr.write(f"error: --{label} must be valid JSON: {e}\n")
        sys.stderr.write(f"  value was: {raw!r}\n")
        sys.exit(2)


def _read_body(args: argparse.Namespace) -> str:
    if getattr(args, "body", None) is not None:
        return args.body
    if getattr(args, "body_file", None):
        p = Path(args.body_file).expanduser()
        if not p.is_file():
            sys.stderr.write(f"error: --body-file not found: {p}\n")
            sys.exit(2)
        return p.read_text(encoding="utf-8")
    # stdin pipe / tty?
    if not sys.stdin.isatty():
        data = sys.stdin.read()
        if data.strip():
            return data
    sys.stderr.write("error: --body, --body-file, or stdin is required\n")
    sys.stderr.write("  example: omp-claude-code remember --body \"hello\" --title \"greeting\"\n")
    sys.exit(2)


def _human_memory_line(m: Any, score: Any = None, highlight: str | None = None) -> str:
    # m is runtime dict — keep the full UUID so it can be copied into `get`
    ident = m.get("identifier", "?")
    title = m.get("title") or m.get("path") or ""
    tags = ",".join(m.get("tags") or [])
    head = f"{ident}  {title}"
    if tags:
        head += f"  [{tags}]"
    if score is not None:
        head += f"  score={score}"
    if highlight:
        head += f"\n      …{highlight}…"
    elif m.get("body"):
        preview = m["body"].strip().splitlines()[0][:100]
        if preview:
            head += f"\n      {preview}"
    return head


# ---------------------------------------------------------------------------
# subcommand implementations — keep 1:1 with MCP tools
# ---------------------------------------------------------------------------

def cmd_serve(args: argparse.Namespace) -> None:
    if getattr(args, "vault", None):
        from claude_code_adapter.vault_server import run_vault

        run_vault(
            args.vault,
            origin=args.origin,
            file_editor=args.file_editor,
            scan_interval=args.scan_interval,
            transport=args.transport,
            host=args.host,
            port=args.port,
            allowed_hosts=args.allowed_host,
            clients_file=args.clients_file,
        )
        return

    from claude_code_adapter.server import run

    run(
        memory_dir=args.memory_dir,
        origin=args.origin,
        scope_default=args.scope,
        transport=getattr(args, "transport", "stdio"),
        host=getattr(args, "host", "127.0.0.1"),
        port=getattr(args, "port", 3040),
        allowed_hosts=getattr(args, "allowed_host", None),
        clients_file=getattr(args, "clients_file", None),
    )


def cmd_info(args: argparse.Namespace) -> None:
    from claude_code_adapter.store import ClaudeMemoryStore
    from claude_code_adapter.server import _resolve_memory_dir

    md = _resolve_memory_dir(args.memory_dir)
    store = ClaudeMemoryStore(md, origin=args.origin, scope_default=args.scope)
    info = store.capability()
    info["memory_dir_exists"] = md.is_dir()
    info["memory_count"] = len(store.load_all()) if md.is_dir() else 0
    info["version"] = __version__
    if getattr(args, "json", False):
        _jprint(info)
    else:
        _jprint(info)


def cmd_doctor(args: argparse.Namespace) -> None:
    from claude_code_adapter.store import ClaudeMemoryStore
    from claude_code_adapter.server import _resolve_memory_dir

    cwd = Path.cwd()
    print(f"omp-claude-code {__version__}")
    print(f"cwd: {cwd}")
    try:
        import mcp  # type: ignore

        # mcp 1.x has no __version__ on package; try importlib.metadata
        try:
            import importlib.metadata as im

            v = im.version("mcp")
        except Exception:
            v = getattr(mcp, "__version__", "unknown")
        print(f"mcp: {v}")
    except Exception as e:
        print(f"mcp: not installed ({e})")
    print(f"python: {sys.version.split()[0]}")

    git_root = None
    try:
        import subprocess

        out = subprocess.check_output(
            ["git", "rev-parse", "--show-toplevel"], cwd=cwd, stderr=subprocess.DEVNULL, text=True
        ).strip()
        if out:
            git_root = out
            print(f"git root: {git_root}")
            print(f"dashed: {dashed_for_path(Path(git_root))}")
    except Exception as e:
        print(f"git root: (none: {e})")

    detected = detect_memory_dir()
    print(f"detected memory_dir: {detected or '(none)'}")
    for cand in [Path.home() / ".claude" / "CLAUDE.md", Path.home() / ".claude" / "projects"]:
        print(f"  {cand}: {'exists' if cand.exists() else 'missing'}")

    md = _resolve_memory_dir(args.memory_dir)
    print(f"resolved memory_dir: {md} ({'exists' if md.is_dir() else 'missing'})")
    if md.is_dir():
        store = ClaudeMemoryStore(md, origin=args.origin, scope_default=args.scope)
        memories = store.load_all()
        print(f"memories: {len(memories)}")
        for m in memories[:10]:
            print(f"  - {m.identifier}  {m.title or m.path}  tags={m.tags}  rev={m.rev}")
    else:
        print("tip: create it with `omp-claude-code remember --body \"hello\"`")


def cmd_list(args: argparse.Namespace) -> None:
    store = _store_from_args(args)
    all_mems = store.load_all()
    all_mems.sort(key=lambda m: m.updated_at or m.created_at, reverse=True)
    total = len(all_mems)
    limit = max(1, min(args.limit, 500))
    offset = max(0, args.offset)
    slice_mems = all_mems[offset : offset + limit]

    if args.json:
        payload: dict[str, Any] = {
            "total": total,
            "offset": offset,
            "limit": limit,
            "origin": store.origin,
            "memory_dir": str(store.memory_dir),
        }
        if args.raw:
            payload["memories"] = [m.to_interchange() for m in slice_mems]
        else:
            payload["memories"] = [m.to_runtime(harness=True) for m in slice_mems]
        _jprint(payload)
        return

    # human output
    print(f"# {total} memories in {store.memory_dir} (origin {store.origin}) — showing {offset}..{offset+len(slice_mems)-1}")
    if not slice_mems:
        print("(empty — try: omp-claude-code remember --body \"hello world\" --title \"greeting\")")
        return
    for m in slice_mems:
        rt = m.to_runtime(harness=True)
        print(_human_memory_line(rt))
        if args.verbose:
            print(f"     path={m.path}  created_at={m.created_at}  rev={m.rev}  checksum={m.checksum}")
    if total > offset + limit:
        print(f"\n… {total - (offset+limit)} more (use --offset {offset+limit})")


def cmd_recall(args: argparse.Namespace) -> None:
    store = _store_from_args(args)
    tags = _parse_tags_multi(getattr(args, "tags", None))
    result = store.recall(
        query=args.query,
        tags=tags,
        path_prefix=args.path_prefix,
        created_after=args.created_after,
        created_before=args.created_before,
        valid_at=args.valid_at,
        limit=max(1, min(args.limit, 100)),
    )
    if args.json:
        _jprint(result)
        return
    # human output — matches MCP result shape but pretty
    results = result.get("results") or []
    if not results:
        print(f"(no matches for {args.query!r})")
        if tags:
            print(f"  tags filter: {tags}")
        return
    print(f"# {len(results)} results for {args.query!r}")
    for entry in results:
        mem = entry.get("memory") or {}
        score = entry.get("score")
        highlight = entry.get("highlight")
        print(_human_memory_line(mem, score=score, highlight=highlight))
        if args.verbose:
            if mem.get("path"):
                print(f"     path={mem['path']}  identifier={mem['identifier']}")
            if mem.get("evidence"):
                print(f"     evidence={json.dumps(mem['evidence'])}")


def cmd_lookup(args: argparse.Namespace) -> None:
    store = _store_from_args(args)
    result = store.lookup(args.identifier, rev=args.rev, origin=args.origin_arg)
    if not result or result.get("error"):
        payload = result or {"error": "not_found", "identifier": args.identifier}
        if args.json or getattr(args, "full", False):
            _jprint(payload)
        else:
            sys.stderr.write(f"not_found: {args.identifier}")
            if args.rev:
                sys.stderr.write(f" rev={args.rev}")
            sys.stderr.write("\n")
            if payload.get("reason"):
                sys.stderr.write(f"  reason: {payload['reason']}\n")
        sys.exit(1)

    # success — result is {"results": [{"memory": {...}}]}
    mem = result["results"][0]["memory"] if result.get("results") else {}
    if args.json or args.raw:
        # raw = interchange view (full metadata); default json = runtime harness shape
        if args.raw:
            # reload via store to get interchange; lookup runtime otherwise
            full = store.load_one_by_id(args.identifier)
            _jprint(full.to_interchange() if full else mem)
        else:
            _jprint(result)
        return

    # human: show header + body
    print(f"# {mem.get('title') or mem.get('path') or mem.get('identifier')}")
    print(f"identifier: {mem.get('identifier')}  rev: {mem.get('rev')}")
    if mem.get("path"):
        print(f"path: {mem['path']}")
    if mem.get("tags"):
        print(f"tags: {', '.join(mem['tags'])}")
    for k in ("created_at", "updated_at", "valid_from", "valid_until", "checksum", "protocol_version"):
        if mem.get(k):
            print(f"{k}: {mem[k]}")
    if mem.get("provenance"):
        print(f"provenance: {json.dumps(mem['provenance'], ensure_ascii=False)}")
    if mem.get("links"):
        print(f"links: {json.dumps(mem['links'], ensure_ascii=False)}")
    if mem.get("evidence"):
        print(f"evidence: {json.dumps(mem['evidence'], ensure_ascii=False)}")
    print(f"auditable: {mem.get('auditable')}")
    print("---")
    print(mem.get("body") or "")


def cmd_remember(args: argparse.Namespace) -> None:
    store = _store_from_args(args)
    body = _read_body(args)
    tags = _parse_tags(getattr(args, "tags", None))
    links = _parse_json_arg(getattr(args, "links", None), "links")
    evidence = _parse_json_arg(getattr(args, "evidence", None), "evidence")
    prov_hint = _parse_json_arg(getattr(args, "provenance_hint", None), "provenance-hint")
    extra = _parse_json_arg(getattr(args, "extra", None), "extra")

    supersedes: list[str] | None = None
    if getattr(args, "supersedes", None):
        supersedes = [s.strip() for s in args.supersedes.split(",") if s.strip()]

    result = store.remember(
        body=body,
        media_type=getattr(args, "media_type", None),
        title=getattr(args, "title", None),
        tags=tags,
        path=getattr(args, "path", None),
        valid_from=getattr(args, "valid_from", None),
        valid_until=getattr(args, "valid_until", None),
        links=links,
        evidence=evidence,
        identifier=getattr(args, "identifier", None),
        supersedes=supersedes,
        provenance_hint=prov_hint,
        extra=extra,
        idempotency_key=getattr(args, "idempotency_key", None),
    )

    # exit codes: 0 on created/updated, 1 on rejected
    outcome = result.get("outcome")
    if outcome in ("created", "updated"):
        if args.json:
            _jprint(result)
        else:
            verb = "created" if outcome == "created" else "updated"
            print(f"{verb} {result.get('identifier')} rev={result.get('rev')} path={result.get('path')}")
            if args.verbose:
                _jprint(result)
        sys.exit(0)
    else:
        # rejected / error shape
        if args.json:
            _jprint(result)
        else:
            sys.stderr.write(f"{outcome or 'error'}: {json.dumps(result, ensure_ascii=False)}\n")
        sys.exit(1)


def cmd_forget(args: argparse.Namespace) -> None:
    store = _store_from_args(args)
    result = store.forget(
        args.identifier,
        reason=getattr(args, "reason", "user_request"),
        rev=getattr(args, "rev", None),
        idempotency_key=getattr(args, "idempotency_key", None),
    )
    outcome = result.get("outcome")
    if outcome == "forgotten":
        if args.json:
            _jprint(result)
        else:
            print(f"forgotten {result.get('identifier')} rev={result.get('rev')} at {result.get('forgotten_at')}")
        sys.exit(0)
    else:
        if args.json:
            _jprint(result)
        else:
            sys.stderr.write(f"{outcome or 'error'}: {json.dumps(result, ensure_ascii=False)}\n")
        sys.exit(1)


def cmd_export(args: argparse.Namespace) -> None:
    store = _store_from_args(args)
    data = store.export_all()
    if args.no_bodies:
        for m in data["memories"]:
            m["body"] = f"[stub: {len(m.get('body',''))} chars; media_type={m.get('media_type')}]"
            m["stub"] = True

    out_path = getattr(args, "output", None)
    text = json.dumps(data, indent=2, ensure_ascii=False)
    if out_path:
        Path(out_path).expanduser().write_text(text + "\n", encoding="utf-8")
        if not args.json:
            print(f"wrote {len(data['memories'])} memories + {len(data['tombstones'])} tombstones → {out_path}")
    else:
        print(text)


# ---------------------------------------------------------------------------
# argparser wiring
# ---------------------------------------------------------------------------

def _add_global_options(p: argparse.ArgumentParser) -> None:
    p.add_argument("--memory-dir", default=None, help="Memory directory (default: auto-detect Claude project or ./memory)")
    p.add_argument("--origin", default=None, help="Override manifest origin (default: derived from memory_dir)")
    p.add_argument("--scope", dest="scope", default=None, help="Default scope tag for new memories")
    p.add_argument("--version", action="version", version=__version__)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="omp-claude-code",
        description="OMP adapter for Claude Code markdown memory — CLI parity with MCP tools",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  omp-claude-code list --json | jq '.memories[].title'\n"
            "  omp-claude-code recall \"status updates\" --tags team-process --json\n"
            "  omp-claude-code lookup 9b2e7c14-... --raw | jq .\n"
            "  omp-claude-code remember --body \"hello\" --title \"greeting\" --tags user,preference\n"
            "  echo \"piped body\" | omp-claude-code remember --title \"from stdin\"\n"
            "  omp-claude-code remember --body \"new text\" --identifier <uuid> --supersedes <rev>\n"
            "  omp-claude-code forget <identifier> --reason user_request --json\n"
            "  omp-claude-code export --output out.json\n"
        ),
    )
    _add_global_options(p)

    sub = p.add_subparsers(dest="cmd", metavar="<command>")

    # serve
    s_serve = sub.add_parser("serve", help="Run the MCP server, over stdio by default")
    s_serve.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    s_serve.add_argument("--host", default="127.0.0.1", help="HTTP: address to bind")
    s_serve.add_argument("--port", type=int, default=3040, help="HTTP: port")
    s_serve.add_argument("--allowed-host", action="append", default=None,
                         help="HTTP: Host header to accept, such as 10.0.0.234:3040; repeatable (default: 127.0.0.1 and localhost on --port)")
    s_serve.add_argument("--clients-file", default=None,
                         help="HTTP: JSON file of client tokens (or OMP_CLIENTS_FILE)")
    s_serve.add_argument("--vault", default=None,
                         help="Serve an Obsidian vault (memories/ and inbox/) instead of a Claude Code memory folder")
    s_serve.add_argument("--file-editor", default=None,
                         help="Vault: who edits notes by hand, such as user:jordan; recorded as editor of outside changes")
    s_serve.add_argument("--scan-interval", type=float, default=5.0, help="Vault: seconds between scans")
    s_serve.set_defaults(func=cmd_serve)

    # info / doctor (existing)
    s_info = sub.add_parser("info", help="Capability declaration as JSON")
    s_info.add_argument("--json", action="store_true", default=True, help="Output JSON (default on)")
    s_info.set_defaults(func=cmd_info)

    s_doctor = sub.add_parser("doctor", help="Show detection and config diagnostics")
    s_doctor.set_defaults(func=cmd_doctor)

    # list
    s_list = sub.add_parser("list", help="List stored memories (MCP: omp_list_memories)")
    s_list.add_argument("--limit", type=int, default=50, help="Max results (default 50)")
    s_list.add_argument("--offset", type=int, default=0, help="Pagination offset")
    s_list.add_argument("--json", action="store_true", help="Output JSON (MCP shape)")
    s_list.add_argument("--raw", action="store_true", help="With --json, emit interchange (full) rather than runtime shape")
    s_list.add_argument("--verbose", "-v", action="store_true", help="Also show path/created_at/rev/checksum")
    s_list.set_defaults(func=cmd_list)

    # recall / search (alias)
    for name in ("recall", "search"):
        s = sub.add_parser(name, help="Search memories (MCP: omp_recall)")
        s.add_argument("query", help="Free-text query")
        s.add_argument("--tags", action="append", default=None, help="Comma-separated tags (all must match); repeatable")
        s.add_argument("--path-prefix", default=None, help="Only memories whose path starts with this")
        s.add_argument("--created-after", default=None, help="ISO-8601 lower bound on created_at")
        s.add_argument("--created-before", default=None, help="ISO-8601 upper bound on created_at")
        s.add_argument("--valid-at", default=None, help="Only memories not expired at this ISO-8601 time")
        s.add_argument("--limit", type=int, default=10, help="Max results (default 10)")
        s.add_argument("--json", action="store_true", help="Output JSON (MCP shape)")
        s.add_argument("--verbose", "-v", action="store_true", help="Also show path/evidence")
        s.set_defaults(func=cmd_recall)

    # lookup / get
    for name in ("lookup", "get", "show"):
        s = sub.add_parser(name, help="Exact fetch by identifier (MCP: omp_lookup)")
        s.add_argument("identifier", help="Memory identifier (UUID)")
        s.add_argument("--rev", default=None, help="Pin to exact rev")
        s.add_argument("--origin", dest="origin_arg", default=None, help="Filter by origin")
        s.add_argument("--json", action="store_true", help="Output JSON (MCP shape)")
        s.add_argument("--raw", action="store_true", help="Emit interchange object instead of runtime + show body")
        s.add_argument("--full", action="store_true", help="Alias for --json with body included")
        s.set_defaults(func=cmd_lookup)

    # remember / add / create / update
    for name in ("remember", "add", "create"):
        s = sub.add_parser(name, help="Create or revise a memory (MCP: omp_remember)")
        g_in = s.add_argument_group("content")
        g_in.add_argument("--body", default=None, help="Memory body (markdown)")
        g_in.add_argument("--body-file", default=None, help="Read body from file; if neither --body nor --body-file given, reads stdin when piped")
        s.add_argument("--title", default=None, help="Human-readable label")
        s.add_argument("--tags", default=None, help="Comma-separated semantic tags")
        s.add_argument("--path", default=None, help="Filesystem path relative to memory_dir")
        s.add_argument("--media-type", default=None, help="MIME type (default text/markdown)")
        s.add_argument("--valid-from", default=None, help="ISO-8601 when claim becomes true")
        s.add_argument("--valid-until", default=None, help="ISO-8601 when claim stops being true")
        s.add_argument("--links", default=None, help="JSON array of link edges, e.g. '[{\"target\":\"...\",\"rel\":\"relates_to\"}]'")
        s.add_argument("--evidence", default=None, help="JSON array of evidence entries")
        s.add_argument("--extra", default=None, help="JSON object of extension/dot-prefixed fields to store")
        s.add_argument("--provenance-hint", default=None, help="JSON array of {id, contribution} hints (human: instructed/approved/edited)")
        g_rev = s.add_argument_group("revision (for updates)")
        g_rev.add_argument("--identifier", default=None, help="Existing identifier to revise (omit to create)")
        g_rev.add_argument("--supersedes", default=None, help="Comma-separated rev(s) this revision supersedes (required with --identifier)")
        g_rev.add_argument("--idempotency-key", default=None, help="Idempotency key (24h dedup)")
        s.add_argument("--json", action="store_true", help="Output JSON receipt; default is human line + JSON with -v")
        s.add_argument("--verbose", "-v", action="store_true", help="Also emit JSON receipt when human output")
        s.set_defaults(func=cmd_remember)

    # forget / delete / erase
    for name in ("forget", "delete", "erase", "rm"):
        s = sub.add_parser(name, help="Erase a memory + tombstone (MCP: omp_forget)")
        s.add_argument("identifier", help="Memory identifier to erase")
        s.add_argument("--reason", default="user_request", choices=["user_request", "legal", "retention_expiry", "error"], help="Forget reason (default user_request)")
        s.add_argument("--rev", default=None, help="Erase only that rev (keep identifier)")
        s.add_argument("--idempotency-key", default=None, help="Idempotency key")
        s.add_argument("--json", action="store_true", help="Output JSON")
        s.set_defaults(func=cmd_forget)

    # export
    s_exp = sub.add_parser("export", help="Export snapshot manifest + all memories + tombstones (MCP: omp_export)")
    s_exp.add_argument("--output", "-o", default=None, help="Write JSON to file instead of stdout")
    s_exp.add_argument("--no-bodies", action="store_true", help="Replace bodies with [stub] placeholders")
    s_exp.add_argument("--json", action="store_true", default=True, help="JSON output (default on)")
    s_exp.set_defaults(func=cmd_export)

    return p


def main(argv: list[str] | None = None) -> None:
    p = build_parser()
    args = p.parse_args(argv)
    func = getattr(args, "func", None)
    if func is None:
        cmd_serve(args)
    else:
        func(args)


if __name__ == "__main__":
    main()
