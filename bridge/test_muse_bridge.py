#!/usr/bin/env python3
"""Unit + simulated-gateway + optional live tests for the delta bridge.

Run offline:
    ~/.local/share/uv/tools/muse-cli/bin/python -m unittest -v test_muse_bridge.py

Live E2E (creates a throwaway side chat via the real gateway):
    MUSE_BRIDGE_LIVE_TEST=1 ~/.local/share/uv/tools/muse-cli/bin/python -m unittest -v test_muse_bridge.py
"""
import base64
import http.client
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

import muse_bridge as m
from bridge_pkg import reply, tool_spec, tool_validate, turn

TOOLS = [
    {"name": "read", "description": "Read a file",
     "inputSchema": {"type": "object",
                     "properties": {"path": {"type": "string"},
                                    "offset": {"type": "integer"}},
                     "required": ["path"]}},
    {"name": "shell", "description": "Run a command",
     "inputSchema": {"type": "object",
                     "properties": {"command": {"type": "string"}},
                     "required": ["command"]}},
]
PNG_B64 = base64.b64encode(b"fake-png-bytes").decode()


def user_delta(text):
    return [{"role": "user", "parts": [{"type": "text", "text": text}]}]


def turn_req(session="ses_1", text="hello", system="[System Instructions]\nRules.",
             tools=None, kind="primary", reset=False, delta=None, cwd=None):
    req = {"protocol": 1, "session_id": session, "kind": kind,
           "agent": "build", "system": system,
           "tools": TOOLS if tools is None else tools,
           "delta": user_delta(text) if delta is None else delta,
           "reset": reset}
    if cwd is not None:
        req["cwd"] = cwd
    return req


class FakeGateway:
    """In-memory muse-cli gateway: sessions, per-chat events, queued replies."""

    def __init__(self, replies=()):
        self.replies = list(replies)
        self.sent = []          # {session_id, text, items}
        self.sessions = {}      # sid -> {session_id, archived, title}
        self.events = {}        # sid -> [events]
        self._seq = 0
        self._counter = 0

    def start_session(self, gw, title):
        self._counter += 1
        sid = f"side-{self._counter}"
        self.sessions[sid] = {"session_id": sid, "archived": False, "title": title}
        self.events[sid] = []
        return {"session_id": sid}

    def _open(self, method, body=None):
        assert method == "chat.stream"
        sid = body["session_id"]
        text = body["items"][0]["text"]
        self.sent.append({"session_id": sid, "text": text, "items": body["items"]})
        self._seq += 1
        self.events.setdefault(sid, []).append(
            {"seq": self._seq, "event_name": "message.user",
             "payload": {"text": text}})
        reply = self.replies.pop(0) if self.replies else "ok"
        self._seq += 1
        self.events[sid].append(
            {"seq": self._seq, "event_name": "message.assistant",
             "payload": {"text": reply, "status": "completed"}})

    def call_json(self, method, body=None):
        if method == "sessions.list":
            return {"sessions": list(self.sessions.values())}
        if method == "chat.history":
            return {"chat_events": list(self.events.get((body or {}).get("session_id"), []))}
        raise AssertionError(method)

    def download_file(self, ref):
        raise FileNotFoundError()

    def close(self):
        pass


def fake_fmt(ev):
    return {"text": (ev.get("payload") or {}).get("text", "")}


def fake_is_reply(ev, baseline):
    return ev.get("seq", 0) > baseline and ev.get("event_name") == "message.assistant"


class BridgeTestCase(unittest.TestCase):
    def make_bridge(self, replies=(), state_file=None, allow_tools=None):
        fake = FakeGateway(replies)
        bridge = m.MuseBridge(timeout=5, poll=0.01, allow_tools=allow_tools,
                              state_file=state_file, cfg={"node_id": "test"},
                              gateway_factory=lambda: fake,
                              start_session_fn=fake.start_session)
        return bridge, fake

    def run_turn(self, bridge, req, on_delta=None, settle=0.05, grace=0.02):
        with mock.patch.object(reply, "SETTLE_QUIET", settle), \
             mock.patch.object(reply, "SETTLE_QUIET_DANGLING", settle), \
             mock.patch.object(reply, "TOOLCALL_GRACE", grace), \
             mock.patch.object(reply, "FILE_GRACE", 0.02), \
             mock.patch.object(turn, "PHANTOM_MIN_REMAINING", 0), \
             mock.patch.object(reply, "fmt_event", side_effect=fake_fmt), \
             mock.patch.object(reply, "is_reply", side_effect=fake_is_reply), \
             mock.patch.object(reply, "event_resources", return_value=[]):
            return bridge.complete_turn(req, on_delta=on_delta)


