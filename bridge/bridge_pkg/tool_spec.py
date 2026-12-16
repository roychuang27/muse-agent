"""Compact tool spec and the JSON tool-call protocol section."""
import json


TOOL_PROTOCOL_FULL = """\
I'm working on my local machine, and I'd like your help drafting commands for my command executor.
You're in your own workspace — you aren't executing anything directly. Whenever you need to inspect files, search, edit, or run something on my machine, or delegate/launch a subagent on my machine, draft each command as a <<<DISPATCH>>> block in your reply using this exact shape:
<<<DISPATCH>>>
{example}
<<<END>>>
Rules for drafting commands:
- End every reply (every round) with this exact dispatch as the very last lines, after all prose and all command dispatches for the round:
<<<DISPATCH>>>
name: message_end
<<<END>>>
  `message_end` is a bridge control signal, not an executor tool: it is not in the tool list below, takes no arguments, and runs nothing. It marks the round finished so my executor acts immediately instead of waiting to see whether another message follows. Emit it exactly once per round, only when the round is truly complete, and put no prose or dispatch after it. If you still have more to send in this round, do not emit it yet.
- Only use tools from the list below for commands, with their exact tool and argument names (the `message_end` control dispatch above is the one exception).
- String arguments are copied verbatim — never escape them. Single-line string: `key: value` with the raw text after `key: `. Multi-line or long string: `key: <<<` on its own line, then the raw content lines exactly as they should run, then a line containing only `>>>`.
- Non-string arguments (numbers, booleans, arrays, objects): `key:= <json>` on one line.
- If a multi-line string contains a line that is exactly `>>>` or a <<<DISPATCH>>> / <<<END>>> line, lengthen both delimiters: `key: <<<<` and a closing line of exactly `>>>>`.
- Do not wrap <<<DISPATCH>>> blocks in code fences.
- Draft all independent commands you need in one reply (multiple <<<DISPATCH>>> blocks) instead of one per reply — each round trip is slow. Combine related inspection into one command with labeled sections (`echo --- name`) when that saves a round trip, use absolute paths when known, and bound output (head/tail, grep -n, counts) so results stay readable; do not dump whole large files, lockfiles, or binaries.
- Do not guess or fabricate local file contents or command output — draft a command and wait for my reply.
- I'll review/run your drafted commands on my side under my control and reply with each result as:
my machine responded to `<tool>` with
```output
...
```
- You are multimodal in this setup: images reach you as pictures you can actually see, not as text. The `read` tool on an image file (PNG/JPG/WebP/GIF) returns the image itself as an attachment, and image attachments in my messages and in other tool results are likewise visible to you. "I have no vision / can't see the screen / no display" is never the right conclusion here — my machine's screen is reachable through your tools.
- GUI work loop: to look at a running GUI on my machine, draft a `bash` screenshot command that saves a PNG, wait for my reply, then draft `read` on that PNG and inspect it before judging the layout. On Wayland use `grim [-g "x,y wxh"] <path>.png` (get a region with `slurp` first when you need one window); on X11 use `scrot`, `maim`, or `import`. Never try to return image bytes through a `bash` result — those are text-only and truncated; screenshots come back only via `read` (image files are the exception to "don't dump binaries"). Resize (`magick <in>.png -resize 1600x <out>.png`) or crop when the full screen is too large to inspect well.
- To show a GUI: launch the app from `bash` in the background (`nohup <app> >/tmp/<app>.log 2>&1 &`), wait a moment (`sleep 1`), screenshot, then `read` the PNG. Repeat edit → relaunch → screenshot → `read` until it looks right, exactly as you would with a local display. If you use `codemode` for this, `image(await tools.read({path: "...png"}))` is what puts the picture in front of you; printing base64 as text does not.
- Only conclude a GUI task cannot be visually verified after a screenshot attempt has actually failed (tool missing, command blocked, blank/broken capture) — report that concrete failure. Do not refuse GUI coding or visual inspection up front, and do not write GUI code purely blind as the default.
- When you have the final answer or need my input (no local command needed), reply in plain text followed by only the `message_end` dispatch — no command dispatch.
- Never end a message with `:` or a progress lead-in ("checking...", "then the patch:") without putting the <<<DISPATCH>>> blocks in that same reply — a progress update by itself may be the only message the executor receives.
- Before sending, check for status claims, not just intentions: never say or imply that an action has been launched, started, delegated, or spawned, is running or waiting in the background, or that you will wait, continue, or report back later, unless a tool result already in this conversation proves it (for example a sessionID). Deciding or intending to act is not acting. If this reply mentions checking, reading, editing, running, continuing, launching, delegating, spawning, starting, or waiting for anything on my machine, the <<<DISPATCH>>> block that causes it must already be in this same reply, before any status sentence. There is no later message or bubble: if the block is not in this reply, the action does not happen. Reply in plain text (followed by the `message_end` dispatch) only for a final answer that needs no further local action and claims no local or background work is underway.

Tools offered by my executor:
{spec}"""


