"""Schema validation of drafted tool calls + correction nudge."""
import difflib
import re

from .prompt_text import BRIDGE_NOTE_START
from .tool_spec import compact_tool_spec, tool_parts

_INT_RE = re.compile(r"^-?\d+$")
_NUM_RE = re.compile(r"^-?\d+(\.\d+)?([eE][+-]?\d+)?$")


def _coerce_value(value, pschema):
    """Lossless type fixes for hand-drafted arguments: numeric/boolean
    strings for typed slots, integral floats for integers, and enum
    members matched case-insensitively. Anything ambiguous is left
    untouched for validation to reject (and the nudge to explain)."""
    if not isinstance(pschema, dict):
        return value
    enum = pschema.get("enum")
    if enum and isinstance(value, str):
        for member in enum:
            if isinstance(member, str) and member.lower() == value.lower():
                return member
    typ = pschema.get("type")
    if isinstance(typ, list):
        for t in typ:
            if t != "null":
                coerced = _coerce_value(value, {**pschema, "type": t})
                if coerced is not value or _type_ok(value, t):
                    return coerced
        return value
    if typ == "integer" and not isinstance(value, bool):
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, str) and _INT_RE.match(value.strip()):
            return int(value.strip())
    elif typ == "number" and not isinstance(value, bool):
        if isinstance(value, str) and _NUM_RE.match(value.strip()):
            s = value.strip()
            return int(s) if _INT_RE.match(s) else float(s)
    elif typ == "boolean" and isinstance(value, str):
        low = value.strip().lower()
        if low == "true":
            return True
        if low == "false":
            return False
    return value


def _coerce_args(args, schema):
    if not isinstance(args, dict) or not isinstance(schema, dict):
        return args
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    if not props:
        return args
    return {k: _coerce_value(v, props.get(k)) if k in props else v
            for k, v in args.items()}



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
        name, _desc, params = tool_parts(t)
        if name:
            schemas[name] = params
    valid, errors = [], []
    for idx, call in enumerate(calls or []):
        name, args = call.get("name"), call.get("args")
        schema = schemas.get(name)
        if schema is None or not isinstance(args, dict):
            valid.append(call)
            continue
        args = _coerce_args(args, schema)
        call["args"] = args  # in place: fail-open replies keep coercions
        errs = _validate_args(args, schema)
        if errs:
            errors.append(f"{name} (call {idx + 1}): " + "; ".join(errs))
        else:
            valid.append(call)
    return valid, errors


def invalid_call_nudge_section(errors, tools, valid_names=(), attempt=1):
    """Correction nudge for unusable drafts (syntax, schema, blocked),
    bridge-note wrapped like the phantom nudge. States explicitly what
    ran (nothing yet) and which valid blocks are held, lists the failed
    blocks with reasons, and repeats only the failed tools' spec lines.
    The second attempt escalates (last chance + retry budget)."""
    def _bad_name(e):
        head = e.split(":", 1)[0]
        return re.sub(r"\s*\(.*\)\s*$", "", head).strip()
    bad = {_bad_name(e) for e in errors}
    spec = "\n".join(line for line in compact_tool_spec(tools).splitlines()
                     if any(line.startswith(f"- {name}(") for name in bad))
    held = (f" Held valid block(s) (not yet run; they will run once the "
            f"failures are fixed — do not resend them): "
            f"{', '.join(valid_names)}." if valid_names else
            " No valid blocks are being held.")
    budget = ("This is the last correction attempt; after this I will "
              "report the failure instead of asking again."
              if attempt >= 2 else
              "One more correction attempt remains after this.")
    text = ("Your previous reply's dispatch(es) could not be used. "
            "Nothing has run on my machine yet." + held + "\nFailed:\n"
            + "\n".join(f"- {e}" for e in errors)
            + "\nReply now with corrected <<<DISPATCH>>> block(s) for "
              "only the failed block(s) above — no prose, do not resend "
              "held blocks — using the exact argument names and shapes "
              "below, and end with the `message_end` dispatch as the "
              "very last lines. " + budget
            + " Or reply with a final plain-text answer if no command is "
              "needed (held blocks above will still run), likewise "
              "ending with the `message_end` dispatch."
            + (f"\n{spec}" if spec else ""))
    return f"{BRIDGE_NOTE_START}{text}\n[/Bridge note]"
