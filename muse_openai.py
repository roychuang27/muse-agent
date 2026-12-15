#!/usr/bin/env python3
"""Expose your muse.ai agent (via muse-cli) as a local OpenAI-compatible API.

    GET  /v1/models
    POST /v1/chat/completions     (stream=true supported, see README)
    POST /v1/completions          (legacy prompt form, mapped to one user turn)
    GET  /health

How it works (mirrors `muse-cli send` in muse_cli/cli.py):
  1. a pool of muse-cli Gateway connections (Noise/WebSocket tunnels to
     your VM), one per in-flight completion — a single Gateway discards
     other requests' frames, so concurrency needs separate connections.
     Requests to the same chat serialize on a per-session lock; requests
     to different chats run in parallel. A client that does not pin a
     session (model `muse`, no session_id/thread) gets its own side chat
     per conversation (fingerprinted, persisted in .bridge-state.json);
     `muse:<id>` pins a chat, `muse-main` is the main chat.
  2. baseline = seq of the newest event in chat.history,
  3. send via chat.stream, then poll chat.history until a genuine reply lands
     (is_reply(): message.assistant, seq > baseline, has text + status, and
      not a proactive self-referencing push).

OpenAI clients send the whole conversation on every request, Muse is
stateful, so each request is *synced* against Muse history: messages already
present there are not resent; only the new suffix is sent (flattened to one
Muse message when it spans several turns). See README.md.

Stdlib only, on top of the installed muse-cli package. Binds 127.0.0.1 by
default; an optional Bearer key guards it (--api-key / MUSE_OPENAI_API_KEY).
"""
import argparse
import base64
import hashlib
import mimetypes
import struct
import json
import queue as queue_mod
import os
import re
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

# muse-cli is installed as a uv tool (isolated venv), so plain `python3`
# cannot import it. Point at that site-packages when needed.
try:
    import muse_cli.cli  # noqa: F401
except ImportError:
    import glob
    for pat in (os.path.expanduser("~/.local/share/uv/tools/muse-cli/lib/python*/site-packages"),
                os.path.expanduser("~/.local/lib/python*/site-packages")):
        for p in sorted(glob.glob(pat)):
            if p not in sys.path:
                sys.path.insert(0, p)
    import muse_cli.cli  # noqa: F401

from muse_cli.cli import connect, event_resources, fmt_event, is_reply, load_config, start_session  # noqa: E402
from muse_cli.gateway import AuthError, GatewayError  # noqa: E402
from muse_cli import gateway as _gwmod  # noqa: E402

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
import prompts  # noqa: E402


# muse-cli sends each request as ONE Noise frame (<=65535 bytes) and never
# chunks, so any attachment bigger than ~48KB fails with
# NoiseInvalidMessage. The receive side already reassembles chunked
# frames; mirror that on send (probed live: 787KB image delivered).
def _chunked_send_envelope(self, service_id, frame_bytes):
    outer = _gwmod.ServiceRequest(service=service_id, payload=frame_bytes).SerializeToString()
    chunk_id = struct.unpack("<q", os.urandom(8))[0]
    size = 60000
    parts = [outer[i:i + size] for i in range(0, len(outer), size)] or [b""]
    with self._send_lock:
        for idx, part in enumerate(parts):
            fr = _gwmod.NoiseTransportFrame(chunk_id=chunk_id, chunk_index=idx,
                                            total_chunks=len(parts), payload=part)
            self.ws.send_bytes(bytes(self.noise.encrypt(fr.SerializeToString())))


if not getattr(_gwmod.Gateway, "_bridge_chunked_send", False):
    _gwmod.Gateway._send_envelope = _chunked_send_envelope
    _gwmod.Gateway._bridge_chunked_send = True

MODEL = "muse"
LOOPBACK = {"127.0.0.1", "::1", "localhost"}

_LOG_LOCK = threading.Lock()


def log(message):
    """One dedicated backend log line on stderr: [HH:MM:SS] muse-openai: ...

    Routine successful /health and /v1/models probes are deliberately not
    logged (the Vibe panel polls them and would flood the log); chat
    lifecycle, toolcall parsing, nudges and errors are. Prompt and reply
    contents are never logged, only sizes and metadata.
    """
    stamp = time.strftime("%H:%M:%S")
    with _LOG_LOCK:
        sys.stderr.write(f"[{stamp}] muse-openai: {str(message).rstrip()}\n")
        sys.stderr.flush()


class BridgeError(RuntimeError):
    def __init__(self, status, message, kind="server_error"):
        super().__init__(message)
        self.status, self.kind = status, kind


class BridgeTimeout(BridgeError):
    def __init__(self, message, partial=""):
        super().__init__(504, message, "timeout")
        self.partial = partial


class ClientGone(Exception):
    pass


# --------------------------------------------------------------------------
# OpenAI message flattening / latest-turn sending
# --------------------------------------------------------------------------


def _parse_data_url(url):
    """data:<mime>;base64,<data> -> (mime, base64) or None."""
    if not isinstance(url, str) or not url.startswith("data:"):
        return None
    head, sep, data = url[5:].partition(",")
    if not sep or ";base64" not in head:
        return None
    return head.split(";")[0] or "application/octet-stream", data.strip()


def _attachment_item(kind, mime, filename, data_base64):
    mime = mime or ("image/png" if kind == "image" else "application/octet-stream")
    if not filename:
        ext = mimetypes.guess_extension(mime) or (".png" if kind == "image" else ".bin")
        filename = ("image" if kind == "image" else "file") + ext
    filename = os.path.basename(str(filename)) or "file.bin"
    return {"type": kind, "data_base64": data_base64,
            "mime_type": mime, "filename": filename}


def _part_attachment(part):
    """OpenAI content part -> Muse chat.stream item
    ({type: image|file, data_base64, mime_type, filename}) or None.
    Probed live Dec 2026: image/file items are stored server-side and
    shown to Muse; `document` is not a valid variant."""
    if not isinstance(part, dict):
        return None
    t = str(part.get("type") or "")
    # image_url / input_image with a data: URL (client clipboard paste)
    url = None
    iu = part.get("image_url")
    if isinstance(iu, dict):
        url = iu.get("url")
    elif isinstance(iu, str):
        url = iu
    if url is None and t in ("image_url", "input_image", "image"):
        url = part.get("url")
    parsed = _parse_data_url(url) if url else None
    if parsed:
        mime, data = parsed
        kind = "image" if mime.startswith("image/") else "file"
        return _attachment_item(kind, mime, part.get("filename") or part.get("name"), data)
    # file / input_file / document, nested or flat
    f = part.get("file") if isinstance(part.get("file"), dict) else {}
    data = (f.get("file_data") or f.get("data") or f.get("data_base64")
            or part.get("file_data") or part.get("data") or part.get("data_base64"))
    if isinstance(data, str) and data:
        parsed = _parse_data_url(data)
        mime = (parsed[0] if parsed else None) or f.get("mime_type") or part.get("mime_type")             or part.get("media_type")
        if t in ("input_audio", "audio") and not mime:
            fmt = part.get("format") or (part.get("input_audio") or {}).get("format") or "wav"
            mime = f"audio/{fmt}"
        kind = "image" if (t in ("input_image", "image")
                           or (mime or "").startswith("image/")) else "file"
        return _attachment_item(kind, mime,
                                f.get("filename") or part.get("filename") or part.get("name"),
                                parsed[1] if parsed else data)
    return None


def content_attachments(content):
    if not isinstance(content, list):
        return []
    return [a for a in (_part_attachment(p) for p in content) if a]


def _attachment_placeholder(item):
    # Same shape the server appends to the stored turn
    # ([image:<mime> workspace/.../<filename>]).
    return f"[{item['type']}:{item['mime_type']} {item['filename']}]"

