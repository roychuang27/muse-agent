"""Draft extraction from reply text: v2 sentinel-framed tool calls
(<<<DISPATCH>>> blocks, docs/PROTOCOL_V2.md), the v2 `message_end`
round-finished control dispatch, and v1 fenced-JSON/<tool_call>
blocks. Both encodings are recognized, in reply order."""
import json
import re

from .json_repair import _DECODER as _TOLERANT_DECODER
from .json_repair import decode_values
from .tools import ARGS_KEYS, _call_name, _norm_call, canonical_tool_name


# --- v1 containers -------------------------------------------------------
# <tool_call[s]> tag (attrs allowed) or a ``` / ~~~ fence. Payloads are
# extracted with JSONDecoder.raw_decode (balanced, string-aware) so
# braces/fences inside string arguments cannot truncate them. When strict
# decoding fails — the common model slips in json_repair — the segment is
# repaired and retried; a truncated payload still fails closed.
_OPEN_RE = re.compile(r"<tool_calls?\b[^>]*>|`{3,}|~{3,}", re.I)
_FENCE_RE = re.compile(r"(?:`{3,}|~{3,})")
_CLOSE_TAG_RE = re.compile(r"</tool_calls?\s*>", re.I)
_SEGMENT_END_RE = re.compile(r"(?:`{3,}|~{3,}|</tool_calls?\s*>)", re.I)
_TAG_NAME_RE = re.compile(r"""\bname\s*=\s*["']([^"']+)["']""", re.I)
_BARE_START_RE = re.compile(r"(?m)^[ \t]*(?=[{\[])")

_CLOSE_TAG = "</tool_call>"


_LANG_RE = re.compile(r"[A-Za-z][\w-]*")
_FENCE_LANGS = {"json", "jsonc", "json5",
                "tool", "tools", "toolcall", "tool-call", "call"}

_JSON_DECODER = json.JSONDecoder()


def _looks_like_tool_call(item):
    if not isinstance(item, dict) or not _call_name(item):
        return False
    if any(k in item for k in ARGS_KEYS):
        return True
    fn = item.get("function")
    return isinstance(fn, dict) and any(k in fn for k in ARGS_KEYS)


def _skip_ws(text, i):
    while i < len(text) and text[i] in " \t\r\n﻿":
        i += 1
    return i


def _fence_lang_end(text, i):
    j = i
    while j < len(text) and text[j] in " \t":
        j += 1
    m = _LANG_RE.match(text, j)
    if not m:
        return True, j
    return m.group(0).lower() in _FENCE_LANGS, m.end()


def _after_fence_info(text, i):
    """Position after a fence opener's info string: same-line payload
    (```json {...}) stays; otherwise the rest of the line is info junk
    (```json tool) and the payload starts on the next line."""
    j = i
    while j < len(text) and text[j] in " \t":
        j += 1
    if j < len(text) and text[j] in "{[<":
        return j
    nl = text.find("\n", j)
    return len(text) if nl < 0 else nl + 1


def _tag_name(tag_text):
    m = _TAG_NAME_RE.search(tag_text or "")
    return m.group(1) if m else None


def _consume_openers(text, i):
    saw_tag = False
    while True:
        i = _skip_ws(text, i)
        m = re.match(r"<tool_calls?\b[^>]*>", text[i:], re.I)
        if m:
            saw_tag = True
            i += m.end()
            continue
        m = _FENCE_RE.match(text[i:])
        if m:
            ok, j = _fence_lang_end(text, i + m.end())
            if ok:
                i = _after_fence_info(text, j)
                continue
        return i, saw_tag


def _consume_closers(text, i):
    end = i
    while True:
        j = _skip_ws(text, end)
        m = _CLOSE_TAG_RE.match(text[j:])
        if m:
            end = j + m.end()
            continue
        m = _FENCE_RE.match(text[j:])
        if m:
            ok, k = _fence_lang_end(text, j + m.end())
            nxt = _skip_ws(text, k)
            if not ok:
                break
            if nxt < len(text) and text[nxt] in "{[":
                break  # next block's opener, not this block's closer
            end = j + m.end()
            continue
        break
    return end


def _strict_values(text, i):
    """Decode consecutive JSON values at i (strict). -> (values, end).
    Raises ValueError on the first bad value."""
    vals, n = [], len(text)
    while True:
        i = _skip_ws(text, i)
        if i >= n or text[i] not in "{[":
            break
        value, i = _JSON_DECODER.raw_decode(text, i)
        vals.append(value)
        j = _skip_ws(text, i)
        if j < n and text[j] == ",":
            k = _skip_ws(text, j + 1)
            if k < n and text[k] in "{[":
                i = k
                continue
            i = j + 1  # stray trailing comma: consume so closers align
            break
        i = j
    return vals, i


