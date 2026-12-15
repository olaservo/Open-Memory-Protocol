"""Minimal YAML frontmatter parser/serializer.

We intentionally avoid a PyYAML dependency. This handles the subset that
Claude Code and the OMP examples actually use:

  - scalar strings, numbers, booleans, null
  - inline lists: [a, b, "c"]
  - block lists:
      tags:
        - foo
        - bar
  - nested dicts via 2-space indentation:
      metadata:
        type: user
        modified: 2026-12-07T...

Fallback: if PyYAML is installed, use it for full fidelity (opt-in).
"""

from __future__ import annotations

import re
from typing import Any

try:
    import yaml  # type: ignore

    HAS_YAML = True
except ImportError:
    yaml = None  # type: ignore
    HAS_YAML = False

if HAS_YAML:

    class _StringTimestampLoader(yaml.SafeLoader):  # type: ignore[name-defined,misc]
        """SafeLoader with YAML 1.2 core scalars, as Obsidian reads them.

        Dates and timestamps stay the strings written. `yes`, `no`, `on` and
        `off` stay strings, and `1:30` is not a base-60 number.
        """

    _REPLACED = {f"tag:yaml.org,2002:{t}" for t in ("timestamp", "bool", "int", "float")}
    _StringTimestampLoader.yaml_implicit_resolvers = {
        first: [(tag, rx) for tag, rx in resolvers if tag not in _REPLACED]
        for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }
    _StringTimestampLoader.add_implicit_resolver(
        "tag:yaml.org,2002:bool", re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"), list("tTfF")
    )
    _StringTimestampLoader.add_implicit_resolver(
        "tag:yaml.org,2002:int", re.compile(r"^[-+]?[0-9]+$"), list("-+0123456789")
    )
    _StringTimestampLoader.add_implicit_resolver(
        "tag:yaml.org,2002:float",
        re.compile(r"^[-+]?(?:\.[0-9]+|[0-9]+\.[0-9]*)(?:[eE][-+]?[0-9]+)?$"),
        list("-+.0123456789"),
    )

_FM_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)


