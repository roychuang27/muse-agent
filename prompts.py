"""Prompt templates and formatting helpers shared by muse-bridge and
muse-openai-api (kept verbatim in both; only sync-module comments differ).

All bridge prompt wording lives here so it can be tuned without touching
HTTP, gateway, or send plumbing in muse_openai.py.

Design notes (empirically verified against live Muse agents):
  - Plain user voice works; [System instructions] or claiming Muse is
    "inside <harness>" triggers refusal/impersonation guards.
  - Truthful separation (Muse in its own workspace; human reviewing and
    running drafted commands on their own machine) keeps
    compliance high.
  - The compact tool spec is sent on the first turn of a session,
    whenever the tool set or guideline wording changes, and refreshed
    every TOOL_SPEC_REFRESH_TURNS turns. It keeps nested argument shapes
    (e.g. edits: array[{oldText, newText}]) and short parameter
    descriptions: a bare "edits: array" leaves the agent guessing.
  - Drafted calls are validated against the request's tool schemas
    before returning them; an invalid draft gets a correction nudge in
    the same chat (valid sibling calls are kept, not re-run), failing
    open to the original reply after the nudge budget.
  - No AGENTS.md and no per-turn format reminder are injected; the
    JSON guideline is the only bridge-authored prompt in tools mode.
  - The harness/client system (or developer) prompt is pasted whole,
    verbatim and unparsed (tool-call paragraphs included), with only
    a [System Prompt]-style header stripped so it is not mistaken
    for an intercepted system block. Like the tool spec it is sent
    on first sight / change / periodic refresh; the backend chat
    retains it. Only the latest user turn or tool-result batch is
    sent per request -- never previous session history.
"""
import difflib
import json
import re


# Re-send the full tool specification every N tools-mode turns in a session
# (in addition to the first turn and whenever the tool set changes), so Muse
# retains exact parameter schemas even after long-session context compaction.
TOOL_SPEC_REFRESH_TURNS = 6

# Bridge-note delimiters wrap phantom/invalid-call nudges. No format
# reminder and no [System instructions] wrapper are emitted anymore.
BRIDGE_NOTE_START = "[Bridge note from the user]\n"
BRIDGE_NOTE_END = "[/Bridge note]\n\n"


# --------------------------------------------------------------------------
# Prompt templates (plain user voice)
# --------------------------------------------------------------------------

TOOL_PROTOCOL_FULL = """\
I'm working on my local machine, and I'd like your help drafting commands for my command executor.
You're in your own workspace — you aren't executing anything directly. Whenever you need to inspect files, search, edit, or run something on my machine, or delegate/launch a subagent on my machine, draft each command as a fenced ```json block in your reply using this exact shape:
```json
{example}
```
Rules for drafting commands:
- Only use tools from the list below, with their exact tool and argument names.
- Draft all independent commands you need in one reply (multiple ```json blocks or one JSON array `[{...}, {...}]`) instead of one per reply — each round trip is slow. Combine related inspection into one command with labeled sections (`echo --- name`) when that saves a round trip, use absolute paths when known, and bound output (head/tail, grep -n, counts) so results stay readable; do not dump whole large files, lockfiles, or binaries.
- Do not guess or fabricate local file contents or command output — draft a command and wait for my reply.
- I'll review/run your drafted commands on my side under my control and reply with each result as:
my machine responded to `<tool>` with
```output
...
```
- When you have the final answer or need my input (no local command needed), reply in plain text with no ```json command block.
- Never end a message with `:` or a progress lead-in ("checking...", "then the patch:") without putting the fenced ```json blocks in that same reply — a progress update by itself may be the only message the executor receives.
- Before sending, check for status claims, not just intentions: never say or imply that an action has been launched, started, delegated, or spawned, is running or waiting in the background, or that you will wait, continue, or report back later, unless a tool result already in this conversation proves it (for example a sessionID). Deciding or intending to act is not acting. If this reply mentions checking, reading, editing, running, continuing, launching, delegating, spawning, starting, or waiting for anything on my machine, the fenced json block that causes it must already be in this same reply, before any status sentence. There is no later message or bubble: if the block is not in this reply, the action does not happen. Reply in plain text only for a final answer that needs no further local action and claims no local or background work is underway.

Tools offered by my executor:
{spec}"""