def content_text(content):
    """OpenAI content (str | parts list) -> plain text. Attachment parts
    become [image:<mime> <filename>] placeholders; the bytes ride as
    separate chat.stream items (see content_attachments)."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content)
    out = []
    for part in content:
        if not isinstance(part, dict):
            out.append(str(part))
            continue
        t = part.get("type", "")
        att = _part_attachment(part)
        if att:
            out.append(_attachment_placeholder(att))
        elif t in ("text", "input_text") or "text" in part:
            out.append(str(part.get("text", "")))
        elif t == "image_url" or "image_url" in part:
            iu = part.get("image_url")
            url = iu.get("url", "") if isinstance(iu, dict) else str(iu or "")
            out.append(f"[image: {url[:120]}]")
        else:
            out.append(f"[{t or 'part'} omitted]")
    return "\n".join(x for x in out if x)


_TOOL_RESULT_HDR_RE = re.compile(
    r"^my machine responded(?: to `[^`\n]+`(?: \(\`[^`\n]+\`\))?)? with\b", re.I)
# A standalone [System Prompt]-style header line (or the same token inline
# at the very start). Only the header is removed so it cannot be mistaken
# for an intercepted system block; the rest of the harness system/developer
# text is forwarded verbatim, tool-call paragraphs included -- no parsing,
# no isolating sections.
_SYSTEM_HEADER_LINE_RE = re.compile(
    r"(?im)^[ \t]*(?:#{1,6}[ \t]*)?"
    r"(?:\[/?(?:harness[ \t]+)?(?:system|developer)"
    r"(?:[ \t]+(?:prompt|instructions?|message))?\]"
    r"|</?(?:system|developer)(?:[ \t]+(?:prompt|instructions?|message))?>"
    r"|(?:harness[ \t]+)?(?:system|developer)"
    r"[ \t]+(?:prompt|instructions?|message)[ \t]*:"
    r"|#{1,6}[ \t]+(?:harness[ \t]+)?(?:system|developer)"
    r"[ \t]+(?:prompt|instructions?|message)[ \t]*:?)"
    r"[ \t]*\n?")
_SYSTEM_HEADER_INLINE_RE = re.compile(
    r"(?i)\A\s*(?:\[/?(?:harness\s+)?(?:system|developer)"
    r"(?:\s+(?:prompt|instructions?|message))?\]"
    r"|</?(?:system|developer)(?:\s+(?:prompt|instructions?|message))?>)\s*")


def _norm(text):
    return " ".join(str(text or "").split()).lower()


def strip_system_header(text):
    """Harness system/developer text verbatim, minus any [System Prompt]
    (or alike) header. Nothing else is parsed or removed."""
    text = _SYSTEM_HEADER_LINE_RE.sub("", str(text or ""))
    text = _SYSTEM_HEADER_INLINE_RE.sub("", text)
    return text.strip()


def _call_args_obj(call):
    """OpenAI tool_call -> (name, arguments-dict). Arguments arrive as a JSON
    string (or already an object from some clients)."""
    fn = call.get("function") if isinstance(call, dict) else None
    if not isinstance(fn, dict):
        fn = call if isinstance(call, dict) else {}
    name = fn.get("name") or (call.get("name") if isinstance(call, dict) else None) or "?"
    args = fn.get("arguments") if "arguments" in fn else fn.get("args", {})
    if isinstance(args, str):
        try:
            args = json.loads(args or "{}")
        except ValueError:
            args = {"_raw": args}
    return str(name), args if isinstance(args, dict) else {"_value": args}


def canonical_toolcalls(calls):
    """Deterministic plain-text rendering of assistant tool calls."""
    blocks = []
    for c in calls or []:
        if not isinstance(c, dict):
            continue
        name, args = _call_args_obj(c)
        blocks.append("<tool_call>" + json.dumps(
            {"name": name, "arguments": args}, sort_keys=True, ensure_ascii=False) + "</tool_call>")
    return "\n".join(blocks)


def split_messages(messages):
    """-> (system_text, [(role, text, attachments), ...]) with
    system/developer prompts collected as system_text (whole text,
    only a [System Prompt]-style header stripped) and tool/function
    folded to user. Attachments only ride on user turns."""
    system, turns = [], []
    id_to_call = {}
    for m in messages or []:  # map tool_call_id -> (name, target) for result rendering
        if isinstance(m, dict):
            for c in m.get("tool_calls") or []:
                if isinstance(c, dict) and c.get("id"):
                    cname, cargs = _call_args_obj(c)
                    id_to_call[c["id"]] = (cname, prompts.extract_call_target(cargs))
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "user").lower()
        text = content_text(m.get("content"))
        atts = content_attachments(m.get("content"))
        if m.get("tool_calls"):  # assistant tool-call turn (OpenAI structured)
            blocks = canonical_toolcalls(m["tool_calls"])
            text = (f"{text}\n{blocks}" if text else blocks).strip()
        if role in ("system", "developer"):
            text = strip_system_header(text)
            if text:
                system.append(text)
        elif role in ("user", "assistant"):
            turns.append((role, text, atts if role == "user" else []))
        elif role in ("tool", "function"):
            tname, target = id_to_call.get(m.get("tool_call_id"), (m.get("name"), ""))
            turns.append(("user", prompts.format_tool_result(text, tname, target), atts))
        else:  # unknown roles
            turns.append(("user", f"[{role}]\n{text}" if text else f"[{role}]", atts))
    return "\n\n".join(system), turns


def latest_turns(incoming):
    """Only what Muse has not already got in its own chat history: the
    trailing segment after the last assistant turn. A tool-result batch
    is kept whole; otherwise just the latest user turn. Earlier client
    history is never resent -- the backend is a chat app and already
    holds it. Ends with an assistant turn -> [] (a replay)."""
    segment = []
    for turn in reversed(incoming):
        if turn[0] == "assistant":
            break
        segment.append(turn)
    segment.reverse()
    if any(_TOOL_RESULT_HDR_RE.match(t or "") for _r, t, _a in segment):
        return segment
    return segment[-1:]


def build_prompt(system_text, new_turns, truncated=False, body_prefix=""):
    """Latest turn(s) -> the single text message sent to Muse: JSON
    guideline + tool spec (body_prefix, tools mode, on demand), then the
    whole harness system text pasted plain (no [System instructions]
    wrapper/header), then the latest user turn or tool-result batch."""
    if all(r == "user" for r, _t, _a in new_turns):
        body = "\n\n".join(t for _r, t, _a in new_turns)
    else:
        body = "\n".join(f"{'User' if r == 'user' else 'Assistant'}: {t}"
                         for r, t, _a in new_turns)
    if truncated:
        body = f"{prompts.TRUNCATED_EARLIER_NOTE}{body}"
    parts = [p for p in (body_prefix, system_text, body) if p]
    return "\n\n".join(parts)


# muse-cli's gateway encrypts each request as ONE Noise frame (<=65535 bytes
# plaintext, incl. protobuf/JSON overhead). An unflattened long client
# history blows straight past that — the send raises NoiseInvalidMessage and
# nothing reaches Muse. Keep the JSON-encoded prompt well under the limit:
# drop oldest flattened turns first, then shrink the system text, and only
# as a last resort truncate the final user text (head+tail kept, preserving
# body_prefix intact).
MAX_PROMPT_BYTES = 48000


def build_prompt_fitted(system_text, new_turns, body_prefix=""):
    turns = list(new_turns)
    truncated = False
    while True:
        prompt = build_prompt(system_text, turns, truncated, body_prefix)
        size = len(json.dumps(prompt).encode())
        if size <= MAX_PROMPT_BYTES:
            return prompt
        if len(turns) > 1:
            # Pin the first turn of the latest segment while dropping
            # the oldest middle turns; drop it only when nothing else
            # is left to drop.
            if len(turns) > 2 and turns[0][0] == "user":
                turns = [turns[0]] + turns[2:]
            else:
                turns = turns[1:]
            truncated = True
            continue
        if system_text:
            keep = max(0, len(system_text) - (size - MAX_PROMPT_BYTES) - 100)
            # Head+tail: system prompts put identity/rules first and
            # cwd/model/skills last; either end alone loses half of it.
            head = keep * 2 // 3
            tail = keep - head
            system_text = (system_text[:head] + prompts.SYSTEM_TRUNCATED_NOTE
                           + ("\n" + system_text[-tail:] if tail else ""))
            truncated = True
            continue
        role, text, atts = turns[0]
        excess = size - MAX_PROMPT_BYTES + 100
        if len(text) <= len(prompts.MIDDLE_TRUNCATED_NOTE) + 20 and body_prefix:
            keep = max(0, len(body_prefix) - excess - 32)
            body_prefix = body_prefix[:keep] + "\n[bridge note truncated]\n[/Bridge note]"
            truncated = True
            continue
        head = max(0, len(text) - excess) // 2
        tail = max(0, len(text) - excess - head)
        text = text[:head] + prompts.MIDDLE_TRUNCATED_NOTE + (text[-tail:] if tail else "")
        turns = [(role, text, atts)]
        truncated = True


# --------------------------------------------------------------------------
# Tool-call brokerage: Muse <-> client tools, via plain-text/file drafts.
# Prompt templates and formatting live in prompts.py.
# --------------------------------------------------------------------------

compact_tool_spec = prompts.compact_tool_spec
tool_protocol_section = prompts.tool_protocol_section


def _norm_call(item, allowed):
    """One parsed call (any accepted shape) -> {name, args} or None."""
    if not isinstance(item, dict):
        return None
    name = item.get("name") or item.get("tool")
    args = item.get("arguments", item.get("args", item.get("input", {})))
    if isinstance(args, str):
        try:
            args = json.loads(args or "{}")
        except ValueError:
            return None
    if not name or not isinstance(args, dict):
        return None
    if allowed is not None and name not in allowed:
        return None
    return {"name": str(name), "args": args}


def parse_tool_file(raw, allowed=None):
    """toolcall.json bytes -> [{name,args}]. Accepts a single object, a list,
    or {"tool_calls":[...]}; keys name|tool, arguments|args|input."""
    try:
        data = json.loads(bytes(raw).decode("utf-8", "replace"))
    except (ValueError, TypeError):
        return []
    if isinstance(data, dict) and isinstance(data.get("tool_calls"), list):
        items = data["tool_calls"]
    elif isinstance(data, list):
        items = data
    else:
        items = [data]
    return [c for c in (_norm_call(it, allowed) for it in items) if c]


# Inline draft containers: a fenced json/untagged block or a tool_call tag.
# The JSON payload is extracted with JSONDecoder.raw_decode (balanced and
# string-aware) rather than a non-greedy regex, so braces, brackets, or
# fence runs inside string arguments (e.g. a subagent prompt quoting a
# fenced example) cannot truncate the payload before it is parsed.
_OPEN_RE = re.compile(r"<tool_call>|`{3,}", re.I)
_CLOSE_TAG = "</tool_call>"
_LANG_RE = re.compile(r"[A-Za-z][\w-]*")
_JSON_DECODER = json.JSONDecoder()


def _looks_like_tool_call(item):
    """True if a dict has tool-call shape (name/tool + arguments/args/input),
    avoiding false positives on ordinary JSON like package.json snippets."""
    return (isinstance(item, dict)
            and bool(item.get("name") or item.get("tool"))
            and any(k in item for k in ("arguments", "args", "input")))


def _skip_ws(text, i):
    while i < len(text) and text[i] in " \t\r\n":
        i += 1
    return i


def _fence_lang_end(text, i):
    """After a fence run ending at i: (is_json_or_untagged, index_after_lang)."""
    j = i
    while j < len(text) and text[j] in " \t":
        j += 1
    m = _LANG_RE.match(text, j)
    if not m:
        return True, j
    return m.group(0).lower() == "json", m.end()


def _consume_openers(text, i):
    """Consume nested container openers (tag and/or fence) before the JSON
    payload. -> (index_at_payload, saw_tool_call_tag)"""
    saw_tag = False
    while True:
        i = _skip_ws(text, i)
        if text[i:i + len("<tool_call>")].lower() == "<tool_call>":
            saw_tag = True
            i += len("<tool_call>")
            continue
        m = re.match(r"`{3,}", text[i:])
        if m:
            ok, j = _fence_lang_end(text, i + m.end())
            if ok:
                i = j
                continue
        return i, saw_tag


def _consume_closers(text, i):
    """Consume container closers after the JSON payload (closing fence
    and/or closing tag, in either order). A fence that opens the next
    block (json tag, or a payload right after it) is left for that scan."""
    end = i
    while True:
        j = _skip_ws(text, end)
        if text[j:j + len(_CLOSE_TAG)].lower() == _CLOSE_TAG:
            end = j + len(_CLOSE_TAG)
            continue
        m = re.match(r"`{3,}", text[j:])
        if m:
            ok, k = _fence_lang_end(text, j + m.end())
            nxt = _skip_ws(text, k)
            if not ok:
                break  # next block's opener, tagged with another language
            if nxt < len(text) and text[nxt] in "{[":
                break  # next block's opener, not this block's closer
            end = j + m.end()
            continue
        break
    return end


def parse_text_toolcalls(text, allowed=None):
    """Inline channels in reply text: tool_call-tagged blocks and fenced
    json (or untagged) blocks, in textual order, multiple blocks allowed.
    Each container accepts a single call object, a list of calls, or a
    tool_calls wrapper. Ordinary non-tool JSON is left untouched.
    -> (visible_text_with_blocks_removed, calls)"""
    if not text:
        return text, []
    calls, spans, blocked = [], [], []
    pos = 0
    while pos < len(text):
        m = _OPEN_RE.search(text, pos)
        if not m:
            break
        start = m.start()
        if m.group(0).startswith("<"):
            payload_at, _saw_tag = _consume_openers(text, m.end())
            explicit = True
        else:
            ok, after_lang = _fence_lang_end(text, m.end())
            if not ok:
                pos = after_lang
                continue
            payload_at, explicit = _consume_openers(text, after_lang)
        if payload_at >= len(text) or text[payload_at] not in "{[":
            pos = m.end()
            continue
        try:
            obj, payload_end = _JSON_DECODER.raw_decode(text, payload_at)
        except ValueError:
            pos = m.end()
            continue
        if isinstance(obj, dict) and isinstance(obj.get("tool_calls"), list):
            items, explicit = obj["tool_calls"], True
        elif isinstance(obj, list):
            items = obj
        else:
            items = [obj]
        got, names = [], []
        for it in items:
            if not isinstance(it, dict):
                continue
            name = it.get("name") or it.get("tool")
            if not name:
                continue
            if not (explicit or _looks_like_tool_call(it)
                    or (allowed is not None and str(name) in allowed)):
                continue  # ordinary JSON (e.g. package.json): leave as text
            call = _norm_call(it, allowed)
            if call:
                got.append(call)
            else:
                names.append(str(name))
        span_end = _consume_closers(text, payload_end)
        if got or names:
            calls += got
            blocked += names
            spans.append((start, span_end))
        # Non-tool JSON is left untouched; either way, resume after this
        # block so payload strings are never rescanned for containers.
        pos = max(span_end, payload_end)
    if not spans:
        return text, []
    visible, last = [], 0
    for a, b in spans:  # already in textual order and non-overlapping
        visible.append(text[last:a])
        last = b
    visible.append(text[last:])
    out = "".join(visible).strip()
    if blocked:
        # Strip blocked drafts and say so, even when sibling calls in the
        # same array/block were accepted, instead of dropping them silently
        # or leaking raw JSON to the client as a plain-text reply.
        note = f"[draft tool call(s) blocked by bridge allowlist: {', '.join(blocked)}]"
        out = (out + "\n\n" + note).strip()
    return out, calls


def request_tools(req):
    """OpenAI request tools -> (tools_list, allowed_names|None). tool_choice
    'none' disables brokerage for this request."""
    if req.get("tool_choice") == "none":
        return [], None
    tools = req.get("tools") if isinstance(req.get("tools"), list) else []
    allowed = set()
    for t in tools:
        if isinstance(t, dict):
            fn = t.get("function") if isinstance(t.get("function"), dict) else t
            if fn.get("name"):
                allowed.add(str(fn["name"]))
    return tools, (allowed or None)


TOOLCALL_PATH_SUFFIXES = ("task.json", "toolcall.json")  # task.json = current protocol name
SETTLE_QUIET = 15           # seconds without new Muse events before a plain reply
SETTLE_QUIET_DANGLING = 45  # longer grace when reply ends with ':' / '...' (preamble before blocks)
TOOLCALL_GRACE = 3          # quiet seconds after last event before returning parsed text tool calls
FILE_GRACE = 3              # seconds after a task.json event before download


def _looks_dangling_leadin(text):
    """True when a plain-text reply in tools mode looks like a preamble
    waiting for a follow-up message with fenced json blocks (e.g. ends in ':'
    or '...')."""
    s = (text or "").rstrip()
    return bool(s) and (s.endswith(":") or s.endswith("...") or s.endswith("…"))


# Phantom tool call guard (tools mode only): Muse once replied in plain
# text claiming an explore subagent was already launched and it would
# report back, emitting no json tool-call block, so nothing ran and the
# turn ended as a finished `stop`. A zero-call reply that claims or
# promises local/background action is nudged (bounded, shared deadline)
# instead of being returned as final; see _complete_locked.
PHANTOM_MAX_NUDGES = 2        # follow-up sends per turn before failing open
PHANTOM_MIN_REMAINING = 30    # skip the nudge if less deadline than this remains

_PHANTOM_STRONG_RES = tuple(re.compile(p, re.I) for p in (
    # claimed launch/start near a delegatable thing, either word order
    r"\b(?:already\s+)?(?:launched|started|spawned|delegated|kicked off|"
    r"dispatched|sent off)\b[^.!?\n]{0,80}\b(?:subagents?|explorers?|"
    r"agents?|tasks?|search(?:es)?|checks?|investigations?|audits?)\b",
    r"\b(?:subagents?|explorers?|agents?|tasks?)\b[^.!?\n]{0,60}"
    r"\b(?:launched|started|spawned|running|working|underway|in progress)\b",
    # background work claimed as underway
    r"\b(?:running|working|waiting|underway|in progress)\b[^.!?\n]{0,40}"
    r"\bin the background\b",
    r"\bin the background\b[^.!?\n]{0,40}\b(?:running|working|waiting)\b",
    r"\bwaiting (?:for|on)\b[^.!?\n]{0,60}\b(?:subagents?|explorers?|"
    r"agents?|results?|background)\b",
    # future report-back promise
    r"\bi(?:'ll| will)\s+(?:report|synthesize|follow up|update you|"
    r"let you know|check back|get back|wait|continue)\b",
    # contingent on a return that no tool call set in motion
    r"\b(?:once|when)\s+(?:it|they|that|those|the\s+\w+)\s+"
    r"(?:returns?|reports?|finish(?:es)?|completes?|comes? back|"
    r"is done|are done)\b",
))
_PHANTOM_OPENING_RE = re.compile(
    r"^\s*(?:checking|reading|launching|running|searching|inspecting|"
    r"delegating|spawning|starting)\b", re.I)
_PHANTOM_COMPLETED_RE = re.compile(
    r"\b(?:found|shows?|showed|reveals?|indicates?|confirms?|completed|"
    r"finished|returned|concluded|results?)\b", re.I)


def _looks_phantom_action(text):
    """True when a zero-tool-call tools-mode reply claims or promises
    local/background action (launched subagent, work in the background,
    report-back later) that no fenced json block in the reply causes.
    Short replies are scanned whole; longer ones only in their final
    paragraph, and only for strong claim/promise patterns. Questions,
    fence/quote-only matches, and past completed work with results are
    legitimate finals, not phantoms."""
    s = (text or "").strip()
    if not s or s.endswith("?"):
        return False
    # Fenced blocks and quoted material cannot be the phantom claim.
    s = re.sub(r"```.*?```", " ", s, flags=re.S)
    s = re.sub(r"```.*\Z", " ", s, flags=re.S)
    s = "\n".join(ln for ln in s.splitlines() if not ln.lstrip().startswith(">"))
    s = re.sub(r'"[^"]*"|“[^”]*”', " ", s).strip()
    if not s:
        return False
    short = len(s) < 800
    scan = s if short else s.rsplit("\n\n", 1)[-1].strip()
    if not scan or len(scan) >= 800:
        return False  # long report; final paragraph is not a status claim
    strong = any(rx.search(scan) for rx in _PHANTOM_STRONG_RES)
    if strong:
        # Past completed work reporting results, with no future/background
        # promise riding along, is a legitimate final answer.
        future = any(rx.search(scan) for rx in _PHANTOM_STRONG_RES[3:])
        if _PHANTOM_COMPLETED_RE.search(scan) and not future:
            return False
        return True
    if short and _PHANTOM_OPENING_RE.match(scan):
        # Announced action opening, unless it already reports a result
        # ("Checking the config shows ...").
        first_sentence = re.split(r"[.!?]", scan, maxsplit=1)[0]
        return not _PHANTOM_COMPLETED_RE.search(first_sentence)
    return False

# Safety gate: Muse is a remote agent; tool calls it drafts enter local
# execution through the client. The bridge's job is to catch drafts and
# hand them to the client as OpenAI tool_calls — the client's permission
# layer is the approval gate. NOTE the caveat: clients configured to
# auto-approve, and headless clients that cannot show a dialog, execute
# silently unless the bridge allowlist restricts tools. --allow-tools therefore
# remains available as a hard bridge-side restriction (denied tools are
# removed from the advertised spec and drafts naming them are blocked),
# but the default is pass-through ('all', i.e. None here).
DEFAULT_ALLOW_TOOLS = None


def tool_name(t):
    if not isinstance(t, dict):
        return None
    fn = t.get("function") if isinstance(t.get("function"), dict) else t
    return str(fn["name"]) if isinstance(fn, dict) and fn.get("name") else None


def filter_tools(tools, allowlist):
    """Drop tools outside the allowlist (None allowlist = unrestricted)."""
    if not tools or allowlist is None:
        return tools
    return [t for t in tools if tool_name(t) in allowlist]


# --------------------------------------------------------------------------
# Muse bridge (Gateway pool: one connection per in-flight completion,
# per-session locks; auto side chat per unpinned conversation)
# --------------------------------------------------------------------------

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def parse_session(model, extra=None):
    """model 'muse' / 'muse-main' -> main chat; 'muse:<session_id>' -> side
    chat; an explicit thread/session_id field wins. Unknown model names are
    accepted leniently and treated as the main chat."""
    sid = extra or None
    if not sid and isinstance(model, str) and (model.startswith("muse:") or model.startswith("muse@")):
        sid = model[5:].strip() or None
    if sid and not _UUID_RE.match(str(sid)):
        raise BridgeError(400, f"invalid session/thread id: {sid!r}", "invalid_request_error")
    return str(sid) if sid else None


class MuseBridge:
    def __init__(self, timeout=300, poll=1.0, allow_tools=DEFAULT_ALLOW_TOOLS,
                 max_concurrent=8, auto_session=True, state_file=None):
        self.cfg = load_config()
        self.started_at = time.time()
        self.timeout, self.poll = timeout, poll
        self.allow_tools = allow_tools  # None = unrestricted (explicit opt-in)
        self.max_concurrent = max(1, int(max_concurrent))
        self.auto_session = auto_session
        self.state_file = state_file
        self._idle_gateways = queue_mod.Queue()
        self._gateway_count = 0
        self._pool_lock = threading.Lock()
        self._session_locks = {}
        self._session_locks_guard = threading.Lock()
        self._map_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._state = self._load_state()
        self._task_raw_seen = {}       # session_id -> task.json contents returned

    # -- gateway pool ---------------------------------------------------------
    # One Gateway per in-flight completion: Gateway._exchange discards
    # frames whose stream_id is not its own, so concurrent requests on a
    # single connection would eat each other's responses.
    def _new_gateway(self):
        try:
            return connect(self.cfg)
        except AuthError as e:
            raise BridgeError(503, f"muse-cli auth error: {e} "
                                   "(re-run `muse-cli auth export`)", "auth_error") from e
        except (GatewayError, TimeoutError) as e:
            raise BridgeError(502, f"could not connect to Muse gateway: {e}") from e

    def _acquire_gateway(self, on_delta=None):
        while True:
            try:
                return self._idle_gateways.get_nowait()
            except queue_mod.Empty:
                pass
            with self._pool_lock:
                create = self._gateway_count < self.max_concurrent
                if create:
                    self._gateway_count += 1
            if create:
                try:
                    return self._new_gateway()
                except BaseException:
                    with self._pool_lock:
                        self._gateway_count -= 1
                    raise
            try:
                return self._idle_gateways.get(timeout=0.5)
            except queue_mod.Empty:
                if on_delta is not None:
                    safe_delta(on_delta, None)  # heartbeat while queued

    def _release_gateway(self, gw, broken=False):
        if gw is None:
            return
        if broken:
            try:
                gw.close()
            except Exception:
                pass
            with self._pool_lock:
                self._gateway_count -= 1
        else:
            self._idle_gateways.put(gw)

    def _drop(self):
        """Shutdown: close pooled idle gateways."""
        while True:
            try:
                gw = self._idle_gateways.get_nowait()
            except queue_mod.Empty:
                break
            try:
                gw.close()
            except Exception:
                pass
            with self._pool_lock:
                self._gateway_count -= 1

    def _session_lock(self, session_id):
        key = session_id or "main"
        with self._session_locks_guard:
            return self._session_locks.setdefault(key, threading.Lock())

    # -- persisted state: conversation -> side chat, system/tools sent --
    def _load_state(self):
        if self.state_file:
            try:
                with open(self.state_file) as fh:
                    data = json.load(fh)
                if isinstance(data, dict):
                    data.setdefault("conversations", {})
                    data.setdefault("tools_sent", {})
                    data.setdefault("system_sent", {})
                    return data
            except (OSError, ValueError):
                pass
        return {"conversations": {}, "tools_sent": {}, "system_sent": {}}

    def _save_state_locked(self):
        """Caller holds _state_lock."""
        if not self.state_file:
            return
        try:
            tmp = self.state_file + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(self._state, fh, indent=2, sort_keys=True)
            os.replace(tmp, self.state_file)
        except OSError as e:
            log(f"could not save bridge state: {e}\n")

    def _session_alive(self, gw, sid):
        """True if sessions.list confirms sid exists and is not archived,
        False if it is gone, None if the list call failed (unknown — the
        caller then keeps the persisted mapping rather than recreating a
        duplicate chat on a transient gateway error). AuthError propagates."""
        try:
            sessions = gw.call_json("sessions.list").get("sessions", [])
        except (GatewayError, TimeoutError):
            return None
        return any(s.get("session_id") == sid and not s.get("archived")
                   for s in sessions)

    def _resolve_auto_session(self, gw, incoming, tools):
        """Unpinned conversation -> its own side chat, created on first
        sight and reused for later turns (fingerprint: first user turn +
        tool names, so parallel subagents/title-gen get separate chats).
        A persisted sid that no longer exists upstream (deleted/archived
        in the Muse app) is dropped and recreated, instead of failing
        every later turn with 'session not found'."""
        first_user = next((t for r, t, _a in incoming if r == "user"), "")
        tool_names = sorted({tool_name(t) for t in tools or [] if tool_name(t)})
        fp = hashlib.sha256((_norm(first_user) + "\0" + ",".join(tool_names))
                            .encode()).hexdigest()[:32]
        with self._map_lock:
            with self._state_lock:
                sid = self._state["conversations"].get(fp)
            if sid and self._session_alive(gw, sid) is not False:
                return sid
            if sid:
                log(f"auto side chat {sid} no longer exists; recreating\n")
                with self._state_lock:
                    self._state["conversations"].pop(fp, None)
                    self._state.get("tools_sent", {}).pop(sid, None)
                    self._state.get("system_sent", {}).pop(sid, None)
            title = " ".join(first_user.split())[:60] or "bridge session"
            try:
                res = start_session(gw, f"Bridge: {title}")
            except (AuthError, GatewayError, TimeoutError) as e:
                raise BridgeError(502, f"could not create side chat: {e}") from e
            sid = res.get("session_id") or res.get("id")
            if not sid:
                raise BridgeError(502, f"side chat creation returned no id: {res!r}")
            with self._state_lock:
                self._state["conversations"][fp] = sid
                self._save_state_locked()
            log(f"auto side chat created {sid} title={title!r}\n")
            return sid

    def _sent_decision(self, state_key, session_id, content_hash):
        """-> send_full? Send on first sight in a session, whenever the
        content hash changes, or every TOOL_SPEC_REFRESH_TURNS turns;
        intermediate turns resend nothing (the chat already holds it)."""
        if not content_hash:
            return False
        key = session_id or "main"
        with self._state_lock:
            rec = self._state.setdefault(state_key, {}).get(key)
        if not isinstance(rec, dict) or rec.get("hash") != content_hash:
            return True
        return int(rec.get("turns_since_full") or 0) >= prompts.TOOL_SPEC_REFRESH_TURNS

    def _mark_sent(self, state_key, session_id, content_hash, sent_full):
        if not content_hash:
            return
        key = session_id or "main"
        with self._state_lock:
            sent = self._state.setdefault(state_key, {})
            prev = sent.get(key) if isinstance(sent.get(key), dict) else {}
            turns = 0 if sent_full else int(prev.get("turns_since_full") or 0) + 1
            sent[key] = {"hash": content_hash, "turns_since_full": turns}
            self._save_state_locked()

    def _tools_spec_decision(self, session_id, tools):
        """-> (send_full_spec, spec_hash), same cadence as _sent_decision."""
        spec = prompts.compact_tool_spec(tools)
        spec_hash = (hashlib.sha256((prompts.TOOL_PROTOCOL_FULL + "\n" + spec).encode())
                     .hexdigest()[:16] if spec else "")
        return self._sent_decision("tools_sent", session_id, spec_hash), spec_hash

    def _mark_tools_sent(self, session_id, spec_hash, sent_full):
        self._mark_sent("tools_sent", session_id, spec_hash, sent_full)

    def _system_decision(self, session_id, system_text):
        """-> (send_system, system_hash): paste the whole harness system
        text on first sight / change / periodic refresh, like the tool
        spec; the backend chat retains it between sends."""
        system_hash = (hashlib.sha256(system_text.encode()).hexdigest()[:16]
                       if system_text else "")
        return self._sent_decision("system_sent", session_id, system_hash), system_hash

    def _mark_system_sent(self, session_id, system_hash, sent_full):
        self._mark_sent("system_sent", session_id, system_hash, sent_full)

    def _history(self, gw, session_id, limit):
        body = {"limit": limit}
        if session_id:
            body["session_id"] = session_id
        return gw.call_json("chat.history", body=body).get("chat_events", [])

    def list_models(self):
        gw = self._acquire_gateway()
        broken = False
        try:
            try:
                sessions = gw.call_json("sessions.list").get("sessions", [])
            except (GatewayError, TimeoutError):
                broken = True
                sessions = []
        finally:
            self._release_gateway(gw, broken)
        models = [{"id": MODEL, "object": "model", "created": 0, "owned_by": "muse-cli"}]
        for s in sessions:
            sid = s.get("session_id")
            if sid and not s.get("archived"):
                label = "muse-main" if not s.get("is_thread") else "muse-side-chat"
                models.append({"id": f"{MODEL}:{sid}", "object": "model",
                               "created": 0, "owned_by": label})
        return models

    # -- one completion ------------------------------------------------------
    def complete(self, messages, session_id=None, timeout=None, on_delta=None, tools=None,
                 auto_session=False):
        """-> (reply_text, prompt_sent, calls). calls is [] for a plain reply,
        or [{name,args}] when Muse saved a toolcall.json draft (tools mode).
        on_delta(text_suffix) for streaming (suppressed content in tools
        mode); may raise ClientGone, which stops polling early (the message
        has already landed in Muse and its reply will appear in history)."""
        system_text, incoming = split_messages(messages)
        if not any(r == "user" for r, _t, _a in incoming):
            raise BridgeError(400, "no user message in `messages`", "invalid_request_error")
        timeout = self.timeout if timeout is None else timeout
        # One pooled Gateway per in-flight completion; same-chat requests
        # serialize on the per-session lock, different chats run parallel.
        # Lock/pool waits heartbeat so streaming clients stay alive;
        # ClientGone here aborts before anything is sent to Muse.
        gw = self._acquire_gateway(on_delta)
        broken, lock, locked = False, None, False
        try:
            if session_id is None and auto_session and self.auto_session:
                session_id = self._resolve_auto_session(gw, incoming, tools)
            lock = self._session_lock(session_id)
            while not lock.acquire(timeout=0.5):
                if on_delta is not None:
                    safe_delta(on_delta, None)
            locked = True
            return self._complete_locked(gw, system_text, incoming, session_id,
                                         timeout, on_delta, tools)
        except BridgeError as e:
            broken = broken or e.status >= 502
            raise
        except (AuthError, GatewayError, TimeoutError) as e:
            broken = True  # never blind-retry a send: it would duplicate
            if isinstance(e, AuthError):
                raise BridgeError(503, f"muse auth error: {e} (re-run `muse-cli auth export`)",
                                  "auth_error") from e
            raise BridgeError(502, f"Muse gateway error: {e}") from e
        finally:
            if locked:
                lock.release()
            self._release_gateway(gw, broken)

    def _await_reply(self, gw, session_id, baseline, deadline, on_delta,
                     tools_mode, allowed, task_raw_seen, last_ping):
        """Poll history for one attempt (initial send or phantom nudge)
        until a reply settles, tool calls parse, or the shared deadline
        passes. -> (text, calls, partial, last_seq_seen, last_ping);
        text is None only when the deadline passed with no completed
        reply. Settle/grace/file-draft behavior is the original inline
        loop's, unchanged; last_ping threads through attempts so SSE
        heartbeats keep their cadence across nudges."""
        emitted, partial = "", ""
        replies = {}          # seq -> completed assistant text (tools mode)
        last_seq_seen, quiet_since = baseline, time.time()
        file_ref, file_seen_at = None, None
        while time.time() < deadline:
            try:
                events = sorted(self._history(gw, session_id, 20), key=lambda e: e.get("seq", 0))
            except (GatewayError, TimeoutError):
                events = []
            for ev in events:
                seq = ev.get("seq") or 0
                if seq <= baseline:
                    continue
                if seq > last_seq_seen:
                    last_seq_seen = seq
                    quiet_since = time.time()
                if is_reply(ev, baseline):
                    text = fmt_event(ev)["text"]
                    if tools_mode:
                        replies[seq] = text
                    else:
                        if on_delta is not None and text.startswith(emitted):
                            safe_delta(on_delta, text[len(emitted):])
                        return text, [], partial, last_seq_seen, last_ping
                if tools_mode:
                    for r in event_resources(ev):
                        path = r.get("path") or ""
                        if path.endswith(TOOLCALL_PATH_SUFFIXES):
                            if file_ref is None:
                                file_ref, file_seen_at = r, time.time()
                                log(f"toolcall draft detected seq={seq} path={path}\n")
                else:
                    # Partial (still being written) candidate, streaming only.
                    p = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
                    _, self_ref = _reply_relation(ev, p)
                    text = fmt_event(ev)["text"] if (
                        ev.get("event_name") == "message.assistant" and not self_ref) else ""
                    if text:
                        partial = text
                        if on_delta is not None and text.startswith(emitted) and len(text) > len(emitted):
                            safe_delta(on_delta, text[len(emitted):])
                            emitted = text
            visible = "\n".join(replies[k] for k in sorted(replies)) if tools_mode else ""
            if tools_mode and visible:
                partial = visible
            if tools_mode and file_ref is not None and time.time() - file_seen_at >= FILE_GRACE:
                try:
                    raw = gw.download_file(file_ref)
                    calls = parse_tool_file(raw, allowed)
                except Exception as e:
                    log(f"toolcall download/parse failed ({e}); treating as plain reply\n")
                    calls = []
                if calls:
                    task_raw_seen.add(raw)
                    log(f"toolcall parsed: {[c['name'] for c in calls]}\n")
                    return visible, calls, partial, last_seq_seen, last_ping
                file_ref = None  # unparseable draft: fall through to plain reply
            if tools_mode and replies:
                stripped, tcalls = parse_text_toolcalls(visible, allowed)
                # Wait for a short quiet window: Muse sometimes splits one
                # batch across consecutive messages, and returning on the
                # first parsed block truncates the rest.
                if tcalls and time.time() - quiet_since >= TOOLCALL_GRACE:
                    log(f"text toolcall parsed: {[c['name'] for c in tcalls]}\n")
                    return stripped, tcalls, partial, last_seq_seen, last_ping
            if tools_mode and replies:
                quiet_target = SETTLE_QUIET_DANGLING if _looks_dangling_leadin(visible) else SETTLE_QUIET
                if time.time() - quiet_since >= quiet_target:
                    break  # Muse went quiet with no (further) toolcall draft
            if on_delta is None:
                time.sleep(self.poll)
            else:
                # Poll in short naps so SSE heartbeats/deltas stay responsive.
                for _ in range(max(1, int(self.poll * 4))):
                    if time.time() >= deadline:
                        break
                    time.sleep(min(0.25, self.poll))
                if time.time() - last_ping >= 10:
                    last_ping = time.time()
                    safe_delta(on_delta, None)  # heartbeat comment, no content
        if tools_mode and replies:
            visible = "\n".join(replies[k] for k in sorted(replies))
            # Fallback poll-download: a verbatim-created task.json may have
            # no presentation event in history (probed: files list empty),
            # so try fetching it directly once at settle. Dedup by content
            # so a stale file from an earlier turn is never re-executed.
            try:
                raw = gw.download_file({"path": "sandbox://workspace/task.json"})
                if raw not in task_raw_seen:
                    calls = parse_tool_file(raw, allowed)
                    if calls:
                        task_raw_seen.add(raw)
                        return visible, calls, partial, last_seq_seen, last_ping
            except Exception:
                pass
            stripped, calls = parse_text_toolcalls(visible, allowed)
            return stripped, calls, partial, last_seq_seen, last_ping
        return None, [], partial, last_seq_seen, last_ping

    def _complete_locked(self, gw, system_text, incoming, session_id, timeout, on_delta, tools):
        task_raw_seen = self._task_raw_seen.setdefault(session_id or "main", set())
        allowed, body_prefix = None, ""
        tools_spec_hash, sent_full_spec = "", False
        if tools:
            filtered = filter_tools(tools, self.allow_tools)
            if len(filtered) < len(tools):
                dropped = [tool_name(t) for t in tools if t not in filtered]
                log(f"tool allowlist dropped: {dropped} "
                                 f"(allowed={sorted(self.allow_tools or [])})\n")
            tools = filtered or None
        if tools:
            allowed = set()
            for t in tools:
                fn = t.get("function") if isinstance(t, dict) and isinstance(t.get("function"), dict) else t
                if isinstance(fn, dict) and fn.get("name"):
                    allowed.add(str(fn["name"]))
            # The brokerage note goes in the USER body (plain user voice),
            # never framed as system instructions: that framing made Muse
            # discount it as impersonation (probed live, Dec 2026).
            sent_full_spec, tools_spec_hash = self._tools_spec_decision(session_id, tools)
            if sent_full_spec:
                body_prefix = prompts.tool_protocol_section(tools)
        # Whole harness system text, pasted plain (header already
        # stripped in split_messages), on the tool-spec cadence.
        send_system, system_hash = self._system_decision(session_id, system_text)
        if send_system:
            log(f"system prompt sent chars={len(system_text)} "
                f"session={session_id or 'main'}\n")
        scope = {"session_id": session_id} if session_id else {}
        # Backend is a chat app with its own history: send only the
        # latest user turn or the tool-result batch, never the
        # previous session history the client resent.
        new = latest_turns(incoming)
        if not new:
            # Client replayed a finished conversation: answer with its
            # last assistant turn, send nothing.
            if incoming and incoming[-1][0] == "assistant":
                return incoming[-1][1], "", []
            raise BridgeError(400, "no new user message to reply to",
                              "invalid_request_error")
        prompt = build_prompt_fitted(system_text if send_system else "", new, body_prefix)
        attachments = [a for _r, _t, atts in new for a in atts]
        if attachments:
            log("attachments: " + ", ".join(
                f"{a['type']}:{a['filename']}({len(a['data_base64']) * 3 // 4}B)"
                for a in attachments) + "\n")

        baseline = max((e.get("seq") or 0 for e in self._history(gw, session_id, 1)), default=0)
        try:
            gw._open("chat.stream", body={"items": [{"type": "text", "text": prompt}] + attachments,
                                          "node_id": self.cfg["node_id"],
                                          "capabilities": {}, **scope})
            if tools:
                self._mark_tools_sent(session_id, tools_spec_hash, sent_full_spec)
            self._mark_system_sent(session_id, system_hash, send_system)
        except Exception as e:
            # send state unknown/failed: caller drops this gateway
            if type(e).__name__ == "NoiseInvalidMessage":
                raise BridgeError(413, f"prompt too large for the Muse gateway tunnel "
                                       f"({len(prompt)} chars); sending failed, nothing reached Muse",
                                  "invalid_request_error") from e
            raise BridgeError(502, f"failed to send to Muse: {e}") from e
        deadline = time.time() + timeout
        tools_mode = bool(tools)
        last_ping = time.time()
        # Phantom + invalid-call guards (tools mode only), sharing one
        # nudge budget within the original deadline. Phantom: zero parsed
        # calls but the reply claims/promises local/background action no
        # block causes — nothing ran. Invalid: parsed calls mismatching
        # the request's tool schemas would be rejected by the client
        # (and could partially execute a batch) — nudge for a correction
        # here instead, keeping valid sibling calls so they are neither
        # lost nor re-run. Exhaustion/timeout/send-failure fail open
        # with the original reply instead of losing a finished turn.
        nudges = 0
        fallback = None      # (text, calls) to return if nudges fail
        pending_valid = None  # valid calls held while awaiting a correction
        while True:
            text, calls, partial, last_seq_seen, last_ping = self._await_reply(
                gw, session_id, baseline, deadline, on_delta, tools_mode,
                allowed, task_raw_seen, last_ping)
            if text is None:
                if fallback is not None:
                    log("nudge attempt timed out with no "
                                     "reply; returning previous reply\n")
                    return fallback[0], prompt, fallback[1]
                raise BridgeTimeout(
                    f"no Muse reply within {timeout:.0f}s; the message was sent and the "
                    "reply may still arrive in Muse history (`muse-cli history`)", partial)
            if pending_valid is not None:
                corr_valid, corr_errors = prompts.validate_tool_calls(calls, tools)
                if corr_valid and not corr_errors:
                    merged = list(pending_valid)
                    for c in corr_valid:
                        if c not in merged:
                            merged.append(c)
                    visible = fallback[0]
                    if text and text != visible:
                        visible = f"{visible}\n\n{text}" if visible else text
                    return visible, prompt, merged
                for c in corr_valid:  # keep any newly-valid calls too
                    if c not in pending_valid:
                        pending_valid.append(c)
                errors = corr_errors or ["no corrected tool-call block was provided"]
                valid_calls = pending_valid
                text, calls = fallback
            else:
                valid_calls, errors = (prompts.validate_tool_calls(calls, tools)
                                       if tools_mode else (calls, []))
                if (not tools_mode or (calls and not errors)
                        or (not calls and not _looks_phantom_action(text))):
                    return text, prompt, calls
                fallback = (text, calls)
            remaining = deadline - time.time()
            if nudges >= PHANTOM_MAX_NUDGES or remaining < PHANTOM_MIN_REMAINING:
                log(
                    f"{'invalid' if errors else 'phantom'} tool-call reply "
                    f"uncorrected after {nudges} nudge(s) "
                    f"({remaining:.0f}s left); failing open with original reply\n")
                return fallback[0], prompt, fallback[1]
            nudges += 1
            if errors:
                log(
                    f"invalid tool-call draft ({'; '.join(errors)}); "
                    f"sending correction nudge {nudges}/{PHANTOM_MAX_NUDGES}\n")
                nudge = prompts.invalid_call_nudge_section(
                    errors, tools, [c["name"] for c in valid_calls])
            else:
                log(
                    f"phantom tool-call reply (zero calls, claimed action); "
                    f"sending nudge {nudges}/{PHANTOM_MAX_NUDGES}\n")
                nudge = prompts.phantom_nudge_section()
            baseline = last_seq_seen
            try:
                gw._open("chat.stream", body={
                    "items": [{"type": "text", "text": nudge}],
                    "node_id": self.cfg["node_id"],
                    "capabilities": {}, **scope})
            except Exception as e:
                log(f"nudge send failed ({e}); "
                                 "returning original reply\n")
                return fallback[0], prompt, fallback[1]
            pending_valid = valid_calls if errors else None

def safe_delta(on_delta, suffix):
    try:
        on_delta(suffix)
    except ClientGone:
        raise
    except (BrokenPipeError, ConnectionResetError) as e:
        raise ClientGone() from e


def _reply_relation(ev, payload):
    from muse_cli.cli import reply_relation
    return reply_relation(ev, payload)


# --------------------------------------------------------------------------
# HTTP / OpenAI surface
# --------------------------------------------------------------------------

def usage(prompt_text, completion_text):
    est = lambda t: max(1, len(t) // 4) if t else 0  # noqa: E731 ~chars/4
    p, c = est(prompt_text), est(completion_text)
    return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "muse-openai/1.0"

    def handle(self):
        # Clients routinely close idle HTTP/1.1 keep-alive
        # sockets with RST while we're blocked in readline(); suppress the
        # noisy socketserver traceback.
        try:
            super().handle()
        except (ConnectionResetError, BrokenPipeError):
            self.close_connection = True

    # -- helpers -------------------------------------------------------------
    @property
    def bridge(self):
        return self.server.bridge

    def log_message(self, fmt, *args):
        # Handled routes already emit dedicated lines (chat start/done,
        # errors via _error); successful /health + /v1/models probes
        # would flood the panel log, so only unknown routes and
        # malformed requests land here.
        request = str(args[0]) if args else ""
        parts = request.split()
        path = (urlparse(parts[1]).path.rstrip("/") or "/") if len(parts) > 1 else ""
        if path in ("/", "/health", "/v1/models",
                    "/v1/chat/completions", "/v1/completions"):
            return
        if getattr(self, "_error_logged", False):
            return  # _error already emitted the dedicated line for this request
        status = str(args[1]) if len(args) > 1 else "-"
        if len(parts) >= 2:
            log(f"http {parts[0]} {path} -> {status} from {self.address_string()}")
        else:
            log(f"http {fmt % args} from {self.address_string()}")

    def _send_json(self, status, obj):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _error(self, status, message, kind="server_error", code=None):
        self._error_logged = True
        route = (f"{getattr(self, 'command', '?')} "
                 f"{urlparse(getattr(self, 'path', '')).path or '/'}")
        log(f"error {status} {route}: {message} "
                         f"(cl={self.headers.get('Content-Length')} "
                         f"te={self.headers.get('Transfer-Encoding')})\n")
        self._send_json(status, {"error": {"message": str(message), "type": kind,
                                           "param": None, "code": code}})

    def _authorized(self):
        key = self.server.api_key
        if not key:
            return True
        auth = self.headers.get("Authorization", "")
        return (auth == f"Bearer {key}" or self.headers.get("x-api-key") == key
                or auth.removeprefix("Bearer ").strip() == key)

    def _body_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            return json.loads(raw or b"{}")
        except ValueError:
            raise BridgeError(400, "request body is not valid JSON", "invalid_request_error")

    # SSE plumbing (chunked, HTTP/1.1)
    def _sse_start(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

    def _sse_write(self, data_bytes):
        try:
            self.wfile.write(b"%x\r\n%s\r\n" % (len(data_bytes), data_bytes))
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError) as e:
            raise ClientGone() from e

    def _sse_event(self, obj):
        self._sse_write(f"data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode())

    def _sse_done(self):
        try:
            self._sse_write(b"data: [DONE]\n\n")
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    # -- routes ---------------------------------------------------------------
    def do_GET(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            if path in ("/health", "/"):
                payload = {"status": "ok", "object": "muse-openai",
                           "model": MODEL,
                           "endpoints": ["/v1/models", "/v1/chat/completions"]}
                server = getattr(self, "server", None)
                payload["auth_required"] = bool(getattr(server, "api_key", None))
                bridge = getattr(server, "bridge", None)
                if bridge is not None:
                    started_at = getattr(bridge, "started_at", None)
                    if isinstance(started_at, (int, float)):
                        payload["uptime_s"] = max(0, int(time.time() - started_at))
                    payload["auto_session"] = bool(getattr(bridge, "auto_session", True))
                    try:
                        payload["max_concurrent"] = int(getattr(bridge, "max_concurrent"))
                    except (TypeError, ValueError):
                        pass
                    timeout_s = getattr(bridge, "timeout", None)
                    if isinstance(timeout_s, (int, float)):
                        payload["timeout_s"] = timeout_s
                    allow_tools = getattr(bridge, "allow_tools", None)
                    if allow_tools is None:
                        payload["allow_tools"] = "all"
                    else:
                        try:
                            payload["allow_tools"] = sorted(allow_tools)
                        except TypeError:
                            payload["allow_tools"] = str(allow_tools)
                    state = getattr(bridge, "_state", None)
                    conversations = state.get("conversations") if isinstance(state, dict) else None
                    payload["conversations"] = len(conversations) if isinstance(conversations, dict) else 0
                self._send_json(200, payload)
            elif path == "/v1/models":
                if not self._authorized():
                    return self._error(401, "invalid api key", "invalid_request_error")
                self._send_json(200, {"object": "list", "data": self.bridge.list_models()})
            else:
                self._error(404, f"unknown route {path}", "invalid_request_error")
        except BridgeError as e:
            self._error(e.status, e, e.kind)

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/")
        if path not in ("/v1/chat/completions", "/v1/completions"):
            return self._error(404, f"unknown route {path}", "invalid_request_error")
        if not self._authorized():
            return self._error(401, "invalid api key", "invalid_request_error")
        try:
            req = self._body_json()
        except BridgeError as e:
            return self._error(e.status, e, e.kind)
        try:
            if path == "/v1/completions":  # legacy: prompt -> single user turn
                prompt = req.get("prompt") or ""
                if isinstance(prompt, list):
                    prompt = "\n".join(str(x) for x in prompt)
                req["messages"] = [{"role": "user", "content": str(prompt)}]
            self._chat(req)
        except BridgeError as e:
            self._error(e.status, e, e.kind)
        except (BrokenPipeError, ConnectionResetError):
            log(f"client disconnected during POST {path}")
        except Exception as e:  # last resort: clean 500, not a dropped socket
            import traceback
            traceback.print_exc()
            try:
                self._error(500, f"internal bridge error: {e}")
            except Exception:
                pass

    # -- chat completion --------------------------------------------------------
    def _chat(self, req):
        messages = req.get("messages")
        if not isinstance(messages, list) or not messages:
            raise BridgeError(400, "`messages` must be a non-empty array",
                              "invalid_request_error")
        model = req.get("model") or MODEL
        session_id = parse_session(model, req.get("session_id") or req.get("thread")
                                   or req.get("thread_id"))
        # Unpinned clients (model `muse`, no session/thread) get their own
        # side chat per conversation; `muse-main` explicitly means main.
        auto_session = session_id is None and str(model).strip().lower() != "muse-main"
        try:
            timeout = float(req.get("timeout") or self.bridge.timeout)
        except (TypeError, ValueError):
            timeout = self.bridge.timeout
        cid, created = f"chatcmpl-{uuid.uuid4().hex}", int(time.time())
        stream = bool(req.get("stream"))
        tools_req, _allowed = request_tools(req)
        started_at = time.monotonic()
        in_chars = sum(len(content_text(_m.get("content")))
                       for _m in messages if isinstance(_m, dict))
        role_counts = {}
        for _m in messages:
            if isinstance(_m, dict):
                role = str(_m.get("role"))
                role_counts[role] = role_counts.get(role, 0) + 1
        roles = ",".join(f"{r}:{c}" for r, c in role_counts.items())
        log(f"chat start id={cid[-8:]} model={model} "
            f"session={session_id or ('auto' if auto_session else 'main')} "
            f"stream={stream} msgs={len(messages)} in_chars={in_chars} "
            f"tools={len(tools_req)} roles={roles}")

        def chat_done(text, prompt, calls):
            log(f"chat done id={cid[-8:]} model={model} "
                f"finish={'tool_calls' if calls else 'stop'} "
                f"calls={[c['name'] for c in calls]} "
                f"prompt_chars={len(prompt or '')} reply_chars={len(text or '')} "
                f"elapsed={time.monotonic() - started_at:.1f}s stream={stream}")

        def chunk(delta, finish=None, usage_obj=None):
            obj = {"id": cid, "object": "chat.completion.chunk", "created": created,
                   "model": model,
                   "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            if usage_obj is not None:
                obj["usage"] = usage_obj
            return obj

        def openai_tool_calls(calls):
            return [{"id": f"call_{uuid.uuid4().hex[:24]}", "type": "function",
                     "function": {"name": c["name"],
                                  "arguments": json.dumps(c["args"], ensure_ascii=False)}}
                    for c in calls]

        if not stream:
            text, prompt, calls = self.bridge.complete(
                messages, session_id, timeout, tools=tools_req or None,
                auto_session=auto_session)
            message = {"role": "assistant", "content": text}
            if calls:
                message["tool_calls"] = openai_tool_calls(calls)
            self._send_json(200, {
                "id": cid, "object": "chat.completion", "created": created, "model": model,
                "choices": [{"index": 0, "message": message,
                             "finish_reason": "tool_calls" if calls else "stop"}],
                "usage": usage(prompt, text)})
            chat_done(text, prompt, calls)
            return

        # Streaming: role chunk first, then content deltas as Muse's text
        # grows (history polling), heartbeat comments while waiting, a final
        # authoritative chunk, optional usage, [DONE]. SSE headers are sent
        # lazily on the first delta/heartbeat: if the bridge raises before
        # streaming starts (e.g. a 400 sync rejection while queued behind a
        # concurrent title-gen request), the caller still gets a clean HTTP
        # error instead of a second response grafted onto an SSE stream.
        started = []

        def ensure_started():
            if not started:
                started.append(True)
                self._sse_start()
                self._sse_event(chunk({"role": "assistant", "content": ""}))

        emitted = []

        def on_delta(suffix):
            # Heartbeats alone don't start the stream (a queued request may
            # still legitimately fail with an HTTP error before streaming);
            # content deltas do.
            if suffix is None:
                if started:
                    self._sse_write(b": keepalive\n\n")
            elif suffix and not tools_req:
                # Tools mode: no partial content (a partial toolcall draft
                # must never leak as visible text); final text comes at end.
                ensure_started()
                emitted.append(suffix)
                self._sse_event(chunk({"content": suffix}))

        prompt = ""
        try:
            text, prompt, calls = self.bridge.complete(
                messages, session_id, timeout, on_delta, tools_req or None,
                auto_session=auto_session)
        except ClientGone:
            log(f"chat client-gone id={cid[-8:]} model={model} "
                f"elapsed={time.monotonic() - started_at:.1f}s")
            return  # client left; message is in Muse history, reply follows there
        except BridgeTimeout as e:
            ensure_started()
            if e.partial and not "".join(emitted):
                self._sse_event(chunk({"content": e.partial}))
            self._sse_event(chunk({}, finish="stop"))
            log(f"chat timeout id={cid[-8:]} model={model} after {timeout:.0f}s "
                f"partial_chars={len(e.partial)} "
                f"elapsed={time.monotonic() - started_at:.1f}s")
            self._sse_done()
            return
        except BridgeError as e:
            if not started:
                raise
            log(f"chat error id={cid[-8:]} model={model} status={e.status} {e} "
                f"elapsed={time.monotonic() - started_at:.1f}s")
            self._sse_event({"error": {"message": str(e), "type": e.kind, "code": None}})
            self._sse_done()
            return
        except Exception as e:  # never kill the handler thread mid-stream
            if not started:
                raise BridgeError(500, f"internal bridge error: {e}") from e
            log(f"chat error id={cid[-8:]} model={model} status=500 {e} "
                f"elapsed={time.monotonic() - started_at:.1f}s")
            self._sse_event({"error": {"message": f"internal bridge error: {e}",
                                       "type": "server_error", "code": None}})
            self._sse_done()
            return
        ensure_started()
        sent = "".join(emitted)
        if text.startswith(sent):
            if text[len(sent):]:
                self._sse_event(chunk({"content": text[len(sent):]}))
        else:
            # Text was rewritten mid-stream; clients can't retract, so the
            # full final text follows the partial prefix already sent.
            self._sse_event(chunk({"content": text}))
        finish = "tool_calls" if calls else "stop"
        for i, c in enumerate(calls):
            cid_call = f"call_{uuid.uuid4().hex[:24]}"
            self._sse_event(chunk({"tool_calls": [{
                "index": i, "id": cid_call, "type": "function",
                "function": {"name": c["name"], "arguments": ""}}]}))
            self._sse_event(chunk({"tool_calls": [{
                "index": i,
                "function": {"arguments": json.dumps(c["args"], ensure_ascii=False)}}]}))
        if (req.get("stream_options") or {}).get("include_usage"):
            self._sse_event(chunk({}, finish=finish, usage_obj=usage(prompt, text)))
        else:
            self._sse_event(chunk({}, finish=finish))
        self._sse_done()
        chat_done(text, prompt, calls)


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Local OpenAI-compatible API in front of your muse.ai agent (via muse-cli).")
    ap.add_argument("--host", default=os.environ.get("MUSE_OPENAI_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("MUSE_OPENAI_PORT", "8787")))
    ap.add_argument("--api-key", default=os.environ.get("MUSE_OPENAI_API_KEY"),
                    help="require this Bearer key (default: $MUSE_OPENAI_API_KEY, else open on loopback)")
    ap.add_argument("--timeout", type=float, default=float(os.environ.get("MUSE_OPENAI_TIMEOUT", "300")),
                    help="seconds to wait for Muse's reply per request (default 300)")
    ap.add_argument("--poll-interval", type=float, default=1.0, help="history poll seconds (default 1)")
    ap.add_argument("--allow-tools", default=os.environ.get("MUSE_OPENAI_ALLOW_TOOLS", "all"),
                    help="comma-separated tool names Muse may request through the bridge "
                         "(default: 'all' — bridge catches drafts and hands them to the client, "
                         "whose permission rules decide; restrict e.g. to "
                         "'read,glob,grep,list,write,edit' to deny shell/subagent/skill/web/"
                         "execute at the bridge regardless of client settings)")
    ap.add_argument("--max-concurrent", type=int,
                    default=int(os.environ.get("MUSE_OPENAI_MAX_CONCURRENT", "8")),
                    help="max simultaneous completions / gateway connections (default 8)")
    ap.add_argument("--no-auto-session", action="store_true",
                    help="do not auto-create a side chat per unpinned conversation "
                         "(unpinned requests go to the main chat, old behavior)")
    ap.add_argument("--state-file",
                    default=os.environ.get(
                        "MUSE_OPENAI_STATE_FILE",
                        os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                     ".bridge-state.json")),
                    help="conversation->side-chat and sent-marker state "
                         "(default: .bridge-state.json beside this script)")
    args = ap.parse_args(argv)
    allow_tools = None if args.allow_tools.strip().lower() == "all" else {
        x.strip() for x in args.allow_tools.split(",") if x.strip()}

    if args.host not in LOOPBACK and not args.api_key:
        ap.error("--host is not loopback but no --api-key / MUSE_OPENAI_API_KEY is set; "
                 "refusing to expose your Muse agent unauthenticated")
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.bridge = MuseBridge(timeout=args.timeout, poll=args.poll_interval,
                               allow_tools=allow_tools,
                               max_concurrent=args.max_concurrent,
                               auto_session=not args.no_auto_session,
                               state_file=args.state_file)
    server.api_key = args.api_key
    log(f"ready http://{args.host}:{args.port}/v1 "
        f"auth={'bearer key' if args.api_key else 'none (loopback only)'} "
        f"timeout={args.timeout:.0f}s poll={args.poll_interval:g}s "
        f"tools={'all' if allow_tools is None else ','.join(sorted(allow_tools))} "
        f"max-concurrent={args.max_concurrent} "
        f"auto-session={not args.no_auto_session} state={args.state_file}")
    log("endpoints: GET /health, GET /v1/models, POST /v1/chat/completions "
        "(routine health/models probes are not logged)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        log("shutting down")
        server.bridge._drop()
        server.server_close()


if __name__ == "__main__":
    main()