def _segment_end(text, i):
    m = _SEGMENT_END_RE.search(text, i)
    return m.start() if m else len(text)


def _items_of(values):
    """Decoded values -> (flat item list, explicit?)."""
    items, explicit = [], False
    for obj in values:
        if isinstance(obj, dict) and isinstance(obj.get("tool_calls"), list):
            items += obj["tool_calls"]
            explicit = True
        elif isinstance(obj, list):
            items += obj
        else:
            items.append(obj)
    return items, explicit


def _may_run(text, i):
    """(values, payload_end) for a fence/tag payload at i: strict first,
    tolerant-repair fallback. -> (None, i) when nothing decodes."""
    try:
        vals, end = _strict_values(text, i)
        if vals:
            return vals, end
    except ValueError:
        pass
    seg_end = _segment_end(text, i)
    vals, _complete = decode_values(text[i:seg_end])
    if vals:
        return vals, seg_end
    return None, i


def _collect(items, explicit, tag_name, allowed):
    """Items -> (calls, blocked_names, malformed_names). A name matching
    the allowlist only case-insensitively still runs (canonicalized);
    a name outside it is blocked; a matching name whose arguments
    cannot be normalized is malformed, not blocked."""
    got, blocked, malformed = [], [], []
    inner_keys = {"tool_calls"}
    for it in items:
        if not isinstance(it, dict):
            continue
        if tag_name and not _call_name(it):
            it = {**it, "name": tag_name}
        name = _call_name(it)
        if not name:
            continue
        canon = canonical_tool_name(name, allowed)
        allowed_hit = allowed is not None and canon in allowed
        if not (explicit or _looks_like_tool_call(it) or allowed_hit):
            continue
        call = _norm_call(it, allowed)
        if call:
            got.append(call)
        elif allowed is not None and not allowed_hit \
                and not (inner_keys & set(it)):
            blocked.append(str(name))
        else:
            malformed.append(str(name))
    return got, blocked, malformed


def _parse_v1_segments(text, allowed):
    segments = []
    pos = 0
    while pos < len(text):
        m = _OPEN_RE.search(text, pos)
        if not m:
            break
        start = m.start()
        tag_name = None
        if m.group(0).startswith("<"):
            payload_at, _saw = _consume_openers(text, m.end())
            explicit = True
            tag_name = _tag_name(m.group(0))
        else:
            ok, after_lang = _fence_lang_end(text, m.end())
            if not ok:
                pos = after_lang
                continue
            payload_at, explicit = _consume_openers(
                text, _after_fence_info(text, after_lang))
        payload_at = _skip_ws(text, payload_at)
        if payload_at >= len(text) or text[payload_at] not in "{[":
            pos = m.end()
            continue
        values, payload_end = _may_run(text, payload_at)
        if not values:
            pos = m.end()
            continue
        items, wrapper_explicit = _items_of(values)
        got, blk, mal = _collect(items, explicit or wrapper_explicit,
                                 tag_name, allowed)
        span_end = _consume_closers(text, payload_end)
        if got or blk or mal:
            segments.append({"start": start, "end": span_end, "calls": got,
                             "blocked": blk, "malformed": mal, "errors": []})
        pos = max(span_end, payload_end, m.end())
    return segments


# --- v2 sentinel-framed blocks (docs/PROTOCOL_V2.md) --------------------------
#
# <<<DISPATCH>>>
# name: <tool>
# key: <inline raw string>          (single-line strings, verbatim)
# key: <<<                          (multi-line string, verbatim until the
# ... raw content ...                matching >>> line; lengthen both
# >>>                                delimiters to dodge collisions)
# key:= <json>                      (non-strings, one line)
# <<<END>>>
#
# The parser is forgiving (tool: alias, two-line raw opener, optional
# surrounding code fence); the guideline teaches only the canonical form.

_V2_OPEN = "<<<DISPATCH>>>"
# Legacy opener (split so the banned keyword never appears contiguously
# in prompts or source): accepted by the parser, never taught or emitted.
_V2_LEGACY_OPEN = "<<<TOOL" + "CALL>>>"
_V2_OPENS = {_V2_OPEN, _V2_LEGACY_OPEN}
_V2_END = "<<<END>>>"
_V2_NAME_RE = re.compile(r"^\s*(?:name|tool)\s*:\s*(.*?)\s*$")
_V2_ARG_RE = re.compile(r"^\s*([A-Za-z_][\w-]*)\s*(:=|:)(.*)$")
_V2_FENCE_OPEN_RE = re.compile(r"^\s*(?:`{3,}|~{3,})")
_V2_FENCE_CLOSE_RE = re.compile(r"^\s*(?:`{3,}|~{3,})\s*$")