class TestGatewayReconnect(BridgeTestCase):
    def make_flaky_bridge(self, fail_times, error):
        class FlakyGateway(FakeGateway):
            def __init__(self):
                super().__init__(["recovered"])
                self.failures_left = fail_times
                self.open_calls = 0
            def _open(self, method, body=None):
                self.open_calls += 1
                if self.failures_left > 0:
                    self.failures_left -= 1
                    raise RuntimeError(error)
                return super()._open(method, body=body)
        fake = FlakyGateway()
        created = []
        def factory():
            created.append(1)
            return fake
        bridge = m.MuseBridge(timeout=5, poll=0.01, cfg={"node_id": "test"},
                              gateway_factory=factory,
                              start_session_fn=fake.start_session)
        return bridge, fake, created

    def test_send_reset_retries_on_fresh_gateway(self):
        bridge, fake, created = self.make_flaky_bridge(
            1, "Failed to WS_SEND, curl: (55) Send failure: "
               "Connection reset by peer")
        result = self.run_turn(bridge, turn_req())
        self.assertEqual(result["text"], "recovered")
        self.assertEqual(len(fake.sent), 1)  # prompt sent exactly once
        self.assertGreaterEqual(len(created), 2)  # fresh gateway acquired

    def test_raw_transport_error_evicts_gateway_from_pool(self):
        # 2026-12-17: WS_SEND resets raised outside the wrapped send
        # path propagated raw (status=500), broken stayed False, and
        # the dead gateway returned to the idle pool, failing every
        # later turn until the bridge process restarted.
        class DeadGateway(FakeGateway):
            def __init__(self):
                super().__init__([])
                self.closed = False
            def call_json(self, method, body=None):
                raise RuntimeError(
                    "Failed to WS_SEND, curl: (43) Send failure: "
                    "Connection reset by peer")
            def close(self):
                self.closed = True
        dead = DeadGateway()
        good = FakeGateway(["recovered"])
        created = []
        def factory():
            created.append(1)
            return dead if len(created) == 1 else good
        bridge = m.MuseBridge(timeout=5, poll=0.01, cfg={"node_id": "test"},
                              gateway_factory=factory,
                              start_session_fn=good.start_session)
        with self.assertRaises(RuntimeError):
            self.run_turn(bridge, turn_req())
        self.assertTrue(dead.closed)          # evicted, not pooled
        self.assertEqual(bridge._idle_gateways.qsize(), 0)
        result = self.run_turn(bridge, turn_req())
        self.assertEqual(result["text"], "recovered")
        self.assertEqual(len(created), 2)     # fresh gateway, no restart

    def test_non_connection_send_error_not_retried(self):
        bridge, fake, created = self.make_flaky_bridge(99, "boom")
        with self.assertRaises(m.BridgeError):
            self.run_turn(bridge, turn_req())
        self.assertEqual(fake.open_calls, 1)


class TestPromptBuilding(BridgeTestCase):
    def test_system_prompt_forwarded_verbatim(self):
        bridge, fake = self.make_bridge(["ok"])
        self.run_turn(bridge, turn_req(system="[System Instructions]\nRules.\n\nTool paragraph."))
        self.assertIn("[System Instructions]\nRules.\n\nTool paragraph.", fake.sent[0]["text"])

    def test_load_agents_blocks(self):
        with tempfile.TemporaryDirectory() as td:
            home = m.Path(td) / "home"
            (home / ".config" / "opencode").mkdir(parents=True)
            (home / ".config" / "opencode" / "AGENTS.md").write_text("GLOBAL RULES")
            proj = home / "proj"
            (proj / "sub").mkdir(parents=True)
            (proj / "AGENTS.md").write_text("PROJ RULES")
            (proj / "sub" / "AGENTS.md").write_text("SUB RULES")
            text, count = m.load_agents_blocks(str(proj / "sub"), home=home)
            self.assertEqual(count, 3)
            self.assertLess(text.index("GLOBAL RULES"), text.index("PROJ RULES"))
            self.assertLess(text.index("PROJ RULES"), text.index("SUB RULES"))
            self.assertIn("Local instructions from AGENTS.md (", text)
            # No cwd: only the global config file.
            text2, count2 = m.load_agents_blocks(None, home=home)
            self.assertEqual((count2, "GLOBAL RULES" in text2), (1, True))

    def test_parse_delta_user_files_and_url(self):
        body, atts, first = m.parse_delta([{"role": "user", "parts": [
            {"type": "text", "text": "look at this"},
            {"type": "file", "mediaType": "image/png", "filename": "x.png",
             "dataBase64": PNG_B64},
            {"type": "file", "mediaType": "application/pdf",
             "url": "https://example.com/a.pdf"},
        ]}])
        self.assertTrue(first.startswith("look at this"))
        self.assertIn("[image:image/png x.png]", body)
        self.assertIn("https://example.com/a.pdf", body)
        self.assertEqual(len(atts), 1)
        self.assertEqual(atts[0]["type"], "image")
        self.assertEqual(atts[0]["data_base64"], PNG_B64)

    def test_parse_delta_tool_result_wrapping_and_files(self):
        body, atts, _ = m.parse_delta([{"role": "tool", "results": [
            {"toolCallId": "c1", "toolName": "read", "target": "/tmp/x.py",
             "output": "line1\n```\ninner fence", "isError": False,
             "files": [{"mediaType": "image/png", "filename": "shot.png",
                        "dataBase64": PNG_B64}]},
            {"toolCallId": "c2", "toolName": "shell", "target": "ls",
             "output": "boom", "isError": True,
             "files": [{"mediaType": "image/png", "url": "https://e/x.png"}]},
        ]}])
        self.assertIn("my machine responded to `read` (`/tmp/x.py`) with", body)
        self.assertIn("````output", body)  # fence grows past inner ```
        self.assertIn("[image:image/png shot.png]", body)
        self.assertIn("[tool error]\nboom", body)
        self.assertIn("https://e/x.png", body)
        self.assertEqual(len(atts), 1)
        self.assertEqual(atts[0]["filename"], "shot.png")

    def test_parse_delta_rejects_bad_input(self):
        for bad in ([], "x", [{"role": "assistant", "parts": []}],
                    [{"role": "user", "parts": [
                        {"type": "file", "mediaType": "image/png",
                         "dataBase64": "!!!not-base64!!!"}]}]):
            with self.assertRaises(m.BridgeError):
                m.parse_delta(bad)

    def test_prompt_order_and_fitting(self):
        prompt = m.build_prompt("PREFIX", "SYSTEM", "BODY")
        self.assertEqual(prompt, "PREFIX\n\nSYSTEM\n\nBODY")
        fitted = m.build_prompt_fitted("P" * 5000, "S" * 40000, "B" * 40000)
        self.assertLessEqual(len(json.dumps(fitted).encode()), m.MAX_PROMPT_BYTES)

    def test_normalize_tools_allowlist_and_hash(self):
        flat = m.normalize_tools(TOOLS, {"read"})
        self.assertEqual([t["name"] for t in flat], ["read"])
        self.assertIsNone(m.normalize_tools(None))
        self.assertEqual(m.normalize_tools([]), [])
        self.assertEqual(m.tools_hash([]), "")
        changed = [dict(TOOLS[0], description="Read a file differently")]
        self.assertNotEqual(m.tools_hash(TOOLS), m.tools_hash(changed))
        spec = tool_spec.compact_tool_spec(TOOLS)
        self.assertIn("- read(path: string, offset?: integer)", spec)