def split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Return (frontmatter dict, body). Empty dict if no frontmatter."""
    m = _FM_RE.match(text)
    if not m:
        return {}, text
    raw = m.group(1)
    body = text[m.end() :]
    # One blank line separates front matter from body; further ones belong to the body.
    if body.startswith("\r\n"):
        body = body[2:]
    elif body.startswith("\n"):
        body = body[1:]
    data = parse_yaml(raw)
    return data, body


def parse_yaml(raw: str) -> dict[str, Any]:
    if not raw.strip():
        return {}
    if HAS_YAML:
        try:
            loaded = yaml.load(raw, Loader=_StringTimestampLoader)
            return loaded if isinstance(loaded, dict) else {}
        except Exception:
            pass
    # fallback mini-parser
    return _parse_simple_yaml(raw)


def dump_frontmatter(data: dict[str, Any]) -> str:
    """Serialize dict to YAML frontmatter block (without --- delimiters)."""
    if HAS_YAML:
        try:
            dumped = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
            return dumped.rstrip("\n")
        except Exception:
            pass
    return _dump_simple_yaml(data)


# ---------------------------------------------------------------------------
# Mini YAML parser — handles the subset we need
# ---------------------------------------------------------------------------

def _parse_simple_yaml(raw: str) -> dict[str, Any]:
    lines = raw.splitlines()
    root: dict[str, Any] = {}
    # stack of (indent, container) where container is dict or list
    stack: list[tuple[int, Any]] = [(0, root)]
    # track if current container is expecting a list continuation
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        stripped = line.strip()
        # pop to correct indent level
        while len(stack) > 1 and indent < stack[-1][0]:
            stack.pop()
        # If indent equals parent indent, pop if needed for list item vs dict key
        # Handle list items (including bare "-" used for list-of-maps)
        if stripped == "-" or stripped.startswith("- "):
            # Find the nearest list container
            parent = None
            for _, c in reversed(stack):
                if isinstance(c, list):
                    parent = c
                    break
            if parent is None:
                continue
            if stripped == "-":
                # Start of a mapping entry: "  -" followed by indented keys
                new_dict: dict[str, Any] = {}
                parent.append(new_dict)
                stack.append((indent + 2, new_dict))
            else:
                val_str = stripped[2:].strip()
                # Inline mapping on same line: "- id: foo" or scalar
                if ":" in val_str:
                    k2, v2 = val_str.split(":", 1)
                    new_dict = {k2.strip(): _parse_value(v2.strip())}
                    parent.append(new_dict)
                    stack.append((indent + 2, new_dict))
                else:
                    val = _parse_value(val_str)
                    parent.append(val)
            continue
        # Handle key: value or key:
        if ":" not in stripped:
            continue
        # split on first colon
        k, v = stripped.split(":", 1)
        k = k.strip()
        v = v.strip()
        # Determine current dict container
        # Find nearest dict in stack
        cur_dict = None
        for _, c in reversed(stack):
            if isinstance(c, dict):
                cur_dict = c
                break
        if cur_dict is None:
            cur_dict = root
        if v == "":
            # might be nested dict or list; peek next non-empty line
            next_idx = lines.index(line) + 1
            # find next meaningful line
            next_is_list = False
            for nxt in lines[next_idx:]:
                if not nxt.strip() or nxt.lstrip().startswith("#"):
                    continue
                nxt_stripped = nxt.strip()
                if nxt_stripped == "-" or nxt_stripped.startswith("- "):
                    next_is_list = True
                break
            if next_is_list or nxt.strip() == "-":
                lst: list[Any] = []
                cur_dict[k] = lst
                stack.append((indent + 2, lst))
            else:
                d: dict[str, Any] = {}
                cur_dict[k] = d
                stack.append((indent + 2, d))
        else:
            cur_dict[k] = _parse_value(v)
    return root


def _parse_value(s: str) -> Any:
    if s == "" or s == "null" or s == "~":
        return None
    if s.lower() == "true":
        return True
    if s.lower() == "false":
        return False
    # inline list [a, b]
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        # split respecting quotes
        parts = _split_inline_list(inner)
        return [_parse_value(p.strip()) for p in parts]
    # quoted string
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        return s[1:-1]
    # number
    try:
        if "." in s:
            return float(s)
        return int(s)
    except ValueError:
        pass
    return s


def _split_inline_list(s: str) -> list[str]:
    parts: list[str] = []
    cur = ""
    in_single = False
    in_double = False
    for ch in s:
        if ch == "'" and not in_double:
            in_single = not in_single
            cur += ch
        elif ch == '"' and not in_single:
            in_double = not in_double
            cur += ch
        elif ch == "," and not in_single and not in_double:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    if cur:
        parts.append(cur)
    return parts


def _dump_simple_yaml(data: dict[str, Any], indent: int = 0) -> str:
    lines: list[str] = []
    pad = " " * indent
    for k, v in data.items():
        if isinstance(v, dict):
            if not v:
                lines.append(f"{pad}{k}: {{}}")
            else:
                lines.append(f"{pad}{k}:")
                lines.append(_dump_simple_yaml(v, indent + 2))
        elif isinstance(v, list):
            if not v:
                lines.append(f"{pad}{k}: []")
            else:
                # check if list can be inline (all scalars, short)
                if all(isinstance(x, (str, int, float, bool)) or x is None for x in v):
                    inline = ", ".join(_yaml_scalar(x) for x in v)
                    if len(inline) < 80:
                        lines.append(f"{pad}{k}: [{inline}]")
                        continue
                lines.append(f"{pad}{k}:")
                for item in v:
                    if isinstance(item, dict):
                        lines.append(f"{pad}  -")
                        lines.append(_dump_simple_yaml(item, indent + 4))
                    else:
                        lines.append(f"{pad}  - {_yaml_scalar(item)}")
        else:
            lines.append(f"{pad}{k}: {_yaml_scalar(v)}")
    return "\n".join(lines)


def _yaml_scalar(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    s = str(v)
    # quote if needed
    if any(c in s for c in ":#[]{}*&,!|'\" \n\t") or not s:
        # prefer double quotes
        escaped = s.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return s


def normalize_body(body: str) -> str:
    """The body as served and checksummed: LF line ends, no trailing whitespace."""
    return body.replace("\r\n", "\n").rstrip()