def _text_lines(text):
    """-> [(start, end, content_without_eol)] per line."""
    out, pos = [], 0
    for part in text.splitlines(True):
        out.append((pos, pos + len(part), part.rstrip("\r\n")))
        pos += len(part)
    return out


def _v2_snippet(s):
    return " ".join(str(s).split())[:60]


def _drop_stray_v2_end_lines(chunk):
    """Drop standalone end-marker lines from visible prose. The model
    sometimes duplicates a block's closer (or emits one in place of the
    message_end dispatch); outside a block such a line is framing
    noise, never prose. Inline mentions and lengthened-raw content
    (which lives inside a segment, not in these chunks) are untouched."""
    return "".join(part for part in chunk.splitlines(True)
                   if part.strip() != _V2_END)


def _consume_raw(lines, j, count):
    """Raw block content from line j until a line that is exactly
    '>' * count. -> (content|None, next_index, terminator) where
    terminator is 'closed' | 'end' | 'open' | 'eof'; next_index is the
    terminator line (unconsumed) except for 'closed' (past the closer)."""
    closer = ">" * count
    content = []
    while j < len(lines):
        s = lines[j][2].strip()
        if s == closer:
            return "\n".join(content), j + 1, "closed"
        # Sentinel lines terminate (as an error) only in the default
        # <<< form; a lengthened opener means the writer already dodged
        # collisions, so sentinel-looking lines are ordinary content.
        if count == 3 and s == _V2_END:
            return None, j, "end"
        if count == 3 and s in _V2_OPENS:
            return None, j, "open"
        content.append(lines[j][2])
        j += 1
    return None, j, "eof"


