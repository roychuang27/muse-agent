"""Tolerant JSON decoding for model-drafted tool calls.

Muse drafts ```json blocks by hand. Strict JSON decoding rejects the
slips a language model makes most often: trailing commas, // comments,
literal newlines/tabs inside strings (multi-line shell/write/edit
content), single-backslash regex escapes (\\d, \\s, \\.), Python literals
(True/None), smart quotes, and single-quoted strings. On any of those
the strict decoder fails and the draft used to leak into chat as raw
text (or get stripped with a misleading allowlist note) while nothing
executed.

The repair scanner rewrites those cases — string-aware, so braces,
commas and comment markers inside string values are never touched —
into strict JSON. Anything it cannot fix still fails closed: truncated
payloads are never auto-closed.
"""
import json

# strict=False permits literal control characters inside strings.
_DECODER = json.JSONDecoder(strict=False)

_ESCAPABLE = set('"\\/bfnrtu')
_HEX = set("0123456789abcdefABCDEF")
_LITERAL_WORDS = {"True": "true", "False": "false", "None": "null"}
# Either member of a smart-quote pair may open or close (models mix them).
_SMART_CLOSES = {"“": ("“", "”"), "”": ("“", "”"),
                "‘": ("‘", "’"), "’": ("‘", "’")}


def _scan_string(seg, i, quote):
    """Scan one string starting at seg[i] (quote char: " ' “ ” ‘ ’), emitting
    strict double-quoted JSON. Returns (text, next_index)."""
    close = _SMART_CLOSES.get(seg[i], (seg[i],))
    i += 1
    n = len(seg)
    out = ['"']
    while i < n:
        c = seg[i]
        if c in close:
            out.append('"')
            return "".join(out), i + 1
        if c == "\\":
            if i + 1 >= n:
                out.append("\\\\")
                i += 1
                break
            nx = seg[i + 1]
            if nx in _ESCAPABLE:
                out.append("\\" + nx)
                i += 2
                continue
            if nx == "u":
                hexpart = seg[i + 2:i + 6]
                if len(hexpart) == 4 and all(ch in _HEX for ch in hexpart):
                    out.append("\\u" + hexpart)
                    i += 6
                else:
                    out.append("\\\\u")
                    i += 2
                continue
            if nx == "'":
                out.append("'")
                i += 2
                continue
            if nx == '"':
                out.append('\\"')
                i += 2
                continue
            # Invalid escape (regex \d, path \U, ...): double the
            # backslash so the value keeps the literal character.
            out.append("\\\\")
            i += 1
            continue
        if c == '"':
            out.append('\\"')
            i += 1
            continue
        if c == "\n":
            out.append("\\n")
            i += 1
            continue
        if c == "\r":
            out.append("\\r")
            i += 1
            continue
        if c == "\t":
            out.append("\\t")
            i += 1
            continue
        if ord(c) < 0x20:
            out.append(f"\\u{ord(c):04x}")
            i += 1
            continue
        out.append(c)
        i += 1
    out.append('"')  # unterminated: close; structure checks decide validity
    return "".join(out), i


def _skip_ws_comments(seg, i):
    n = len(seg)
    while i < n:
        if seg[i] in " \t\r\n":
            i += 1
        elif seg[i:i + 2] == "//":
            j = seg.find("\n", i)
            i = n if j < 0 else j
        elif seg[i:i + 2] == "/*":
            j = seg.find("*/", i + 2)
            i = n if j < 0 else j + 2
        else:
            break
    return i


def repair_json(seg):
    """Model-slipped JSON text -> strict JSON text (best effort)."""
    seg = seg.lstrip("﻿")
    out, i, n = [], 0, len(seg)
    prev_sig = ""
    while i < n:
        c = seg[i]
        if seg[i:i + 2] == "//":
            j = seg.find("\n", i)
            i = n if j < 0 else j
            continue
        if seg[i:i + 2] == "/*":
            j = seg.find("*/", i + 2)
            i = n if j < 0 else j + 2
            out.append(" ")
            continue
        if c in "\"'“”‘’":
            text, i = _scan_string(seg, i, c)
            out.append(text)
            prev_sig = '"'
            continue
        if c == ",":
            j = _skip_ws_comments(seg, i + 1)
            if j < n and seg[j] in "}]":
                i += 1  # trailing comma: drop
                continue
            out.append(",")
            prev_sig = ","
            i += 1
            continue
        if c.isalpha() or c == "_":
            j = i + 1
            while j < n and (seg[j].isalnum() or seg[j] in "_-"):
                j += 1
            word = seg[i:j]
            k = j
            while k < n and seg[k] in " \t\r\n":
                k += 1
            if prev_sig in "{," and k < n and seg[k] == ":" \
                    and word not in _LITERAL_WORDS:
                out.append(json.dumps(word, ensure_ascii=False))
                prev_sig = '"'
            else:
                out.append(_LITERAL_WORDS.get(word, word))
                prev_sig = word[-1:]
            i = j
            continue
        out.append(c)
        if c not in " \t\r\n":
            prev_sig = c
        i += 1
    return "".join(out)


def decode_values(seg):
    """Repair + decode every JSON value in seg.
    -> (values, complete). complete=False when decoding stopped at an
    unparseable remainder (e.g. a truncated trailing value) after at
    least the returned values; values=[] when nothing decoded."""
    text = repair_json(seg)
    vals, i, n = [], 0, len(text)
    while True:
        while i < n and text[i] in " \t\r\n":
            i += 1
        if i >= n:
            return vals, True
        if text[i] == ",":
            i += 1
            continue
        try:
            value, i = _DECODER.raw_decode(text, i)
        except ValueError:
            return vals, False
        vals.append(value)


def loads_tolerant(text):
    """Decode a single JSON value tolerantly. -> value, or None when the
    text is not one complete JSON value."""
    if not isinstance(text, str) or not text.strip():
        return None
    vals, complete = decode_values(text)
    if vals and complete and len(vals) == 1:
        return vals[0]
    if vals and complete:
        return vals
    return None
