# OMP Claude Code Adapter

Runtime MCP adapter for **[SPEC.md v0.6]( ../../../SPEC.md )** + **[Runtime v0.1]( ../../../working-group/exchange-and-runtime/2026-12-06-runtime-shared-memory-v0.1-proposal.md )** targeting **Claude Code's markdown-on-disk memory** as its backend.

Profiles claimed: **`minimal` + `markdown-loading`** (SPEC 3.7). `audit` / `access-controlled` / `shared` are not claimed — see *Gaps* below.

## What it bridges

| Claude Code reality | OMP concept | Adapter behavior |
|---|---|---|
| `~/.claude/projects/<dashed>/memory/*.md` + `MEMORY.md` index; `CLAUDE.md`/`CLAUDE.local.md`/`.claude/rules/` | **Memory object** (metadata + body) + **Markdown loading profile** (path-indexed files, frontmatter) | One file per memory; `MEMORY.md` kept as one-line index (deferred files one level down) |
| `name`/`description`/`metadata.type` (`user/feedback/project/reference`) | `identifier` (UUID), `title`, `tags`, `path` | `metadata.type` → `tags`; legacy frontmatter preserved as `extra`; missing `identifier` synthesised deterministically (`UUID5(origin/path)`) |
| File `mtime`/`modified` only | `created_at`/`updated_at`/`version`/`rev`/`ancestors`/`checksum` | `birthtime→created_at`; `rev=8hex` minted per write; `ancestors` chain; `checksum` per SPEC U-1 on every read |
| Location = scope (global vs project vs path-scoped) | `scope`/`access.*` | Location → `scope` tag; access enforced at MCP transport (no per-memory ACL inside files) |
| No provenance | `provenance` + `auditable` | `provenance` system-set (trust boundary); `auditable=false` for legacy files |
| `[[wikilink]]` | `links`/`evidence` | Wikilinks extracted as `rel: relates_to`; `originSessionId` linkable as `evidence` |
| `rm` | `forget` + tombstone + anti-resurrection | Tombstones under `.omp/tombstones/<id>.json`; `export` includes them; re-import of tombstoned id rejected |

Everything with no Claude analogue (`valid_from/until`, `weight`, `consent/risk`, `scope` ACL, `body_encoding`, withdrawal) is absent or defaulted and documented in `Gaps`.

## Install

```bash
uv pip install -e tools/adapters/claude-code
# or
pip install -e tools/adapters/claude-code
```

Requires `mcp>=1.2.0` only. No vector DB, no embedding model.

## Quick start

```bash
# auto-detect memory dir from git root -> ~/.claude/projects/<dashed>/memory/
omp-claude-code doctor          # show detection + counts
omp-claude-code info            # capability JSON

# explicit directory (e.g. local ./memory for testing)
omp-claude-code --memory-dir ./memory doctor
omp-claude-code --memory-dir /tmp/demo-memory serve  # MCP stdio
```

Set `CLAUDE_MEMORY_DIR` (or `OMP_MEMORY_DIR`) env var instead of the flag.

## MCP client (Claude Code, Claude Desktop, etc.)

```json
{
  "mcpServers": {
    "omp-claude-code": {
      "command": "omp-claude-code",
      "args": ["serve", "--memory-dir", "/Users/you/.claude/projects/-Users-you-repo/memory"]
    }
  }
}
```

If `memory_dir` is omitted the server auto-detects from the process CWD's git root; when run as an MCP server launched by Claude Code, that matches the current project automatically.

### Over HTTP

`serve --transport http` serves streamable HTTP at `/mcp`. Each client gets its own bearer token, listed in a JSON file:

```json
{ "clients": [
  { "token": "<32+ characters>", "agent": "agent:claude-code", "human": "user:jordan" },
  { "token": "<32+ characters>", "agent": "agent:robot", "human": "user:jordan" }
] }
```

```bash
omp-claude-code --memory-dir ./memory serve --transport http --host 0.0.0.0 --port 3040 \
  --allowed-host 192.168.1.20:3040 --clients-file clients.json
```

