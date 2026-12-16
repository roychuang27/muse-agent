"""Reply polling over the side-chat history. A trailing `message_end`
dispatch marks the round finished and returns at once; the quiet-settle
timings in reply_rules are only the fallback for replies without one."""
import time

from . import muse_api  # noqa: F401  (puts muse-cli on sys.path)
from muse_cli.cli import event_resources, fmt_event, is_reply
from muse_cli.gateway import GatewayError

from .common import safe_delta
from .log import log
from .reply_rules import FILE_GRACE, SETTLE_QUIET, SETTLE_QUIET_DANGLING, TOOLCALL_GRACE, TOOLCALL_PATH_SUFFIXES, _looks_dangling_leadin, _reply_relation
from .toolcall_parse import parse_reply_drafts
from .tools import parse_tool_file


class ReplyMixin:
    def _history(self, gw, session_id, limit):
        body = {"limit": limit}
        if session_id:
            body["session_id"] = session_id
        return gw.call_json("chat.history", body=body).get("chat_events", [])

    def _await_reply(self, gw, side_chat_id, baseline, deadline, on_delta,
                     tools_mode, allowed, task_raw_seen, last_ping):
        """Poll history for one attempt until reply settles / calls parse
        / deadline. -> (text|None, calls, partial, last_seq, last_ping,
        syntax_errors). Tools mode withholds partial text; non-tools
        streams deltas."""
        emitted, partial = "", ""
        replies = {}
        last_seq_seen, quiet_since = baseline, time.time()
        file_ref, file_seen_at = None, None
        while time.time() < deadline:
            try:
                events = sorted(self._history(gw, side_chat_id, 20),
                                key=lambda e: e.get("seq", 0))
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
                        return text, [], partial, last_seq_seen, last_ping, []
                if tools_mode:
                    for r in event_resources(ev):
                        path = r.get("path") or ""
                        if path.endswith(TOOLCALL_PATH_SUFFIXES) and file_ref is None:
                            file_ref, file_seen_at = r, time.time()
                            log(f"toolcall draft detected seq={seq} path={path}")
                else:
                    p = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
                    _, self_ref = _reply_relation(ev, p)
                    text = fmt_event(ev)["text"] if (
                        ev.get("event_name") == "message.assistant" and not self_ref) else ""
                    if text:
                        partial = text
                        if on_delta is not None and text.startswith(emitted) \
                                and len(text) > len(emitted):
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
                    log(f"toolcall download/parse failed ({e}); treating as plain reply")
                    calls = []
                if calls:
                    task_raw_seen.add(raw)
                    log(f"toolcall parsed: {[c['name'] for c in calls]}")
                    return visible, calls, partial, last_seq_seen, last_ping, []
                file_ref = None
            if tools_mode and replies:
                stripped, tcalls, serr, message_end = parse_reply_drafts(visible, allowed)
                if message_end and file_ref is None:
                    # Explicit end-of-round marker: no settle wait, so a
                    # slow follow-up bubble cannot be cut off by the
                    # fallback threshold and a finished round is not
                    # held for it either. A pending legacy file draft
                    # still gets its grace first (handled above).
                    log(f"message_end received; round complete "
                        f"calls={[c['name'] for c in tcalls]}")
                    return stripped, tcalls, partial, last_seq_seen, last_ping, serr
                if tcalls and time.time() - quiet_since >= TOOLCALL_GRACE:
                    log(f"text toolcall parsed: {[c['name'] for c in tcalls]}")
                    return stripped, tcalls, partial, last_seq_seen, last_ping, serr
                quiet_target = (SETTLE_QUIET_DANGLING if _looks_dangling_leadin(visible)
                                else SETTLE_QUIET)
                if time.time() - quiet_since >= quiet_target:
                    break
            if on_delta is None:
                time.sleep(self.poll)
            else:
                for _ in range(max(1, int(self.poll * 4))):
                    if time.time() >= deadline:
                        break
                    time.sleep(min(0.25, self.poll))
                if time.time() - last_ping >= 10:
                    last_ping = time.time()
                    safe_delta(on_delta, None)
        if tools_mode and replies:
            visible = "\n".join(replies[k] for k in sorted(replies))
            try:
                raw = gw.download_file({"path": "sandbox://workspace/task.json"})
                if raw not in task_raw_seen:
                    calls = parse_tool_file(raw, allowed)
                    if calls:
                        task_raw_seen.add(raw)
                        return visible, calls, partial, last_seq_seen, last_ping, []
            except Exception:
                pass
            stripped, calls, serr, _message_end = parse_reply_drafts(visible, allowed)
            return stripped, calls, partial, last_seq_seen, last_ping, serr
        return None, [], partial, last_seq_seen, last_ping, []