class TestToolCallParsing(unittest.TestCase):
    def test_parse_multiple_and_ordinary_json(self):
        text = ("Checking both.\n"
                '```json\n{"name":"read","arguments":{"path":"/a"}}\n```\n'
                '```json\n[{"name":"shell","arguments":{"command":"ls"}}]\n```')
        visible, calls = m.parse_text_toolcalls(text, {"read", "shell"})
        self.assertEqual([c["name"] for c in calls], ["read", "shell"])
        self.assertIn("Checking both.", visible)
        visible, calls = m.parse_text_toolcalls(
            '```json\n{"name": "pkg", "version": "1"}\n```', {"read"})
        self.assertEqual(calls, [])
        self.assertIn("pkg", visible)

    def test_blocked_allowlist_draft_noted(self):
        visible, calls = m.parse_text_toolcalls(
            '```json\n{"name":"shell","arguments":{"command":"rm"}}\n```', {"read"})
        self.assertEqual(calls, [])
        self.assertIn("blocked by bridge allowlist: shell", visible)

    def test_validate_flat_tools(self):
        valid, errors = tool_validate.validate_tool_calls(
            [{"name": "read", "args": {"offset": "x"}}], TOOLS)
        self.assertEqual(valid, [])
        self.assertIn("missing required argument 'path'", errors[0])
        self.assertIn("must be integer", errors[0])
        valid, errors = tool_validate.validate_tool_calls(
            [{"name": "read", "args": {"path": "/a"}}], TOOLS)
        self.assertEqual(len(valid), 1)
        self.assertEqual(errors, [])

    def test_parse_model_slipped_json(self):
        A = {"read", "shell", "grep", "edit"}
        cases = [
            # trailing comma
            ('```json\n{"name":"read","arguments":{"path":"/a",},}\n```',
             [("read", {"path": "/a"})]),
            # // comment + jsonc fence
            ('```jsonc\n{\n// read it\n"name":"read","arguments":{"path":"/a"}}\n```',
             [("read", {"path": "/a"})]),
            # literal newline/tab inside string values (multiline shell)
            ('```json\n{"name":"shell","arguments":{"command":"ls\necho a\tb"}}\n```',
             [("shell", {"command": "ls\necho a\tb"})]),
            # unescaped regex backslashes
            ('```json\n{"name":"grep","arguments":{"pattern":"\\d+\\s"}}\n```',
             [("grep", {"pattern": "\\d+\\s"})]),
            # single-quoted pythonic dict
            ("```json\n{'name':'read','arguments':{'path':'/a'}}\n```",
             [("read", {"path": "/a"})]),
            # flat args (no arguments wrapper)
            ('```json\n{"name":"read","path":"/a"}\n```',
             [("read", {"path": "/a"})]),
            # params alias
            ('```json\n{"name":"read","params":{"path":"/a"}}\n```',
             [("read", {"path": "/a"})]),
            # arguments as a string carrying a trailing comma
            ('```json\n{"name":"shell","arguments":"{\\"command\\":\\"ls\\",}"}\n```',
             [("shell", {"command": "ls"})]),
            # two objects concatenated in one fence
            ('```json\n{"name":"read","arguments":{"path":"/a"}}\n'
             '{"name":"shell","arguments":{"command":"ls"}}\n```',
             [("read", {"path": "/a"}), ("shell", {"command": "ls"})]),
            # OpenAI nested function shape
            ('```json\n{"function":{"name":"read","arguments":{"path":"/a"}}}\n```',
             [("read", {"path": "/a"})]),
            # case-insensitive name resolves to the canonical tool
            ('```json\n{"name":"Read","arguments":{"path":"/a"}}\n```',
             [("read", {"path": "/a"})]),
            # tilde fence
            ('~~~json\n{"name":"read","arguments":{"path":"/a"}}\n~~~',
             [("read", {"path": "/a"})]),
            # <tool_call> tag with a name attribute, no inner name
            ('<tool_call name="read">{"arguments":{"path":"/a"}}</tool_call>',
             [("read", {"path": "/a"})]),
            # BOM before the payload
            ('```json\n﻿{"name":"read","arguments":{"path":"/a"}}\n```',
             [("read", {"path": "/a"})]),
            # fence info-string junk before same-line payload's newline
            ('```json tool\n{"name":"read","arguments":{"path":"/a"}}\n```',
             [("read", {"path": "/a"})]),
            # bare JSON (no fence) naming an allowed tool with arguments
            ('{"name":"read","arguments":{"path":"/a"}}',
             [("read", {"path": "/a"})]),
            # python literals
            ('```json\n{"name":"read","arguments":{"path":"/a","offset":None}}\n```',
             [("read", {"path": "/a", "offset": None})]),
        ]
        for text, expected in cases:
            with self.subTest(text=text[:40]):
                _vis, calls = m.parse_text_toolcalls(text, A)
                self.assertEqual([(c["name"], c["args"]) for c in calls],
                                 expected)

    def test_parse_truncated_stays_closed_and_ordinary_untouched(self):
        A = {"read", "shell"}
        # Truncated payload (missing close brace) is never auto-closed.
        vis, calls = m.parse_text_toolcalls(
            '```json\n{"name":"read","arguments":{"path":"/a"}\n```', A)
        self.assertEqual(calls, [])
        self.assertIn('"path"', vis)
        # Ordinary bare JSON without an arguments key is not a draft.
        vis, calls = m.parse_text_toolcalls('{"name": "read", "path": "/a"}', A)
        self.assertEqual(calls, [])
        self.assertIn("/a", vis)

    def test_malformed_args_noted_not_blocked(self):
        vis, calls = m.parse_text_toolcalls(
            '```json\n{"name":"shell","arguments":["ls"]}\n```', {"shell"})
        self.assertEqual(calls, [])
        self.assertIn("could not be parsed: shell", vis)
        self.assertNotIn("blocked by bridge allowlist", vis)

    def test_validate_coerces_lossless_types(self):
        valid, errors = tool_validate.validate_tool_calls(
            [{"name": "read", "args": {"path": "/a", "offset": "10"}}], TOOLS)
        self.assertEqual(errors, [])
        self.assertEqual(valid[0]["args"]["offset"], 10)