TRUNCATED_EARLIER_NOTE = "[Earlier conversation truncated for length.]\n"
SYSTEM_TRUNCATED_NOTE = "\n[system truncated for length]"
MIDDLE_TRUNCATED_NOTE = "\n[... middle truncated for length ...]\n"

# {fence} grows past any backtick run inside the result, so output that
# itself contains ``` fences cannot break out of the output block.
TOOL_RESULT_PLAIN = "my machine responded with\n{fence}output\n{text}\n{fence}"
TOOL_RESULT_NAMED = "my machine responded to `{name}` with\n{fence}output\n{text}\n{fence}"
TOOL_RESULT_TARGETED = "my machine responded to `{name}` (`{target}`) with\n{fence}output\n{text}\n{fence}"


# --------------------------------------------------------------------------
# Formatting helpers
# --------------------------------------------------------------------------

_TARGET_KEYS = (
    "path", "filePath", "file_path", "file", "command",
    "pattern", "query", "url", "id", "name",
)


def extract_call_target(args):
    """Best-effort short target label from a tool call's arguments dict
    (e.g. file path, shell command, grep pattern) so tool outputs stay
    clearly linked to the call that produced them. Long commands keep
    head+tail: similar heredoc scripts share a head and differ at the
    tail, which is exactly what tells their results apart."""
    if not isinstance(args, dict):
        return ""
    for key in _TARGET_KEYS:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            one_line = " ".join(val.split())
            if len(one_line) > 80:
                return one_line[:48] + "..." + one_line[-29:]
            return one_line
    return ""


def format_tool_result(text, tool_name=None, target=None):
    """Render an OpenAI `tool` / `function` message in user voice."""
    longest = max((len(m.group(0)) for m in re.finditer(r"`+", text or "")),
                  default=0)
    fence = "`" * max(3, longest + 1)
    if tool_name and target:
        return TOOL_RESULT_TARGETED.format(name=tool_name, target=target,
                                           text=text, fence=fence)
    if tool_name:
        return TOOL_RESULT_NAMED.format(name=tool_name, text=text, fence=fence)
    return TOOL_RESULT_PLAIN.format(text=text, fence=fence)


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


def compact_tool_spec(tools):
    """OpenAI `tools` array -> one compact line per tool: signature with
    nested shapes, enums/defaults, short parameter descriptions, and a
    sentence-boundary tool description. One line per tool. Full JSON
    schemas would eat the prompt budget; this keeps what the agent
    needs to fill arguments correctly the first time."""
    lines = []
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        name = fn.get("name")
        if not name:
            continue
        desc = _short_text(fn.get("description"), 200)
        params = fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {}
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
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        if not fn.get("name"):
            continue
        params = fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {}
        props = params.get("properties") if isinstance(params.get("properties"), dict) else {}
        req = [p for p in (params.get("required") or []) if p in props] or list(props)[:1]
        args = {p: _dummy_value(p, props[p]) for p in req}
        return json.dumps({"name": fn["name"], "arguments": args}, ensure_ascii=False)
    return '{"name":"read","arguments":{"path":"/absolute/path.txt"}}'


def tool_protocol_section(tools):
    """JSON guideline + compact tool spec of the available toolcalls
    (first turn, tool change, or periodic refresh). The whole harness
    system text follows it separately (see muse_openai.py); no
    AGENTS.md and no bridge-note wrapper here."""
    return (TOOL_PROTOCOL_FULL
            .replace("{example}", example_call(tools))
            .replace("{spec}", compact_tool_spec(tools) or "(none)"))


PHANTOM_NUDGE = """\
Your previous reply contained no fenced json tool-call block, so nothing ran on my machine: no subagent was launched and no background work is underway. Reply now with either the actual fenced json block(s) for the command(s) you intended, in this reply, or a final plain-text answer that claims no pending or background action. Do not say you will wait, continue, or report back later unless a tool result already in this conversation proves work is underway."""


def phantom_nudge_section():
    """Follow-up sent in the same side chat when a tools-mode reply claims
    local/background action but contains no tool-call block, wrapped
    in the bridge-note delimiters."""
    return f"{BRIDGE_NOTE_START}{PHANTOM_NUDGE}\n[/Bridge note]"