def parse_v2_blocks(text, allowed=None):
    """Sentinel-framed blocks -> (segments, syntax_errors). Each segment
    is {start,end,calls,blocked,malformed,errors}; syntax errors are
    'tool: block N: ...' strings for the correction nudge. A block with
    any syntax error emits no call (siblings still do)."""
    lines = _text_lines(text)
    segments, errors = [], []
    i, block_no = 0, 0
    while i < len(lines):
        if lines[i][2].strip() not in _V2_OPENS:
            i += 1
            continue
        block_no += 1
        span_start = lines[i][0]
        p = i - 1
        while p >= 0 and lines[p][2].strip() == "":
            p -= 1
        if p >= 0 and _V2_FENCE_OPEN_RE.match(lines[p][2]):
            span_start = lines[p][0]  # tolerate a wrapping code fence
        block_errors, args, tool, closed = [], {}, None, False
        span_end, j = lines[i][1], i + 1
        while j < len(lines) and lines[j][2].strip() == "":
            j += 1
        m = _V2_NAME_RE.match(lines[j][2]) if j < len(lines) else None
        if not m or not m.group(1).strip():
            found = _v2_snippet(lines[j][2]) if j < len(lines) else "<end of reply>"
            block_errors.append(
                f"toolcall: block {block_no}: expected a 'name: <tool>' line "
                f"after {_V2_OPEN}, found '{found}'")
            while j < len(lines) and lines[j][2].strip() != _V2_END and lines[j][2].strip() not in _V2_OPENS:
                j += 1
            if j < len(lines) and lines[j][2].strip() == _V2_END:
                span_end, j = lines[j][1], j + 1
            elif j < len(lines):
                span_end = lines[j][0]
            else:
                span_end = len(text)
            segments.append({"start": span_start, "end": span_end, "calls": [],
                             "blocked": [], "malformed": [],
                             "errors": block_errors})
            errors += block_errors
            i = j
            continue
        tool = m.group(1).strip().strip("\"'")
        j += 1
        aborted = False
        while j < len(lines) and not aborted:
            s = lines[j][2].strip()
            if s == "":
                j += 1
                continue
            if s == _V2_END:
                closed, span_end, j = True, lines[j][1], j + 1
                break
            if s in _V2_OPENS:
                block_errors.append(
                    f"{tool}: block {block_no}: missing {_V2_END} line "
                    f"before the next {_V2_OPEN}")
                span_end = lines[j][0]
                aborted = True
                break
            am = _V2_ARG_RE.match(lines[j][2])
            if not am:
                block_errors.append(
                    f"{tool}: block {block_no}: expected an argument line "
                    f"('<key>: ...') or {_V2_END}, found '{_v2_snippet(s)}'")
                j += 1
                while j < len(lines) \
                        and lines[j][2].strip() != _V2_END and lines[j][2].strip() not in _V2_OPENS:
                    j += 1
                continue
            key, sep, rest = am.group(1), am.group(2), am.group(3)
            if key in ("name", "tool") and sep == ":":
                block_errors.append(
                    f"{tool}: block {block_no}: duplicate 'name:' line; "
                    "arguments follow the single name line")
                j += 1
                continue
            if sep == ":=":
                valtxt = rest.strip()
                vals, complete = decode_values(valtxt) if valtxt else ([], False)
                if complete and vals:
                    args[key] = vals[0] if len(vals) == 1 else vals
                else:
                    block_errors.append(
                        f"{tool}: block {block_no}: argument '{key}' after "
                        f"':=' is not valid JSON: '{_v2_snippet(valtxt)}'")
                j += 1
                continue
            rstripped = rest.strip()
            if re.fullmatch(r"<{3,}", rstripped):
                count = len(rstripped)
                content, j, term = _consume_raw(lines, j + 1, count)
                if term != "closed":
                    block_errors.append(
                        f"{tool}: block {block_no}: argument '{key}' opened "
                        f"with {'<' * count} but no {'>' * count} line before "
                        f"{_V2_END if term == 'end' else 'the block ended'}")
                    if term == "end":
                        closed, span_end, j = True, lines[j][1], j + 1
                    elif term == "open":
                        span_end = lines[j][0]
                    else:
                        span_end = len(text)
                    aborted = True
                    break
                args[key] = content
                continue
            if rstripped == "":
                # Two-line form (`key:` then a `<<<` line) or empty string.
                k = j + 1
                while k < len(lines) and lines[k][2].strip() == "":
                    k += 1
                if k < len(lines) and re.fullmatch(r"<{3,}", lines[k][2].strip()):
                    count = len(lines[k][2].strip())
                    content, j, term = _consume_raw(lines, k + 1, count)
                    if term != "closed":
                        block_errors.append(
                            f"{tool}: block {block_no}: argument '{key}' opened "
                            f"with {'<' * count} but no {'>' * count} line before "
                            f"{_V2_END if term == 'end' else 'the block ended'}")
                        if term == "end":
                            closed, span_end, j = True, lines[j][1], j + 1
                        elif term == "open":
                            span_end = lines[j][0]
                        else:
                            span_end = len(text)
                        aborted = True
                        break
                    args[key] = content
                    continue
                args[key] = ""
                j += 1
                continue
            args[key] = rstripped  # inline raw scalar, verbatim to EOL
            j += 1
        if not closed and not aborted:
            block_errors.append(
                f"{tool}: block {block_no}: missing {_V2_END} line "
                "(block never closed)")
            span_end = len(text)
            j = len(lines)
        if closed and not block_errors:
            p = j
            while p < len(lines) and lines[p][2].strip() == "":
                p += 1
            if p < len(lines) and _V2_FENCE_CLOSE_RE.match(lines[p][2]):
                span_end, j = lines[p][1], p + 1  # fence tolerance
        seg_calls, seg_blocked, seg_malformed = [], [], []
        # `message_end` is a bridge control dispatch, not an executor
        # tool: never allowlist-blocked, never emitted as a call, and
        # any stray arguments are tolerated (forgiving parser). Only a
        # cleanly closed block counts; a malformed one falls back to
        # the quiet-settle wait like any other broken draft.
        seg_message_end = bool(closed and not block_errors and tool
                               and str(tool).lower() == "message_end")
        if seg_message_end:
            pass
        elif closed and not block_errors and tool:
            call = _norm_call({"name": tool, "arguments": args}, allowed)
            if call:
                seg_calls = [call]
            elif allowed is not None \
                    and canonical_tool_name(tool, allowed) not in allowed:
                seg_blocked = [str(tool)]
            else:
                seg_malformed = [str(tool)]
        elif tool and block_errors:
            seg_malformed = [str(tool)]
        segments.append({"start": span_start, "end": span_end,
                         "calls": seg_calls, "blocked": seg_blocked,
                         "malformed": seg_malformed, "errors": block_errors,
                         "message_end": seg_message_end})
        errors += block_errors
        i = j
    return segments, errors