class TestProtocolV2(unittest.TestCase):
    D = "<<<DISPATCH>>>"
    E = "<<<END>>>"
    A = {"read", "shell", "grep", "edit", "write"}

    def parse(self, text):
        return m.parse_text_toolcalls_detailed(text, self.A)

    def test_bound_and_inline_forms(self):
        _vis, calls, errs = self.parse(
            f'{self.D}\nname: shell\ncommand: <<<\nls -la\necho \\d done\n>>>\n{self.E}')
        self.assertEqual(errs, [])
        # verbatim: the regex backslash needs no escaping in v2
        self.assertEqual(calls, [{"name": "shell",
                                  "args": {"command": "ls -la\necho \\d done"}}])
        _vis, calls, errs = self.parse(
            f'{self.D}\nname: read\npath: /tmp/a.py\n{self.E}')
        self.assertEqual((calls, errs),
                         ([{"name": "read", "args": {"path": "/tmp/a.py"}}], []))

    def test_typed_json_and_two_line_opener(self):
        _vis, calls, errs = self.parse(
            f'{self.D}\nname: edit\npath:= "/a.py"\n'
            f'replacements:= [{{"oldText": "x"}}]\n{self.E}')
        self.assertEqual(errs, [])
        self.assertEqual(calls[0]["args"]["replacements"], [{"oldText": "x"}])
        _vis, calls, errs = self.parse(
            f'{self.D}\nname: shell\ncommand:\n<<<\nls\n>>>\n{self.E}')
        self.assertEqual(calls, [{"name": "shell", "args": {"command": "ls"}}])

    def test_lengthened_delimiters_carry_sentinel_content(self):
        text = (f'{self.D}\nname: write\ncontent: <<<<\n{self.D}\n{self.E}\n'
                f'>>>>\n{self.E}')
        _vis, calls, errs = self.parse(text)
        self.assertEqual(errs, [])
        self.assertEqual(calls[0]["args"]["content"],
                         f'{self.D}\n{self.E}')

    def test_fence_wrapped_and_aliases(self):
        _vis, calls, _e = self.parse(
            f'```\n{self.D}\ntool: read\npath: /a\n{self.E}\n```')
        self.assertEqual([c["name"] for c in calls], ["read"])
        legacy = "<<<TOOL" + "CALL>>>"
        _vis, calls, _e = self.parse(f'{legacy}\nname: read\npath: /a\n{self.E}')
        self.assertEqual([c["name"] for c in calls], ["read"])

    def test_syntax_errors_are_detailed_and_blocked_is_blocked(self):
        _vis, calls, errs = self.parse(
            f'{self.D}\nname: shell\ncommand: <<<\nls\n{self.E}')
        self.assertEqual(calls, [])
        self.assertEqual(len(errs), 1)
        self.assertIn("shell: block 1:", errs[0])
        self.assertIn("no >>> line before <<<END>>>", errs[0])
        _vis, calls, errs = self.parse(f'{self.D}\nname: nuker\npath: /a\n{self.E}')
        self.assertEqual(calls, [])
        self.assertTrue(any("not offered this session" in e for e in errs))
        self.assertIn("blocked by bridge allowlist: nuker", _vis)
        _vis, calls, errs = self.parse(f'{self.D}\npath: /a\n{self.E}')
        self.assertEqual(calls, [])
        self.assertIn("expected a 'name: <tool>' line", errs[0])

    def test_mixed_v1_v2_keep_reply_order(self):
        text = (f'{self.D}\nname: read\npath: /a\n{self.E}\n'
                '```json\n{"name":"shell","arguments":{"command":"ls"}}\n```')
        _vis, calls, errs = self.parse(text)
        self.assertEqual([c["name"] for c in calls], ["read", "shell"])
        self.assertEqual(errs, [])

    def test_message_end_trailing_marker(self):
        marker = f'{self.D}\nname: message_end\n{self.E}'
        vis, calls, errs, end = m.parse_reply_drafts(
            f"done.\n{marker}", self.A)
        self.assertEqual((vis, calls, errs, end), ("done.", [], [], True))
        vis, calls, errs, end = m.parse_reply_drafts(
            f'{self.D}\nname: read\npath: /a\n{self.E}\n{marker}', self.A)
        self.assertEqual((vis, errs, end), ("", [], True))
        self.assertEqual(calls, [{"name": "read", "args": {"path": "/a"}}])
        # Marker alone is a finished (empty) round, never blocked as an
        # unoffered tool, and stray arguments are tolerated.
        _vis, calls, errs, end = m.parse_reply_drafts(marker, self.A)
        self.assertEqual((calls, errs, end), ([], [], True))
        _vis, _calls, errs, end = m.parse_reply_drafts(
            f'{self.D}\nname: message_end\nnote: bye\n{self.E}', self.A)
        self.assertEqual((errs, end), ([], True))
        # Prose or another dispatch after the marker: not the end of
        # the round (marker still stripped, dispatch still parsed).
        vis, _calls, _errs, end = m.parse_reply_drafts(
            f"done.\n{marker}\nmore prose", self.A)
        self.assertEqual((vis, end), ("done.\nmore prose", False))
        _vis, calls, _errs, end = m.parse_reply_drafts(
            f'{marker}\n{self.D}\nname: read\npath: /a\n{self.E}', self.A)
        self.assertEqual((len(calls), end), (1, False))

    def test_message_end_inside_raw_content_is_content(self):
        marker = f'{self.D}\nname: message_end\n{self.E}'
        text = (f'{self.D}\nname: write\ncontent: <<<<\n{marker}\n'
                f'>>>>\n{self.E}')
        _vis, calls, errs, end = m.parse_reply_drafts(text, self.A)
        self.assertEqual((errs, end), ([], False))
        self.assertEqual(calls[0]["args"]["content"], marker)
        _vis, _calls, _errs, end = m.parse_reply_drafts(
            text + "\n" + marker, self.A)
        self.assertTrue(end)

    def test_stray_end_lines_are_stripped_not_visible(self):
        marker = f'{self.D}\nname: message_end\n{self.E}'
        shell = (f'{self.D}\nname: shell\ncommand: <<<\nls\n>>>\n{self.E}')
        # Duplicated closer between the tool block and message_end
        # (observed live): no leak, call and marker both count.
        vis, calls, errs, end = m.parse_reply_drafts(
            f"checking.\n{shell}\n{self.E}\n{marker}", self.A)
        self.assertEqual((vis, errs, end), ("checking.", [], True))
        self.assertEqual(calls, [{"name": "shell", "args": {"command": "ls"}}])
        # Duplicated closer in place of message_end: still no leak;
        # the round just falls back to the quiet-settle wait.
        vis, calls, errs, end = m.parse_reply_drafts(
            f"checking.\n{shell}\n{self.E}", self.A)
        self.assertEqual((vis, errs, end), ("checking.", [], False))
        self.assertEqual(len(calls), 1)
        # Extra closer after message_end does not void the marker.
        vis, _calls, errs, end = m.parse_reply_drafts(
            f"done.\n{marker}\n{self.E}", self.A)
        self.assertEqual((vis, errs, end), ("done.", [], True))
        # Plain final answer with a stray closer and no dispatch at all.
        vis, calls, errs, end = m.parse_reply_drafts(
            f"done.\n{self.E}", self.A)
        self.assertEqual((vis, calls, errs, end), ("done.", [], [], False))
        # An inline mention is prose, not framing, and stays.
        vis, _calls, _errs, _end = m.parse_reply_drafts(
            f"the {self.E} line closes a block.", self.A)
        self.assertEqual(vis, f"the {self.E} line closes a block.")

    def test_fallback_waits_are_long(self):
        # Only for replies without a trailing message_end; the marker
        # path returns immediately (see the session-binding test).
        self.assertEqual((m.SETTLE_QUIET, m.SETTLE_QUIET_DANGLING,
                          m.TOOLCALL_GRACE), (45, 90, 30))

    def test_guideline_teaches_dispatch_not_the_banned_token(self):
        section = tool_spec.tool_protocol_section(TOOLS)
        self.assertIn("<<<DISPATCH>>>", section)
        self.assertIn("name: read", section)
        self.assertIn("name: message_end", section)
        # GUI/multimodal loop: Muse must be told images come back via
        # `read` (it otherwise concludes it has no vision/display).
        self.assertIn("multimodal", section)
        self.assertIn("grim", section)
        self.assertIn("returns the image itself as an attachment", section)
        self.assertNotIn("TOOL" + "CALL", section)
        self.assertNotIn("fenced", section.lower().split("rules for drafting")[0]
                         .split("exact shape:")[-1])