Requests without a listed token get 401. Requests whose Host header is not allowed get 421 (default: `127.0.0.1` and `localhost` on the port). The token decides who wrote: the server records its `agent` as `authored`, and keeps a `provenance_hint` entry only when it names that client's `human` with `instructed`, `approved` or `edited` (runtime 3.3). Other hints come back in the receipt's `ignored`. Over stdio there is no token, so the store is recorded as author and every hint is ignored.

## Obsidian vault mode

`serve --vault <dir>` serves memories kept as notes in an Obsidian vault, with the same tool names.

```
vault/
  memories/     one note per memory
  inbox/        saves waiting for approval (status: proposed)
  MEMORY.md     index, rebuilt by the server
  .omp/         state, history, tombstones, lock
```

Each note has flat properties that Obsidian's Properties panel shows: `identifier`, `rev`, `ancestors`, `media_type`, `title`, `created_at`, `updated_at`, `source`, `source_title`, `saved_by`, `edited_by`, `tags`. `source` and `source_title` are a `supported_by` link with a `title` extension key (SPEC 3.2). Every provenance entry and link and the checksum are kept in `.omp/state/<identifier>.json`, and every revision in `.omp/history/<identifier>/<rev>.json`.

The server scans the vault on each call and every `--scan-interval` seconds. A note whose body, title, tags, source or source title changed becomes a new revision once it has been unchanged for 10 seconds, so a burst of typing is one revision: `rev` is derived from the parent `rev` and the new checksum, the parent goes to the front of `ancestors`, and the head carries one `supersedes` link to it. With `--file-editor user:jordan` the change is recorded as `edited` by that person; without it no provenance entry is added (SPEC 3.1). The server then replaces its own properties in the front matter. Other properties, comments included, and the body bytes stay as they are. Front matter is read with YAML 1.2 core rules, as Obsidian reads it, so `yes` and `1:30` stay text. A note written by hand without an `identifier` is adopted once it has been unchanged for 10 seconds.

- `omp_recall` returns short results (the first 300 characters of each body). `omp_lookup` returns the full memory, or an earlier revision with `rev`.
- In the clients file, `"needs_approval": true` sends that client's saves to `inbox/`. Moving a note into `memories/` approves it: a new revision with the same content, recorded as `approved` by the file editor. Such a client cannot revise memories that are already approved. `"can_forget": true` allows `omp_forget`.
- A note that disappears is listed by `omp_info`, not tombstoned. `omp_forget` deletes the note, its history and its state, and leaves a tombstone.
- One server per vault: a second process is refused.

```bash
omp-claude-code serve --vault ~/memory-vault --file-editor user:jordan --transport http --clients-file clients.json
```

## MCP tools (OMP runtime 4.x)

All names are `omp_*` to avoid collision with Claude-injected `memory` tools.

| Tool | OMP call | What it does |
|---|---|---|
| `omp_info` | capability (4.7) | store origin, profiles, runtime declarations |
| `omp_list_memories` | — | paginated list, most-recent first |
| `omp_recall` | `recall` (4.2) | `query` free-text + filters `tags`, `path_prefix`, `created_after/before`, `valid_at`, `limit` → ranked `{memory, score, highlight}` |
| `omp_lookup` | `lookup` (4.3) | exact fetch by `identifier` (+ optional `rev`/`origin`); returns `not_found` vs data |
| `omp_remember` | `remember` (4.1) | create (no `identifier`) or revise (`identifier`+`supersedes`); returns `created/updated/rejected` receipt |
| `omp_forget` | `forget` (4.4) | `reason=user_request|legal|retention_expiry|error`; writes tombstone, deletes file, patches `MEMORY.md` |
| `omp_export` | exchange (3.5) | snapshot `{manifest, memories, tombstones}` with `copy` intent |

`remember`/`lookup`/`recall`/`forget` keep the runtime trust boundary (1.2): `scope`/`provenance`/`checksum`/`consent`/`risk` are system-set; agent-supplied values are ignored.

### remember semantics