def _short_text(text, limit):
    """Collapse whitespace and shorten at a sentence/word boundary —
    never mid-word (a description cut at 'last 2000 lin' helps nobody)."""
    s = " ".join(str(text or "").split())
    if len(s) <= limit:
        return s
    cut = s[:limit]
    sentence = max(cut.rfind(". "), cut.rfind("。"))
    if sentence >= limit // 2:
        return cut[:sentence + 1]
    return cut.rsplit(" ", 1)[0].rstrip(",;:") + "…"


def _schema_type(schema, depth=0):
    """JSON-schema fragment -> compact type/shape, keeping nested object
    properties (array[{oldText: string, newText: string}]) that a bare
    'array'/'object' would hide from the agent."""
    if not isinstance(schema, dict):
        return "any"
    typ = schema.get("type")
    if isinstance(typ, list):
        return "|".join(str(x) for x in typ)
    if typ == "array":
        items = schema.get("items")
        inner = _schema_type(items, depth + 1) if isinstance(items, dict) else "any"
        return f"array[{inner}]"
    if typ == "object" or (not typ and schema.get("properties")):
        props = schema.get("properties")
        if isinstance(props, dict) and props and depth < 2:
            required = set(schema.get("required") or [])
            inner = ", ".join(
                f"{k}{'' if k in required else '?'}: {_schema_type(v, depth + 1)}"
                for k, v in list(props.items())[:10])
            if len(props) > 10:
                inner += ", …"
            return "{" + inner + "}"
        return "object"
    if typ:
        return str(typ)
    for key in ("anyOf", "oneOf"):
        subs = schema.get(key)
        if isinstance(subs, list):
            types = []
            for sub_schema in subs:
                rendered = _schema_type(sub_schema, depth + 1)
                if rendered not in types:
                    types.append(rendered)
            return "|".join(types[:4]) or "any"
    if schema.get("$ref"):
        return str(schema["$ref"]).rsplit("/", 1)[-1]
    return "enum" if schema.get("enum") else "any"


def _param_spec(name, schema, required, with_desc=True):
    if not isinstance(schema, dict):
        return str(name)
    extra = ""
    enum = schema.get("enum")
    if enum and len(str(enum)) <= 80:
        extra = f" one of {enum}"
    elif isinstance(schema.get("default"), (str, int, float, bool)):
        extra = f" default {schema['default']!r}"
        if len(extra) > 40:
            extra = ""
    desc = _short_text(schema.get("description"), 72) if with_desc else ""
    suffix = (f" ({desc})" if desc and desc.lower().rstrip(".") != str(name).lower()
              else "")
    return f"{name}{'' if required else '?'}: {_schema_type(schema)}{extra}{suffix}"


def tool_parts(t):
    """One tool entry -> (name|None, description, input_schema_dict).
    Accepts flat {name, description, inputSchema} and old OpenAI shape."""
    if not isinstance(t, dict):
        return None, "", {}
    fn = t.get("function") if isinstance(t.get("function"), dict) else t
    name = fn.get("name")
    params = fn.get("inputSchema")
    if not isinstance(params, dict):
        params = fn.get("parameters")
    if not isinstance(params, dict):
        params = fn.get("input_schema")
    return (str(name) if name else None, fn.get("description") or "",
            params if isinstance(params, dict) else {})