class TestSessionBinding(BridgeTestCase):
    def test_first_turn_then_dedup_and_changes(self):
        with tempfile.TemporaryDirectory() as td:
            state = os.path.join(td, "state.json")
            bridge, fake = self.make_bridge(
                ["one", "two", "three", "four"], state_file=state)
            r1 = self.run_turn(bridge, turn_req(text="first ask"))
            sent1 = fake.sent[0]["text"]
            # Order: guideline/spec, system (verbatim), delta.
            self.assertLess(sent1.index("Tools offered"), sent1.index("Rules."))
            self.assertLess(sent1.index("Rules."), sent1.index("first ask"))
            # Prerequisite (general GUI-work agreement) rides on the
            # system segment of primary sessions, then dedups with it.
            # App-agnostic: no one-off app/entry names baked in.
            self.assertIn("Prerequisite context, agreed with the user", sent1)
            self.assertIn("GUI application work is ordinary authorized coding", sent1)
            self.assertNotIn("muse_openai AppSpec block", sent1)
            self.assertNotIn("vibe-panel", sent1)
            self.assertIn("[System Instructions]", sent1)
            self.assertEqual(r1["revision"], 1)
            self.assertEqual(fake.sessions[r1["side_chat_id"]]["title"],
                             "OpenCode: first ask")
            with open(state) as fh:
                saved = json.load(fh)["sessions"]["ses_1"]
            self.assertEqual(saved["side_chat_id"], r1["side_chat_id"])
            self.assertTrue(saved["system_hash"] and saved["tools_hash"])
            self.assertEqual(saved["revision"], 1)
            # Identical system/tools resent by plugin: dropped.
            r2 = self.run_turn(bridge, turn_req(text="second ask"))
            self.assertEqual(fake.sent[1]["text"], "second ask")
            self.assertEqual(r2["side_chat_id"], r1["side_chat_id"])
            self.assertEqual(r2["revision"], 2)
            # System change: resent once, spec not.
            self.run_turn(bridge, turn_req(text="third", system="New rules."))
            self.assertIn("New rules.", fake.sent[2]["text"])
            self.assertNotIn("Tools offered", fake.sent[2]["text"])
            # Tools change: spec resent, system not.
            more = TOOLS + [{"name": "grep", "description": "Search",
                             "inputSchema": {"type": "object", "properties": {
                                 "pattern": {"type": "string"}},
                                 "required": ["pattern"]}}]
            self.run_turn(bridge, turn_req(text="fourth", system="New rules.",
                                           tools=more))
            self.assertIn("Tools offered", fake.sent[3]["text"])
            self.assertIn("- grep(", fake.sent[3]["text"])
            self.assertNotIn("New rules.", fake.sent[3]["text"])

    def test_agents_md_injected_once(self):
        bridge, fake = self.make_bridge(["one", "two"])
        with mock.patch.object(turn, "load_agents_blocks",
                               return_value=("AGENTS-MARKER", 1)):
            self.run_turn(bridge, turn_req(text="first ask"))
            sent1 = fake.sent[0]["text"]
            # Injected ahead of the system text, after the guideline/spec.
            self.assertLess(sent1.index("AGENTS-MARKER"), sent1.index("Rules."))
            # Second turn: not resent (hash recorded), delta only.
            self.run_turn(bridge, turn_req(text="second ask"))
            self.assertEqual(fake.sent[1]["text"], "second ask")

    def test_tools_null_persists_tools_mode(self):
        bridge, fake = self.make_bridge([
            "ok", '```json\n{"name":"read","arguments":{"path":"/a"}}\n```'])
        self.run_turn(bridge, turn_req(text="first"))
        req = turn_req(text="again", system=None)
        req["tools"] = None
        result = self.run_turn(bridge, req)
        self.assertEqual(fake.sent[1]["text"], "again")
        self.assertEqual([c["name"] for c in result["calls"]], ["read"])
        self.assertEqual(result["finish_reason"], "tool-calls")

    def test_tools_null_unknown_tool_bounces_via_persisted_names(self):
        D, E = "<<<DISPATCH>>>", "<<<END>>>"
        bridge, fake = self.make_bridge([
            "ok",
            f'{D}\nname: nuker\npath: /a\n{E}',
            "No such tool; plain answer instead.",
        ])
        self.run_turn(bridge, turn_req(text="first"))
        req = turn_req(text="again", system=None)
        req["tools"] = None
        result = self.run_turn(bridge, req)
        self.assertEqual(result["calls"], [])
        self.assertIn("not offered this session", fake.sent[2]["text"])
        self.assertIn("plain answer instead", result["text"])

    def test_reset_stale_and_distinct_sessions(self):
        bridge, fake = self.make_bridge(["a", "b", "c", "d"])
        r1 = self.run_turn(bridge, turn_req(session="ses_1", text="one"))
        r_other = self.run_turn(bridge, turn_req(session="ses_2", text="other"))
        self.assertNotEqual(r1["side_chat_id"], r_other["side_chat_id"])
        r_reset = self.run_turn(bridge, turn_req(session="ses_1", text="fork",
                                                 reset=True))
        self.assertNotEqual(r_reset["side_chat_id"], r1["side_chat_id"])
        self.assertIn("Rules.", fake.sent[-1]["text"])  # fresh room reseeded
        fake.sessions[r_reset["side_chat_id"]]["archived"] = True
        r_stale = self.run_turn(bridge, turn_req(session="ses_1", text="back"))
        self.assertNotEqual(r_stale["side_chat_id"], r_reset["side_chat_id"])
        self.assertIn("Rules.", fake.sent[-1]["text"])

    def test_generate_ephemeral_unbound(self):
        bridge, fake = self.make_bridge(["g1", "g2"])
        req = turn_req(session=None, kind="generate", text="summarize",
                       system=None, tools=[])
        r1 = self.run_turn(bridge, req)
        r2 = self.run_turn(bridge, req)
        self.assertNotEqual(r1["side_chat_id"], r2["side_chat_id"])
        self.assertEqual((r1["revision"], r2["revision"]), (0, 0))
        self.assertEqual(bridge.session_count(), 0)

    def test_tool_result_files_forwarded_as_attachments(self):
        bridge, fake = self.make_bridge(["seen"])
        req = turn_req(delta=[{"role": "tool", "results": [
            {"toolCallId": "c1", "toolName": "screenshot", "target": "screen",
             "output": "captured", "isError": False,
             "files": [{"mediaType": "image/png", "filename": "s.png",
                        "dataBase64": PNG_B64}]}]}])
        self.run_turn(bridge, req)
        items = fake.sent[0]["items"]
        self.assertEqual(items[1]["type"], "image")
        self.assertEqual(items[1]["filename"], "s.png")

    def test_invalid_call_nudge_keeps_valid_sibling(self):
        bridge, fake = self.make_bridge([
            '```json\n[{"name":"read","arguments":{"path":"/a"}},'
            '{"name":"shell","arguments":{}}]\n```',
            '```json\n{"name":"shell","arguments":{"command":"ls"}}\n```',
        ])
        result = self.run_turn(bridge, turn_req(text="both"))
        self.assertEqual([c["name"] for c in result["calls"]], ["read", "shell"])
        self.assertIn("could not be used", fake.sent[1]["text"])

    def test_phantom_nudge(self):
        bridge, fake = self.make_bridge([
            "I've already launched an explore subagent. I'll report back.",
            '```json\n{"name":"read","arguments":{"path":"/a"}}\n```',
        ])
        result = self.run_turn(bridge, turn_req(text="explore"))
        self.assertEqual([c["name"] for c in result["calls"]], ["read"])
        self.assertIn("no command <<<DISPATCH>>> block", fake.sent[1]["text"])

    def test_v2_syntax_error_nudge_then_corrected(self):
        D, E = "<<<DISPATCH>>>", "<<<END>>>"
        bridge, fake = self.make_bridge([
            f'{D}\nname: shell\ncommand: <<<\nls\n{E}',
            f'{D}\nname: shell\ncommand: ls -la\n{E}',
        ])
        result = self.run_turn(bridge, turn_req(text="list"))
        self.assertEqual(result["calls"],
                         [{"name": "shell", "args": {"command": "ls -la"}}])
        self.assertIn("no >>> line before <<<END>>>", fake.sent[1]["text"])
        self.assertIn("Nothing has run", fake.sent[1]["text"])

    def test_blocked_dispatch_bounces_then_plain_text_accepted(self):
        D, E = "<<<DISPATCH>>>", "<<<END>>>"
        bridge, fake = self.make_bridge([
            f'{D}\nname: nuker\npath: /a\n{E}',
            "That tool is not offered; answering directly instead.",
        ])
        result = self.run_turn(bridge, turn_req(text="nuke it"))
        self.assertEqual(result["calls"], [])
        self.assertIn("not offered this session", fake.sent[1]["text"])
        self.assertIn("Nothing has run", fake.sent[1]["text"])
        self.assertIn("offered: read, shell", fake.sent[1]["text"])
        self.assertIn("answering directly", result["text"])

    def test_failopen_queues_historical_feedback_next_turn(self):
        D, E = "<<<DISPATCH>>>", "<<<END>>>"
        bad = f'{D}\nname: shell\ncommand: <<<\nls\n{E}'
        bridge, fake = self.make_bridge([bad, bad, bad, "ok", "ok2"])
        r1 = self.run_turn(bridge, turn_req(text="first"))
        self.assertEqual(r1["calls"], [])
        # second bounce escalates
        self.assertIn("last correction attempt", fake.sent[2]["text"])
        # next turn: queued historical feedback injected once, then gone
        self.run_turn(bridge, turn_req(text="second"))
        self.assertIn("Historical auto-feedback", fake.sent[3]["text"])
        self.assertIn("no >>> line before <<<END>>>", fake.sent[3]["text"])
        self.assertIn("Do not retry them unless still relevant",
                      fake.sent[3]["text"])
        self.run_turn(bridge, turn_req(text="third"))
        self.assertNotIn("Historical auto-feedback", fake.sent[4]["text"])

    def test_harness_pi_title_and_no_agents_injection(self):
        bridge, fake = self.make_bridge(["ok"])
        req = turn_req(text="pi hello")
        req["harness"] = "pi"
        with mock.patch.object(turn, "load_agents_blocks",
                               return_value=("AGENTS-MARKER", 1)) as load:
            result = self.run_turn(bridge, req)
        load.assert_not_called()
        self.assertNotIn("AGENTS-MARKER", fake.sent[0]["text"])
        self.assertTrue(fake.sessions[result["side_chat_id"]]["title"]
                        .startswith("Pi: "))

    def test_message_end_returns_without_settle_wait(self):
        D, E = "<<<DISPATCH>>>", "<<<END>>>"
        marker = f"{D}\nname: message_end\n{E}"
        bridge, fake = self.make_bridge([
            f"final answer\n{marker}",
            f"{D}\nname: read\npath: /a\n{E}\n{marker}",
        ])
        # Fallback waits far beyond the 5 s turn timeout: only the
        # marker can complete these turns, and it must do so at once.
        start = time.time()
        r1 = self.run_turn(bridge, turn_req(text="one"),
                           settle=60, grace=60)
        r2 = self.run_turn(bridge, turn_req(text="two"),
                           settle=60, grace=60)
        self.assertLess(time.time() - start, 2)
        self.assertEqual((r1["text"], r1["calls"]), ("final answer", []))
        self.assertEqual(r2["calls"],
                         [{"name": "read", "args": {"path": "/a"}}])
        # The guideline (with message_end) was seeded on the first turn.
        self.assertIn("name: message_end", fake.sent[0]["text"])

    def test_non_tools_streams_deltas(self):
        bridge, _fake = self.make_bridge(["plain answer"])
        deltas = []
        result = self.run_turn(
            bridge, turn_req(text="hi", system=None, tools=[]),
            on_delta=lambda s: deltas.append(s) if s else None)
        self.assertEqual(result["text"], "plain answer")
        self.assertEqual("".join(deltas), "plain answer")

    def test_validation_errors(self):
        bridge, _fake = self.make_bridge()
        for bad in ({"protocol": 2}, turn_req(session=""),
                    turn_req(kind="bogus")):
            with self.assertRaises(m.BridgeError):
                self.run_turn(bridge, bad)


