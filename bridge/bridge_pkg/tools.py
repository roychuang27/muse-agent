"""Tool list normalization, allowlist, spec hash, task.json drafts."""
from .common import _sha
from .errors import BridgeError
from .json_repair import loads_tolerant
from .tool_spec import TOOL_PROTOCOL_FULL, compact_tool_spec, tool_parts


DEFAULT_ALLOW_TOOLS = None  # None = unrestricted; client permission layer gates


def normalize_tools(tools, allowlist=None):
    """Request tools -> flat filtered list. None stays None (plugin did
    not resend tools this turn); [] stays [] (tools mode off)."""
    if tools is None:
        return None
    if not isinstance(tools, list):
        raise BridgeError(400, "`tools` must be an array or null", "invalid_request")
    out, seen = [], set()
    for t in tools:
        name, desc, params = tool_parts(t)
        if not name or name in seen:
            continue
        seen.add(name)
        if allowlist is not None and name not in allowlist:
            continue
        out.append({"name": name, "description": desc or "", "inputSchema": params})
    return out


def tools_hash(tools):
    """Hash of guideline + compact spec: any wording/schema change
    resends the full section. Empty tool list hashes to ''."""
    if not tools:
        return ""
    spec = compact_tool_spec(tools)
    return _sha(TOOL_PROTOCOL_FULL + "\n" + spec)


ARGS_KEYS = ("arguments", "args", "input", "params", "parameters")
_META_KEYS = {"name", "tool", "tool_name", "function", "type", "id", "tool_call_id"}


def _call_name(item):
    """Tool name from a draft item: name|tool|tool_name, or the OpenAI
    nested {"function": {"name": ...}} / {"function": "read"} shapes."""
    if not isinstance(item, dict):
        return None
    for key in ("name", "tool", "tool_name"):
        if item.get(key):
            return item[key]
    fn = item.get("function")
    if isinstance(fn, dict):
        return _call_name(fn)
    if isinstance(fn, str) and fn:
        return fn
    return None


def canonical_tool_name(name, allowed):
    """Resolve a drafted name against the allowlist case-insensitively
    (and past a `functions.` prefix); returns the canonical allowed
    spelling, or the untouched name when nothing matches."""
    if name is None:
        return None
    s = str(name).strip()
    if allowed is None or s in allowed:
        return s
    low, tail = s.lower(), s.rsplit(".", 1)[-1].lower()
    for a in allowed:
        if str(a).lower() in (low, tail):
            return str(a)
    return s


def _norm_call(item, allowed):
    if not isinstance(item, dict):
        return None
    src = item
    fn = item.get("function")
    if isinstance(fn, dict) and (_call_name(fn)
                                 or any(k in fn for k in ARGS_KEYS)):
        # OpenAI nested shape: merge, top-level keys win.
        src = {**fn, **{k: v for k, v in item.items()
                        if k != "function" and k not in fn}}
        for k in ARGS_KEYS:
            if k in item:
                src[k] = item[k]
    name = _call_name(src) or _call_name(item)
    args = None
    for key in ARGS_KEYS:
        if key in src:
            args = src[key]
            break
    if args is None:
        # Flat shape {"name": "read", "path": "/a"}: the remaining keys
        # are the arguments instead of an empty dict.
        args = {k: v for k, v in src.items() if k not in _META_KEYS}
    if isinstance(args, str):
        parsed = loads_tolerant(args) if args.strip() else {}
        if parsed is None:
            return None
        args = parsed
    if not name or not isinstance(args, dict):
        return None
    name = canonical_tool_name(name, allowed)
    if allowed is not None and name not in allowed:
        return None
    return {"name": name, "args": args}


def parse_tool_file(raw, allowed=None):
    """task.json bytes -> [{name,args}]. Single object, list, or
    {"tool_calls":[...]}; keys name|tool, arguments|args|input."""
    try:
        data = loads_tolerant(bytes(raw).decode("utf-8", "replace"))
    except (ValueError, TypeError):
        return []
    if data is None:
        return []
    if isinstance(data, dict) and isinstance(data.get("tool_calls"), list):
        items = data["tool_calls"]
    elif isinstance(data, list):
        items = data
    else:
        items = [data]
    return [c for c in (_norm_call(it, allowed) for it in items) if c]