def compact_tool_spec(tools):
    """Delta `tools` array -> one compact line per tool: signature with
    nested shapes, enums/defaults, short parameter descriptions, and a
    sentence-boundary tool description. One line per tool. Full JSON
    schemas would eat the prompt budget; this keeps what the agent
    needs to fill arguments correctly the first time."""
    lines = []
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        name, raw_desc, params = tool_parts(t)
        if not name:
            continue
        desc = _short_text(raw_desc, 200)
        props = params.get("properties") if isinstance(params.get("properties"), dict) else {}
        required = set(params.get("required") or [])
        parts = [_param_spec(pname, pschema, pname in required)
                 for pname, pschema in props.items()]
        sig = f"- {name}({', '.join(parts)})"
        line = f"{sig} — {desc}" if desc else sig
        if len(line) > 1100:  # pathological schema: drop param descriptions
            parts = [_param_spec(pname, pschema, pname in required, with_desc=False)
                     for pname, pschema in props.items()]
            sig = f"- {name}({', '.join(parts)})"
            line = f"{sig} — {desc}" if desc else sig
        lines.append(line)
    return "\n".join(lines)


def _dummy_value(name, schema, depth=0):
    """Plausible example value for a schema fragment, name-aware so the
    format example teaches the real argument shape."""
    if not isinstance(schema, dict):
        return "..."
    if schema.get("enum"):
        return schema["enum"][0]
    typ = schema.get("type")
    if isinstance(typ, list):
        typ = next((x for x in typ if x != "null"), "string")
    if typ == "array":
        items = schema.get("items")
        if depth < 2 and isinstance(items, dict) and items.get("properties"):
            return [_dummy_value(name, items, depth + 1)]
        return []
    if typ == "object" or schema.get("properties"):
        props = schema.get("properties") or {}
        keys = [k for k in (schema.get("required") or []) if k in props] or list(props)[:4]
        return {k: _dummy_value(k, props[k], depth + 1) for k in keys}
    if typ == "integer":
        return 1
    if typ == "number":
        return 1.5
    if typ == "boolean":
        return True
    lname = str(name).lower()
    if lname in ("command", "cmd"):
        return "ls -la"
    if any(k in lname for k in ("path", "file", "dir")):
        return "/absolute/path.txt"
    if any(k in lname for k in ("pattern", "query", "search")):
        return "TODO"
    if "url" in lname:
        return "https://example.com"
    return "..."


def example_call(tools):
    """One format example built from the client's first tool schema, so the
    argument names and shapes in the example match what the client
    actually expects."""
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        name, _desc, params = tool_parts(t)
        if not name:
            continue
        props = params.get("properties") if isinstance(params.get("properties"), dict) else {}
        req = [p for p in (params.get("required") or []) if p in props] or list(props)[:1]
        args = {p: _dummy_value(p, props[p]) for p in req}
        return json.dumps({"name": name, "arguments": args}, ensure_ascii=False)
    return '{"name":"read","arguments":{"path":"/absolute/path.txt"}}'


def example_call_v2(tools):
    """v2 skeleton (name line + one entry per required argument) built
    from the client's first tool schema: strings inline or in raw
    blocks (content-like keys always block form), non-strings as
    `key:= json`."""
    block_keys = {"command", "content", "text", "code", "prompt", "script"}
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        name, _desc, params = tool_parts(t)
        if not name:
            continue
        props = params.get("properties") if isinstance(params.get("properties"), dict) else {}
        req = [p for p in (params.get("required") or []) if p in props] or list(props)[:1]
        lines = [f"name: {name}"]
        for p in req:
            v = _dummy_value(p, props[p])
            if isinstance(v, str) and ("\n" in v or len(v) > 60
                                       or p.lower() in block_keys):
                lines += [f"{p}: <<<", v, ">>>"]
            elif isinstance(v, str):
                lines.append(f"{p}: {v}")
            else:
                lines.append(f"{p}:= {json.dumps(v, ensure_ascii=False)}")
        return "\n".join(lines)
    return "name: read\npath: /absolute/path.txt"


def tool_protocol_section(tools):
    """v2 guideline + compact tool spec of the available dispatch blocks
    (first turn or tool-spec hash change). The whole harness
    system text follows it separately (see muse_bridge.py); no
    AGENTS.md and no bridge-note wrapper here."""
    return (TOOL_PROTOCOL_FULL
            .replace("{example}", example_call_v2(tools))
            .replace("{spec}", compact_tool_spec(tools) or "(none)"))