```json
// create
{ "body": "Status updates Fridays from Sep 15.", "tags": ["team-process"] }
// → { "outcome": "created", "identifier": "uuid…", "rev": "a41c9d02" }

// revise
{ "body": "… They were Tuesdays before.", "identifier": "uuid…", "supersedes": ["a41c9d02"] }
// → { "outcome": "updated", "identifier": "uuid…", "rev": "b7e1c0a4" }
// stale parent → { "outcome": "rejected", "reason": "stale", "current_rev": "b7e1c0a4" }
```

`rev` and `ancestors` are minted by the store (opaque 8-hex, RECOMMENDED random; future: content hash). `identifier` is UUID — caller-supplied UUIDs are not accepted for creates (rejected as `unknown_identifier` on revise if mismatched); this matches runtime 4.1.

### recall semantics

Naive scoring: count of query tokens in `title+body+tags+path` (title weighted ×2) + recency bonus. No embeddings; no `shape` projection. Respects `tags` (all must match), `path_prefix`, `created_after/before`, `valid_at` (expired memories excluded).

## Files on disk

```
<memory_dir>/
  MEMORY.md                         # one line per memory, capped ~200 lines/25KB
  user_role.md                      # existing Claude file (preserved)
  3f9c…-uuid.md                    # new memory created via remember (path = filename by default)
  .omp/
    tombstones/<identifier>.json    # forget records
    idempotency.json                # remember/forget idempotency keys
```

Each topic file shape:

```markdown
---
identifier: 9b2e7c14-3f6a-4d1e-8a5b-2c7f9e0d4b31
protocol_version: "0.6"
path: memory/status-update-day.md
title: Status updates move to Friday
media_type: text/markdown
tags: [preference, team-process]
created_at: 2026-09-15T09:30:00Z
updated_at: 2026-09-15T09:30:00Z
rev: b7e1c0a4
ancestors: [a41c9d02]
checksum: sha256:9f2c…
provenance:
  - { id: claude-code:..., kind: system, contribution: authored, at: 2026-09-15T09:30:00Z }
---

Status updates are due Fridays from Sep 15.
```

Existing Claude frontmatter (`name/description/metadata.*`) is kept verbatim under `extra` and re-serialised, so Claude Code can still read its own `type: user|feedback|project|reference`.

### Frontmatter parsing

No `PyYAML` required. A tiny YAML subset parser handles what Claude actually writes (scalars, inline lists, `metadata: {type: ...}` nesting). If `pyyaml` is installed it is preferred for full fidelity.

## Environment & options

| Source | Key | Default |
|---|---|---|
| `--origin` flag | — | `claude-code:<dashed>` or `claude-code:local-<hash>` derived from `memory_dir` |
| `--scope` | — | none (new memories get `scope_default` if set) |
| `CLAUDE_MEMORY_DIR` / `OMP_MEMORY_DIR` | env | overrides auto-detect |
| `--memory-dir` | CLI | overrides env + auto-detect |
| `OMP_LOG_LEVEL` | env | `INFO` |

## Gaps vs full spec (why these profiles)

| Spec element | Status | Notes for future work |
|---|---|---|
| `provenance` auditing, `accountable:true`, `verified/contradicted` | Not claimed | Need harness identity (`SessionContext.user_id`); currently system-only provenance |
| `version` comparator / hash-chain verification | Informational only | `version` stored but not compared; `previous_checksum` not chained |
| `evidence` typed with `relation: observed/stated/derived` | Lossy | Only wikilinks + transcript `originSessionId` synthesised |
| `scope` ACL enforcement | Single-space store | One logical space per `memory_dir`; federation / multi-scope needs separate spaces per endpoint (runtime 5.1 endpoint-per-space) |
| `consent`/`risk`/`use_constraints` | Defaults | `consent` absent → `implicit`; `risk` omitted; constraints honoured on import, never from agent |
| `observe`/`decorate` passives | `false` (declared) | Hook into Claude hooks / transcript tailing in a follow-up |
| Sync binding (`ancestors` truncation, `limits.ancestors`, `auto` loop-prevention) | Not implemented | `ancestors` kept full; sync is separate binding (Part 6.3) |

## Development

```bash
uv pip install -e "tools/adapters/claude-code[dev]"
python -m claude_code_adapter --help
pytest tools/adapters/claude-code/tests
```