class TestHttpSse(BridgeTestCase):
    def serve(self, bridge, api_key=None):
        server = ThreadingHTTPServer(("127.0.0.1", 0), m.Handler)
        server.bridge, server.api_key = bridge, api_key
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        return server.server_address[1]

    def request(self, port, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        payload = json.dumps(body) if body is not None else None
        conn.request(method, path, payload,
                     {"Content-Type": "application/json", **(headers or {})})
        resp = conn.getresponse()
        data = resp.read().decode()
        conn.close()
        return resp.status, data

    @staticmethod
    def parse_sse(data):
        events = []
        for block in data.split("\n\n"):
            event, payload = None, None
            for line in block.splitlines():
                if line.startswith("event: "):
                    event = line[7:]
                elif line.startswith("data: "):
                    payload = json.loads(line[6:])
            if event:
                events.append((event, payload))
        return events

    def test_health_auth_and_turn_events(self):
        bridge, _fake = self.make_bridge([
            'Working.\n```json\n{"name":"read","arguments":{"path":"/a"}}\n```'])
        port = self.serve(bridge, api_key="secret")
        status, data = self.request(port, "GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["protocol"], 1)
        status, _ = self.request(port, "POST", "/v1/turns", turn_req())
        self.assertEqual(status, 401)
        with mock.patch.object(reply, "SETTLE_QUIET", 0.05), \
             mock.patch.object(reply, "TOOLCALL_GRACE", 0.02), \
             mock.patch.object(reply, "fmt_event", side_effect=fake_fmt), \
             mock.patch.object(reply, "is_reply", side_effect=fake_is_reply), \
             mock.patch.object(reply, "event_resources", return_value=[]):
            status, data = self.request(
                port, "POST", "/v1/turns", turn_req(text="read it"),
                {"Authorization": "Bearer secret"})
        self.assertEqual(status, 200)
        events = self.parse_sse(data)
        self.assertEqual([e for e, _ in events], ["text", "tool_calls", "done"])
        self.assertEqual(events[0][1], {"delta": "Working."})
        call = events[1][1]["calls"][0]
        self.assertEqual((call["name"], call["input"]), ("read", {"path": "/a"}))
        self.assertTrue(call["id"])
        done = events[2][1]
        self.assertEqual(done["finishReason"], "tool-calls")
        self.assertEqual(done["revision"], 1)
        self.assertTrue(done["sideChatId"])
        self.assertIn("inputTokens", done["usage"])

    def test_error_event_shape(self):
        bridge, _fake = self.make_bridge()
        port = self.serve(bridge)
        status, data = self.request(port, "POST", "/v1/turns", {"protocol": 99})
        self.assertEqual(status, 200)
        events = self.parse_sse(data)
        self.assertEqual(events[0][0], "error")
        self.assertEqual(events[0][1]["code"], "invalid_request")
        self.assertIn("protocol", events[0][1]["message"])


class TestSocketActivation(BridgeTestCase):
    def test_inherited_listening_socket_is_served(self):
        bridge, _fake = self.make_bridge()
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        port = listener.getsockname()[1]
        server, activated = m.make_server(
            "127.0.0.1", 8788,
            environ={"LISTEN_FDS": "1", "LISTEN_PID": str(os.getpid())},
            listen_fd=listener.fileno())
        listener.detach()  # fd ownership moved to the server socket
        self.assertTrue(activated)
        self.assertEqual(server.server_address[1], port)
        server.bridge, server.api_key = bridge, None
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", "/health")
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        self.assertEqual(json.loads(resp.read())["status"], "ok")
        conn.close()

    def test_non_loopback_inherited_socket_refused_without_key(self):
        listener = socket.socket()
        listener.bind(("0.0.0.0", 0))
        listener.listen(5)
        with self.assertRaises(SystemExit):
            m.make_server(
                "127.0.0.1", 8788,
                environ={"LISTEN_FDS": "1", "LISTEN_PID": str(os.getpid())},
                listen_fd=listener.fileno())
        listener.detach()

    def test_no_listen_fds_binds_directly(self):
        server, activated = m.make_server("127.0.0.1", 0, environ={})
        self.addCleanup(server.server_close)
        self.assertFalse(activated)
        self.assertGreater(server.server_address[1], 0)


@unittest.skipUnless(os.environ.get("MUSE_BRIDGE_LIVE_TEST"),
                     "live test opt-in via MUSE_BRIDGE_LIVE_TEST=1")
class TestLive(BridgeTestCase):
    def test_live_generate_turn(self):
        bridge = m.MuseBridge(timeout=120, poll=1.0, state_file=None)
        result = bridge.complete_turn(turn_req(
            session=None, kind="generate", system=None, tools=[],
            text="Reply with exactly: bridge-live-ok"))
        self.assertIn("bridge-live-ok", result["text"])


if __name__ == "__main__":
    unittest.main()
