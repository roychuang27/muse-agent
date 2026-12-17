"""Bridge core: one delta turn (validation, retry, nudge loop)."""
import queue as queue_mod
import re
import threading
import time
import uuid

from . import muse_api  # noqa: F401  (puts muse-cli on sys.path)
from muse_cli.cli import load_config, start_session
from muse_cli.gateway import AuthError, GatewayError

from .agents_md import load_agents_blocks
from .common import PROTOCOL, _sha, safe_delta, usage
from .delta import parse_delta
from .errors import BridgeError, BridgeTimeout
from .fitting import build_prompt_fitted
from .gateway_pool import GatewayPoolMixin
from .log import log
from .prompt_text import (BRIDGE_NOTE_START, PREREQUISITE_PROMPT,
                          phantom_nudge_section)
from .reply import ReplyMixin
from .reply_rules import PHANTOM_MAX_NUDGES, PHANTOM_MIN_REMAINING, _looks_phantom_action
from .sessions import SessionStoreMixin
from .tool_spec import tool_protocol_section
from .tool_validate import invalid_call_nudge_section, validate_tool_calls
from .tools import DEFAULT_ALLOW_TOOLS, normalize_tools, tools_hash


class MuseBridge(GatewayPoolMixin, SessionStoreMixin, ReplyMixin):
    def __init__(self, timeout=300, poll=1.0, allow_tools=DEFAULT_ALLOW_TOOLS,
                 max_concurrent=8, state_file=None, cfg=None,
                 gateway_factory=None, start_session_fn=None):
        self.cfg = cfg if cfg is not None else load_config()
        self.started_at = time.time()
        self.timeout, self.poll = timeout, poll
        self.allow_tools = allow_tools
        self.max_concurrent = max(1, int(max_concurrent))
        self.state_file = state_file
        self._gateway_factory = gateway_factory
        self._start_session = start_session_fn or start_session
        self._idle_gateways = queue_mod.Queue()
        self._gateway_count = 0
        self._pool_lock = threading.Lock()
        self._session_locks = {}
        self._session_locks_guard = threading.Lock()
        self._state_lock = threading.Lock()
        self._state = self._load_state()
        self._task_raw_seen = {}

    @staticmethod
    def validate_request(req):
        if not isinstance(req, dict):
            raise BridgeError(400, "request body must be a JSON object", "invalid_request")
        if req.get("protocol") != PROTOCOL:
            raise BridgeError(400, f"unsupported protocol {req.get('protocol')!r}; "
                                   f"expected {PROTOCOL}", "invalid_request")
        kind = str(req.get("kind") or "primary").lower()
        if kind not in ("primary", "generate"):
            raise BridgeError(400, f"unsupported kind {kind!r}", "invalid_request")
        session_id = req.get("session_id")
        if kind == "primary" and not (isinstance(session_id, str) and session_id.strip()):
            raise BridgeError(400, "primary turns need a non-empty `session_id`",
                              "invalid_request")
        system = req.get("system")
        if system is not None and not isinstance(system, str):
            raise BridgeError(400, "`system` must be a string or null", "invalid_request")
        harness_raw = str(req.get("harness") or "opencode").strip().lower()
        harness = harness_raw if re.fullmatch(r"[a-z0-9_-]{1,32}", harness_raw) else "opencode"
        return kind, (session_id.strip() if isinstance(session_id, str) else None), harness

    def complete_turn(self, req, on_delta=None, timeout=None):
        """Run one delta turn. on_delta(suffix|None): text suffixes in
        non-tools mode, None heartbeats. -> result dict with text,
        calls [{name,args}], side_chat_id, revision, prompt,
        finish_reason, usage. Never blind-retries a send."""
        kind, session_id, harness = self.validate_request(req)
        body, attachments, first_user = parse_delta(req.get("delta"))
        tools = normalize_tools(req.get("tools"), self.allow_tools)
        if req.get("tools") and tools is not None and not tools:
            log("tool allowlist dropped every requested tool")
        # Forwarded verbatim: live A/B showed Muse accepts the raw harness
        # prompt, [System Instructions] header included.
        system_text = str(req.get("system") or "").strip()
        cwd = req.get("cwd") if isinstance(req.get("cwd"), str) else ""
        reset = bool(req.get("reset"))
        agent = str(req.get("agent") or "")
        timeout = self.timeout if timeout is None else timeout
        lock_key = session_id if kind == "primary" else f"generate:{uuid.uuid4().hex}"
        for attempt in range(3):
            gw = self._acquire_gateway(on_delta)
            broken, lock, locked, retry = False, None, False, False
            try:
                lock = self._session_lock(lock_key)
                while not lock.acquire(timeout=0.5):
                    if on_delta is not None:
                        safe_delta(on_delta, None)
                locked = True
                return self._turn_locked(gw, kind, session_id, reset, agent,
                                         system_text, cwd, tools, body,
                                         attachments, first_user, timeout,
                                         on_delta, harness=harness)
            except BridgeError as e:
                broken = broken or e.status >= 502 or e.retryable
                if e.retryable and attempt < 2:
                    log("gateway connection lost before send landed; "
                        f"retrying on fresh gateway "
                        f"(attempt {attempt + 2}/3): {e}")
                    retry = True
                else:
                    raise
            except (AuthError, GatewayError, TimeoutError) as e:
                broken = True
                if isinstance(e, AuthError):
                    raise BridgeError(503, f"muse auth error: {e} "
                                           "(re-run `muse-cli auth export`)",
                                      "auth_error") from e
                raise BridgeError(502, f"Muse gateway error: {e}",
                                  "gateway_error") from e
            except Exception:
                # Raw transport errors (e.g. WS_SEND connection reset
                # from a path that does not wrap them in BridgeError)
                # must not return the dead gateway to the idle pool:
                # pooled poisoned connections then fail every later
                # turn until the process restarts (2026-12-17).
                broken = True
                raise
            finally:
                if locked:
                    lock.release()
                self._release_gateway(gw, broken)
                if broken:
                    # A connection reset kills every pooled gateway, not
                    # just this one; drain idle ones so later turns do
                    # not each fail once on a dead connection.
                    self._drop()
            if retry:
                time.sleep(0.5 * (attempt + 1))

    def _turn_locked(self, gw, kind, session_id, reset, agent, system_text,
                     cwd, tools, body, attachments, first_user, timeout, on_delta,
                     harness="opencode"):
        side_chat_id, rec = self._resolve_session(
            gw, session_id, kind, reset, first_user, agent, harness=harness)
        stored_system_hash = (rec or {}).get("system_hash") or ""
        stored_tools_hash = (rec or {}).get("tools_hash") or ""
        stored_agents_hash = (rec or {}).get("agents_hash") or ""
        # Post-turn audit trail: dispatch failures that exhausted in-turn
        # correction last turn, injected once here (cleared after send).
        pending_feedback = []
        if kind == "primary" and rec:
            raw_fb = rec.get("pending_feedback")
            if isinstance(raw_fb, list):
                pending_feedback = [str(x) for x in raw_fb if x][:6]
        feedback_segment = ""
        if pending_feedback:
            feedback_segment = (
                f"{BRIDGE_NOTE_START}Historical auto-feedback: on your "
                "previous turn these dispatch(es) failed and nothing ran "
                "for them:\n"
                + "\n".join(f"- {e}" for e in pending_feedback)
                + "\nDo not retry them unless still relevant to the "
                  "current request.\n[/Bridge note]")
        # System: send on first sight / hash change; identical resend drops.
        # Primary sessions get the standing prerequisite prepended; the
        # hash covers the effective text, so prerequisite wording
        # changes resend the segment once.
        effective_system = (
            PREREQUISITE_PROMPT + "\n\n" + system_text
            if system_text and kind == "primary" else system_text)
        sys_hash = _sha(effective_system)
        send_system = bool(system_text) and sys_hash != stored_system_hash
        # AGENTS.md: injected ahead of the system prompt on first sight /
        # content change (primary sessions only; tracked separately so a
        # changed AGENTS.md resends even when the system text is unchanged).
        agents_text, agents_files = (
            load_agents_blocks(cwd) if kind == "primary" and harness != "pi" else ("", 0))
        agents_hash = _sha(agents_text)
        send_agents = bool(agents_text) and agents_hash != stored_agents_hash
        system_segment = "\n\n".join(p for p in (
            feedback_segment,
            agents_text if send_agents else "",
            effective_system if send_system else "") if p)
        # Tools: None = not resent (mode persists if spec already sent,
        # schemas unknown so no validation, but the offered names persist
        # so blocked dispatches still bounce); [] = tools mode off.
        if tools is None:
            tools_mode = bool(stored_tools_hash)
            stored_names = (rec or {}).get("tool_names")
            allowed = ({str(n) for n in stored_names}
                       if isinstance(stored_names, list) and stored_names else None)
            prefix, new_tools_hash = "", stored_tools_hash
            effective_tools = []
        elif tools:
            tools_mode = True
            allowed = {t["name"] for t in tools}
            new_tools_hash = tools_hash(tools)
            prefix = (tool_protocol_section(tools)
                      if new_tools_hash != stored_tools_hash else "")
            effective_tools = tools
        else:
            tools_mode, allowed, prefix = False, None, ""
            new_tools_hash, effective_tools = "", []
        if send_agents:
            log(f"AGENTS.md injected files={agents_files} chars={len(agents_text)} "
                f"session={session_id or kind}")
        if send_system:
            log(f"system prompt sent chars={len(effective_system)} session={session_id or kind}")
        if prefix:
            log(f"tool spec sent tools={len(effective_tools)} session={session_id or kind}")
        prompt = build_prompt_fitted(prefix, system_segment, body)
        if attachments:
            log("attachments: " + ", ".join(
                f"{a['type']}:{a['filename']}({len(a['data_base64']) * 3 // 4}B)"
                for a in attachments))
        try:
            baseline = max((e.get("seq") or 0
                            for e in self._history(gw, side_chat_id, 1)),
                           default=0)
        except (GatewayError, TimeoutError) as e:
            raise BridgeError(502, f"Muse gateway error: {e}",
                              "gateway_error", retryable=True) from e
        scope = {"session_id": side_chat_id}
        try:
            gw._open("chat.stream", body={
                "items": [{"type": "text", "text": prompt}] + attachments,
                "node_id": self.cfg["node_id"], "capabilities": {}, **scope})
        except Exception as e:
            if type(e).__name__ == "NoiseInvalidMessage":
                raise BridgeError(413, f"prompt too large for the Muse gateway "
                                       f"tunnel ({len(prompt)} chars); nothing "
                                       "reached Muse", "invalid_request") from e
            lost = any(sig in str(e) for sig in (
                "WS_SEND", "Connection reset", "Broken pipe",
                "connection closed", "Connection closed"))
            raise BridgeError(502, f"failed to send to Muse: {e}",
                              "gateway_error", retryable=lost) from e
        # Send landed: record what this room now holds, even if the
        # reply later times out (a retry must not resend system/spec).
        if kind == "primary":
            fields = {"tools_hash": new_tools_hash}
            if tools is not None:
                fields["tool_names"] = sorted(allowed) if allowed else []
            if system_text:
                fields["system_hash"] = sys_hash
            if send_agents:
                fields["agents_hash"] = agents_hash
            if pending_feedback:
                fields["pending_feedback"] = []
                log(f"dispatch feedback delivered to agent session={session_id}")
            self._update_record(session_id, **fields)
        deadline = time.time() + timeout
        task_raw_seen = self._task_raw_seen.setdefault(side_chat_id, set())
        last_ping = time.time()
        nudges, fallback, pending_valid = 0, None, None
        while True:
            text, calls, partial, last_seq, last_ping, syntax_errors = self._await_reply(
                gw, side_chat_id, baseline, deadline, on_delta, tools_mode,
                allowed, task_raw_seen, last_ping)
            if text is None:
                if fallback is not None:
                    log("nudge attempt timed out; returning previous reply")
                    self._queue_feedback(session_id, errors if errors else [
                        "dispatch: previous reply claimed local or background "
                        "action but contained no dispatch block; nothing ran"])
                    return self._result(fallback[0], fallback[1], prompt,
                                        side_chat_id, kind, session_id)
                raise BridgeTimeout(
                    f"no Muse reply within {timeout:.0f}s; the message was sent "
                    "and the reply may still arrive in Muse history", partial)
            if pending_valid is not None:
                corr_valid, corr_schema_errors = validate_tool_calls(
                    calls, effective_tools)
                corr_errors = list(syntax_errors) + list(corr_schema_errors)
                if corr_valid and not corr_errors:
                    merged = list(pending_valid)
                    for c in corr_valid:
                        if c not in merged:
                            merged.append(c)
                    visible = fallback[0]
                    if text and text != visible:
                        visible = f"{visible}\n\n{text}" if visible else text
                    return self._result(visible, merged, prompt,
                                        side_chat_id, kind, session_id)
                if not calls and not corr_errors:
                    # Plain-text correction: the agent decided no (further)
                    # command is needed. Accept as the final answer; held
                    # valid blocks still run.
                    visible = fallback[0]
                    if text and text != visible:
                        visible = f"{visible}\n\n{text}" if visible else text
                    return self._result(visible, list(pending_valid), prompt,
                                        side_chat_id, kind, session_id)
                for c in corr_valid:
                    if c not in pending_valid:
                        pending_valid.append(c)
                errors = corr_errors or ["no corrected tool-call block was provided"]
                valid_calls = pending_valid
                text, calls = fallback
            else:
                valid_calls, schema_errors = (validate_tool_calls(calls, effective_tools)
                                              if tools_mode and effective_tools else (calls, []))
                errors = (list(syntax_errors) + list(schema_errors)) if tools_mode else []
                if not tools_mode or (not errors and (calls or not _looks_phantom_action(text))):
                    return self._result(text, calls, prompt,
                                        side_chat_id, kind, session_id)
                fallback = (text, calls)
            remaining = deadline - time.time()
            if nudges >= PHANTOM_MAX_NUDGES or remaining < PHANTOM_MIN_REMAINING:
                log(f"{'invalid' if errors else 'phantom'} tool-call reply "
                    f"uncorrected after {nudges} nudge(s); failing open")
                self._queue_feedback(session_id, errors if errors else [
                    "dispatch: previous reply claimed local or background "
                    "action but contained no dispatch block; nothing ran"])
                return self._result(fallback[0], fallback[1], prompt,
                                    side_chat_id, kind, session_id)
            nudges += 1
            if errors:
                log(f"invalid tool-call draft ({'; '.join(errors)}); "
                    f"correction nudge {nudges}/{PHANTOM_MAX_NUDGES}")
                nudge = invalid_call_nudge_section(
                    errors, effective_tools, [c["name"] for c in valid_calls],
                    attempt=nudges)
            else:
                log(f"phantom tool-call reply; nudge {nudges}/{PHANTOM_MAX_NUDGES}")
                nudge = phantom_nudge_section(attempt=nudges)
            baseline = last_seq
            try:
                gw._open("chat.stream", body={
                    "items": [{"type": "text", "text": nudge}],
                    "node_id": self.cfg["node_id"], "capabilities": {}, **scope})
            except Exception as e:
                log(f"nudge send failed ({e}); returning original reply")
                self._queue_feedback(session_id, errors if errors else [
                    "dispatch: previous reply claimed local or background "
                    "action but contained no dispatch block; nothing ran"])
                return self._result(fallback[0], fallback[1], prompt,
                                    side_chat_id, kind, session_id)
            pending_valid = valid_calls if errors else None

    def _queue_feedback(self, session_id, messages):
        """Queue dispatch-failure reasons for one-shot injection at the
        start of the session's next turn. In-turn nudges are the
        correction channel; this is only the audit trail after fail-open.
        No-ops for unbound (generate) sessions with no record."""
        if not session_id:
            return
        items = [str(m) for m in messages if m][:6]
        if items:
            self._update_record(session_id, pending_feedback=items)
            log(f"dispatch feedback queued for next turn session={session_id}: "
                f"{'; '.join(items)[:200]}")

    def _result(self, text, calls, prompt, side_chat_id, kind, session_id):
        revision = 0
        if kind == "primary":
            with self._state_lock:
                rec = self._state["sessions"].get(session_id) or {}
                revision = int(rec.get("revision") or 0) + 1
            self._update_record(session_id, revision=revision)
        return {
            "text": text or "",
            "calls": calls or [],
            "prompt": prompt,
            "side_chat_id": side_chat_id,
            "revision": revision,
            "finish_reason": "tool-calls" if calls else "stop",
            "usage": usage(prompt, text or ""),
        }