# --------------------------------------------------------------------------
# Draft validation: catch schema-mismatched calls before the client does.
# A client-side rejection costs a full round trip and can partially execute
# a batch (valid siblings run, the invalid one errors, the agent may redo
# both). Validating here lets the bridge nudge for a correction in the same
# chat instead. Conservative: only missing-required, unknown-argument
# (when the schema forbids extras), primitive type, enum, and one level of
# nested-object mismatches count — anything ambiguous passes through.
# --------------------------------------------------------------------------

def _type_ok(value, typ):
    if isinstance(typ, list):
        return any(_type_ok(value, x) for x in typ)
    if typ == "string":
        return isinstance(value, str)
    if typ == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if typ == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if typ == "boolean":
        return isinstance(value, bool)
    if typ == "array":
        return isinstance(value, list)
    if typ == "object":
        return isinstance(value, dict)
    if typ == "null":
        return value is None
    return True


def _validate_args(args, schema, prefix=""):
    errors = []
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    for req in schema.get("required") or []:
        if req not in args:
            errors.append(f"{prefix}missing required argument '{req}'")
    if props and schema.get("additionalProperties") is False:
        for key in args:
            if key not in props:
                close = difflib.get_close_matches(str(key), list(props), n=1)
                hint = f" (did you mean '{close[0]}'?)" if close else ""
                errors.append(f"{prefix}unknown argument '{key}'{hint}")
    for key, value in args.items():
        pschema = props.get(key)
        if not isinstance(pschema, dict):
            continue
        if pschema.get("enum") is not None and value not in pschema["enum"]:
            errors.append(f"{prefix}argument '{key}' must be one of {pschema['enum']}")
            continue
        typ = pschema.get("type")
        if typ and not _type_ok(value, typ):
            errors.append(f"{prefix}argument '{key}' must be {typ}, "
                          f"got {type(value).__name__}")
            continue
        if isinstance(value, dict) and pschema.get("properties"):
            errors += _validate_args(value, pschema, f"{prefix}{key}.")
        elif isinstance(value, list) and isinstance(pschema.get("items"), dict) \
                and pschema["items"].get("properties"):
            for i, item in enumerate(value):
                if isinstance(item, dict):
                    errors += _validate_args(item, pschema["items"],
                                             f"{prefix}{key}[{i}].")
                else:
                    errors.append(f"{prefix}{key}[{i}] must be object, "
                                  f"got {type(item).__name__}")
    return errors


def validate_tool_calls(calls, tools):
    """Parsed calls -> (valid_calls, error_strings) against the request's
    tool schemas. Calls naming tools without a schema pass through (the
    allowlist already gated names)."""
    schemas = {}
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        if isinstance(fn, dict) and fn.get("name"):
            params = fn.get("parameters")
            schemas[str(fn["name"])] = params if isinstance(params, dict) else {}
    valid, errors = [], []
    for call in calls or []:
        name, args = call.get("name"), call.get("args")
        schema = schemas.get(name)
        if schema is None or not isinstance(args, dict):
            valid.append(call)
            continue
        errs = _validate_args(args, schema)
        if errs:
            errors.append(f"{name}: " + "; ".join(errs))
        else:
            valid.append(call)
    return valid, errors


def invalid_call_nudge_section(errors, tools, valid_names=()):
    """Correction nudge for schema-invalid drafts, bridge-note wrapped
    like the phantom nudge. Only the invalid tools' spec lines are
    repeated."""
    bad = {e.split(":", 1)[0] for e in errors}
    spec = "\n".join(line for line in compact_tool_spec(tools).splitlines()
                     if any(line.startswith(f"- {name}(") for name in bad))
    keep = (f" Do not repeat the already-accepted valid call(s): "
            f"{', '.join(valid_names)}." if valid_names else "")
    text = ("Your previous reply's tool call(s) did not match my executor's "
            "tool schemas, so nothing ran on my machine yet:\n"
            + "\n".join(f"- {e}" for e in errors)
            + "\nReply now with corrected fenced json block(s) for only the "
              "invalid call(s), using the exact argument names and shapes "
              "below." + keep
            + " Or reply with a final plain-text answer if no command is needed."
            + (f"\n{spec}" if spec else ""))
    return f"{BRIDGE_NOTE_START}{text}\n[/Bridge note]"