def parse_reply_drafts(text, allowed=None):
    """-> (visible_text, calls, syntax_errors, message_end). v2 sentinel
    blocks and v1 fenced-JSON blocks are both recognized, merged in
    reply order (overlapping later segments dropped). Ordinary non-tool
    JSON is left untouched; allowlist-blocked drafts are stripped and
    noted. syntax_errors are v2 parse failures ('tool: block N: ...')
    for the correction nudge; the blocks behind them emit no call.
    message_end is True only when a clean `message_end` dispatch is the
    last non-whitespace content of the reply: it marks the round
    finished, so the bridge need not wait out the quiet-settle fallback.
    A marker with prose or another dispatch after it does not count
    (it is still stripped from the visible text), and one inside a
    lengthened raw argument is ordinary content, never a marker.
    Stray standalone end-marker lines outside any block (a duplicated
    closer) are likewise stripped and do not void the marker."""
    if not text:
        return text, [], [], False
    segments = _parse_v1_segments(text, allowed)
    v2_segments, _errs = parse_v2_blocks(text, allowed)
    segments += v2_segments
    segments.sort(key=lambda s: (s["start"], -(s["end"] - s["start"])))
    accepted, last_end = [], -1
    for seg in segments:
        if seg["start"] < last_end:
            continue
        accepted.append(seg)
        last_end = max(last_end, seg["end"])
    if not accepted:
        accepted = _bare_segments(text, allowed)
        if not accepted:
            cleaned = _drop_stray_v2_end_lines(text)
            return (cleaned.strip() if cleaned != text else text), [], [], False
    message_end = any(seg.get("message_end")
                      and not _drop_stray_v2_end_lines(
                          text[seg["end"]:]).strip()
                      for seg in accepted)
    calls, blocked, malformed, errors = [], [], [], []
    offered = ""
    if allowed:
        names = sorted(str(a) for a in allowed)
        offered = ", ".join(names[:12]) + (f", +{len(names) - 12} more" if len(names) > 12 else "")
    for idx, seg in enumerate(accepted):
        calls += seg["calls"]
        blocked += seg["blocked"]
        malformed += seg["malformed"]
        errors += seg["errors"]
        for name in seg["blocked"]:
            errors.append(
                f"{name} (block {idx + 1}): tool not offered this session"
                + (f" (offered: {offered})" if offered else "")
                + "; pick an offered tool or answer in plain text")
        for name in seg["malformed"]:
            if not seg["errors"]:
                errors.append(
                    f"{name} (block {idx + 1}): dispatch could not be parsed "
                    "(arguments unusable); send string arguments verbatim "
                    "in a <<<DISPATCH>>> block")
    visible, last = [], 0
    for seg in accepted:
        visible.append(_drop_stray_v2_end_lines(text[last:seg["start"]]))
        last = seg["end"]
    visible.append(_drop_stray_v2_end_lines(text[last:]))
    out = "".join(visible).strip()
    if blocked:
        out = (out + "\n\n[draft tool call(s) blocked by bridge allowlist: "
               + ", ".join(blocked) + "]").strip()
    if malformed:
        out = (out + "\n\n[draft tool call(s) could not be parsed: "
               + ", ".join(malformed) + "]").strip()
    return out, calls, errors, message_end


def parse_text_toolcalls_detailed(text, allowed=None):
    """-> (visible_text, calls, syntax_errors). See parse_reply_drafts;
    this wrapper drops the message_end flag for older callers."""
    visible, calls, errors, _message_end = parse_reply_drafts(text, allowed)
    return visible, calls, errors


def _bare_segments(text, allowed):
    segments = []
    for m in _BARE_START_RE.finditer(text):
        at = m.end()
        try:
            obj, end = _TOLERANT_DECODER.raw_decode(text, at)
        except ValueError:
            continue
        items, _expl = _items_of([obj])
        got = []
        for it in items:
            if not isinstance(it, dict):
                continue
            name = _call_name(it)
            if not name or not _looks_like_tool_call(it):
                continue
            if allowed is not None \
                    and canonical_tool_name(name, allowed) not in allowed:
                continue
            call = _norm_call(it, allowed)
            if call:
                got.append(call)
        if got:
            segments.append({"start": at, "end": end, "calls": got,
                             "blocked": [], "malformed": [], "errors": []})
    return segments


def parse_text_toolcalls(text, allowed=None):
    """-> (visible_text_with_blocks_removed, [{name,args}]). See
    parse_text_toolcalls_detailed for the syntax-error channel."""
    visible, calls, _errors = parse_text_toolcalls_detailed(text, allowed)
    return visible, calls
