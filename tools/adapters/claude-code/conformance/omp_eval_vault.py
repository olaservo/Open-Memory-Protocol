"""Run the sprint's omp-eval conformance suite against VaultStore.

omp-eval builds an adapter with no arguments, passes requests as dicts and a
principal string, and reads receipts under a `receipt` key. This wrapper
translates and holds a temporary vault per instance. It adds no behaviour of
its own: what the store does not do is reported as it is.

    python run_omp_eval.py <path to tools/omp-eval> [output.json]
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Any

from claude_code_adapter.vault import VaultStore

ACCEPTED = {
    "body", "title", "tags", "source", "source_title", "media_type", "links", "valid_from", "valid_until",
    "identifier", "supersedes", "provenance_hint", "idempotency_key", "path", "origin",
}


def _principal(principal: str, session_user: str | None = None) -> dict[str, str]:
    human = session_user or (principal if principal.startswith("user:") else None)
    return {"agent": principal, **({"human": human} if human else {})}


def _receipt(result: dict[str, Any], extra_ignored: list[str] | None = None) -> dict[str, Any]:
    receipt = {k: v for k, v in result.items() if k not in ("identifier", "rev", "path")}
    out: dict[str, Any] = {"receipt": receipt}
    for key in ("identifier", "rev"):
        if key in result:
            out[key] = result[key]
    ignored = list(result.get("ignored") or []) + list(extra_ignored or [])
    if ignored:
        out["ignored"] = ignored
        receipt["ignored"] = ignored
    return out


class VaultForOmpEval:
    def __init__(self) -> None:
        self._dir = Path(tempfile.mkdtemp(prefix="omp_eval_vault_"))
        self._store = VaultStore(self._dir, origin="omp-eval-vault", quiet_seconds=0)
        self.origin = self._store.origin

    def close(self) -> None:
        shutil.rmtree(self._dir, ignore_errors=True)

    def capabilities(self) -> dict[str, Any]:
        return {
            "protocol_version": "0.6",
            "origin": self.origin,
            "runtime": {
                "calls": {"remember": True, "recall": True, "lookup": True, "forget": True,
                          "observe": False, "decorate": False},
                "system_fields": "ignore",
                "async_remember": False,
            },
        }

    def remember(self, request: dict[str, Any] | str, *, principal: str = "user:default",
                 session_user: str | None = None) -> dict[str, Any]:
        if isinstance(request, str):
            request = {"body": request, "media_type": "text/plain"}
        args = {k: v for k, v in request.items() if k in ACCEPTED}
        unknown = sorted(k for k in request if k not in ACCEPTED)
        result = self._store.remember(
            args.pop("body", ""), principal=_principal(principal, session_user), **args
        )
        return _receipt(result, unknown)

    def lookup(self, request: dict[str, Any], *, principal: str = "user:default") -> dict[str, Any]:
        return self._store.lookup(request["identifier"], rev=request.get("rev"))

    def recall(self, request: dict[str, Any], *, principal: str = "user:default") -> dict[str, Any]:
        found = self._store.recall(
            request.get("query", ""),
            tags=request.get("tags"),
            limit=request.get("limit", 10),
            valid_at=request.get("valid_at"),
            path_prefix=request.get("path_prefix"),
            created_after=request.get("created_after"),
            created_before=request.get("created_before"),
        )
        results = []
        for item in found["results"]:
            full = self._store.lookup(item["identifier"])
            if "results" in full:
                results.append({"memory": full["results"][0]["memory"], "score": item.get("score", 0)})
        return {"results": results}

    def forget(self, request: dict[str, Any], *, principal: str = "user:default") -> dict[str, Any]:
        result = self._store.forget(
            request["identifier"], request.get("reason", "user_request"),
            rev=request.get("rev"), principal=_principal(principal),
        )
        return _receipt(result)
