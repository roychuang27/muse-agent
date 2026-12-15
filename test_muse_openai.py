#!/usr/bin/env python3
"""Unit + simulated-gateway + optional live E2E tests for muse-openai-api.

Run offline unit/integration tests:
    ~/.local/share/uv/tools/muse-cli/bin/python -m unittest -v test_muse_openai.py

Run including live E2E multi-turn test against your real Muse agent (creates a
fresh temporary side chat and archives it afterward):
    MUSE_LIVE_TEST=1 ~/.local/share/uv/tools/muse-cli/bin/python -m unittest -v test_muse_openai.py
"""
import contextlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import prompts
import muse_openai as m


SAMPLE_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read",
            "description": "Read a file from disk",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "offset": {"type": "integer"},
                    "limit": {"type": "integer"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit",
            "description": "Edit a file by replacing exact text",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "oldString": {"type": "string"},
                    "newString": {"type": "string"},
                },
                "required": ["path", "oldString", "newString"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "shell",
            "description": "Run a shell command",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    },
]


class TestPromptsAndSync(unittest.TestCase):
    def test_prompt_templates_and_anti_stall_rule(self):
        prefix = prompts.tool_protocol_section(SAMPLE_TOOLS)
        # JSON guideline only: no AGENTS.md, no format reminder injected.
        self.assertNotIn("[AGENTS.md]", prefix)
        self.assertNotIn("[Format reminder]", prefix)
        self.assertNotIn("[/Bridge note]", prefix)
        self.assertIn("Never end a message with `:`", prefix)
        self.assertIn("delegate/launch a subagent on my machine", prefix)
        self.assertIn("already in this conversation proves it", prefix)
        self.assertIn("no later message", prefix)
        self.assertIn("Deciding or intending to act is not acting", prefix)
        nudge = prompts.phantom_nudge_section()
        self.assertNotIn("[Format reminder]", nudge)

    def test_tool_protocol_has_no_harness_section(self):
        # The guideline itself carries no harness section; the whole
        # harness system text follows it separately, pasted plain.
        prefix = prompts.tool_protocol_section(SAMPLE_TOOLS)
        self.assertIn("Tools offered by my executor:", prefix)
        self.assertNotIn("[Harness system prompt]", prefix)
        self.assertNotIn("coding harness setup", prefix)
        for name in ("CLIENT_SYSTEM_SECTION", "client_system_prompt",
                     "client_system_section", "client_system_prefix"):
            self.assertFalse(hasattr(prompts, name), name)

    def test_system_whole_minus_header(self):
        # Whole system/developer text, tool-call paragraph included,
        # unparsed; only the [System Prompt]-style header is stripped.
        system, turns = m.split_messages([
            {"role": "system", "content": "[System Prompt]\nHarness rules.\n\n"
                                        "Tool paragraph: draft calls as json."},
            {"role": "developer", "content": "System instructions:\nDeveloper rules."},
            {"role": "user", "content": "inspect foo.py"},
        ])
        self.assertEqual(system, "Harness rules.\n\nTool paragraph: draft calls "
                                 "as json.\n\nDeveloper rules.")
        self.assertNotIn("[System Prompt]", system)
        self.assertEqual(turns, [("user", "inspect foo.py", [])])

    def test_strip_system_header_variants(self):
        self.assertEqual(m.strip_system_header("[System Prompt] Be concise."),
                         "Be concise.")
        self.assertEqual(m.strip_system_header("<system>\nRules.\n</system>"),
                         "Rules.")
        self.assertEqual(m.strip_system_header("### System Prompt\nRules."),
                         "Rules.")
        self.assertEqual(m.strip_system_header("[Harness system prompt]\nRules.\n"
                                               "[/Harness system prompt]"), "Rules.")
        # Ordinary content lines are not headers and stay verbatim.
        plain = "Environment:\nSystem: linux\nShell: nushell"
        self.assertEqual(m.strip_system_header(plain), plain)

    def test_latest_turns_only(self):
        history = [("user", "old task", []), ("assistant", "done", []),
                   ("user", "older follow-up", []), ("assistant", "done too", []),
                   ("user", "latest ask", [])]
        self.assertEqual(m.latest_turns(history), [("user", "latest ask", [])])
        # A tool-result batch is kept whole.
        r1 = prompts.format_tool_result("print(1)", "read", "/tmp/a.py")
        r2 = prompts.format_tool_result("print(2)", "read", "/tmp/b.py")
        batch = history[:-1] + [("user", r1, []), ("user", r2, [])]
        self.assertEqual(m.latest_turns(batch),
                         [("user", r1, []), ("user", r2, [])])
        # Replay ending in an assistant turn sends nothing.
        self.assertEqual(m.latest_turns(history[:-1]), [])

    def test_build_prompt_plain_system_order(self):
        prefix = prompts.tool_protocol_section(SAMPLE_TOOLS)
        prompt = m.build_prompt_fitted(
            "Harness rules.\n\nTool paragraph.",
            [("user", "latest ask", [])], prefix)
        self.assertNotIn("[System Prompt]", prompt)
        self.assertNotIn("[System instructions]", prompt)
        self.assertLess(prompt.index("Tools offered by my executor:"),
                        prompt.index("Harness rules."))
        self.assertLess(prompt.index("Tool paragraph."),
                        prompt.index("latest ask"))

    def test_named_tool_outputs(self):
        msgs = [
            {"role": "user", "content": "read foo.py"},
            {"role": "assistant", "content": "Checking.", "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {"name": "read",
                             "arguments": '{"path": "/tmp/foo.py"}'}}]},
            {"role": "tool", "tool_call_id": "call_1",
             "content": "print('hello world')"},
        ]
        _sys, turns = m.split_messages(msgs)
        self.assertEqual(len(turns), 3)
        self.assertIn("my machine responded to `read` (`/tmp/foo.py`) with",
                      turns[2][1])
        self.assertEqual(m.latest_turns(turns), [turns[2]])

    def test_truncation_fits_budget(self):
        huge_output = "line of log output\n" * 4000  # ~76 KB
        msg = prompts.format_tool_result(huge_output, "read", "/tmp/big.log")
        fitted = m.build_prompt_fitted("", [("user", msg, [])])
        self.assertLessEqual(len(json.dumps(fitted).encode()), m.MAX_PROMPT_BYTES)
        self.assertIn(prompts.MIDDLE_TRUNCATED_NOTE, fitted)
        self.assertNotIn("[Format reminder]", fitted)



    def test_compact_spec_keeps_nested_shapes_and_param_descriptions(self):
        tools = [{"type": "function", "function": {
            "name": "edit", "description": "Edit a file. " + "Detail. " * 60,
            "parameters": {"type": "object", "properties": {
                "path": {"type": "string", "description": "Path to the file"},
                "edits": {"type": "array", "description": "Targeted replacements",
                          "items": {"type": "object", "properties": {
                              "oldText": {"type": "string"},
                              "newText": {"type": "string"}},
                              "required": ["oldText", "newText"]}}},
                "required": ["path", "edits"]}}}]
        spec = prompts.compact_tool_spec(tools)
        self.assertEqual(len(spec.splitlines()), 1)  # sync invariant
        self.assertIn("edits: array[{oldText: string, newText: string}]", spec)
        self.assertIn("Path to the file", spec)
        self.assertIn("Targeted replacements", spec)
        example = json.loads(prompts.example_call(tools))
        self.assertEqual(example["arguments"]["edits"],
                         [{"oldText": "...", "newText": "..."}])

    def test_tool_result_fence_and_target_head_tail(self):
        fence = "`" * 3
        rendered = prompts.format_tool_result(
            "before\n" + fence + "\nafter", "bash", "ls")
        self.assertIn("`" * 4 + "output\n", rendered)
        cmd = "python3 - <<'PY'\n" + "x = 1\n" * 60 + "print('TAILMARKER')\nPY"
        target = prompts.extract_call_target({"command": cmd})
        self.assertLessEqual(len(target), 80)
        self.assertIn("TAILMARKER", target)  # tail distinguishes heredocs

    def test_validate_tool_calls(self):
        tools = [{"type": "function", "function": {
            "name": "read", "parameters": {
                "type": "object", "additionalProperties": False,
                "properties": {"path": {"type": "string"}},
                "required": ["path"]}}},
            {"type": "function", "function": {
            "name": "edit", "parameters": {
                "type": "object", "properties": {
                    "path": {"type": "string"},
                    "edits": {"type": "array", "items": {
                        "type": "object", "properties": {
                            "oldText": {"type": "string"},
                            "newText": {"type": "string"}},
                        "required": ["oldText", "newText"]}}},
                "required": ["path", "edits"]}}}]
        valid, errors = prompts.validate_tool_calls([
            {"name": "read", "args": {"path": "/ok"}},
            {"name": "read", "args": {}},
            {"name": "read", "args": {"paths": "/x"}},
            {"name": "read", "args": {"path": 123}},
            {"name": "edit", "args": {"path": "/x",
                                      "edits": [{"oldText": "a"}]}},
        ], tools)
        self.assertEqual(valid, [{"name": "read", "args": {"path": "/ok"}}])
        joined = " | ".join(errors)
        self.assertIn("missing required argument 'path'", joined)
        self.assertIn("unknown argument 'paths' (did you mean 'path'?)", joined)
        self.assertIn("argument 'path' must be string", joined)
        self.assertIn("edits[0].missing required argument 'newText'", joined)

    def test_truncation_keeps_opening_task_turn(self):
        turns = [("user", "OPENING-TASK fix the bridge", [])]
        turns += [("assistant", "filler " * 700, []) for _ in range(20)]
        turns.append(("user", "FINAL-QUESTION status?", []))
        prompt = m.build_prompt_fitted("", turns)
        self.assertIn("OPENING-TASK", prompt)
        self.assertIn("FINAL-QUESTION", prompt)
        self.assertLessEqual(len(json.dumps(prompt).encode()), m.MAX_PROMPT_BYTES)


class TestToolCallParser(unittest.TestCase):
    def test_various_fenced_formats(self):
        allowed = {"read", "edit"}

        vis, calls = m.parse_text_toolcalls(
            'Reading now.\n```json\n{"name":"read","arguments":{"path":"/a"}}\n```', allowed
        )
        self.assertEqual(vis, "Reading now.")
        self.assertEqual(calls, [{"name": "read", "args": {"path": "/a"}}])

        # JSON array + uppercase fence
        _vis, calls = m.parse_text_toolcalls(
            '```JSON\n[{"name":"read","arguments":{"path":"/a"}},{"name":"read","arguments":{"path":"/b"}}]\n```',
            allowed,
        )
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["args"]["path"], "/b")

        # {"tool_calls": [...]} wrapper
        _vis, calls = m.parse_text_toolcalls(
            '```json\n{"tool_calls":[{"name":"read","arguments":{"path":"/c"}}]}\n```', allowed
        )
        self.assertEqual(calls, [{"name": "read", "args": {"path": "/c"}}])

        # Untagged fence with valid allowed tool call
        _vis, calls = m.parse_text_toolcalls(
            '```\n{"name":"read","arguments":{"path":"/d"}}\n```', allowed
        )
        self.assertEqual(calls, [{"name": "read", "args": {"path": "/d"}}])

    def test_non_tool_json_not_stripped_and_disallowed_tool_blocked(self):
        allowed = {"read"}
        pkg = 'Here is package.json:\n```json\n{"name": "my-app", "version": "1.0.0"}\n```'
        vis, calls = m.parse_text_toolcalls(pkg, allowed)
        self.assertEqual(calls, [])
        self.assertEqual(vis, pkg)

        vis, calls = m.parse_text_toolcalls(
            '```json\n{"name":"shell","arguments":{"command":"ls"}}\n```', allowed
        )
        self.assertEqual(calls, [])
        self.assertIn("blocked by bridge allowlist: shell", vis)

    def test_array_and_multiple_blocks_preserve_prose(self):
        fence = chr(96) * 3
        allowed = {"read", "shell"}
        vis, calls = m.parse_text_toolcalls(
            "Go.\n" + fence + "json\n"
            '[{"name":"read","arguments":{"path":"/a"}},'
            '{"name":"read","arguments":{"path":"/b"}}]\n' + fence,
            allowed,
        )
        self.assertEqual(vis, "Go.")
        self.assertEqual([c["args"]["path"] for c in calls], ["/a", "/b"])

        vis, calls = m.parse_text_toolcalls(
            "One.\n" + fence + "json\n"
            '{"name":"read","arguments":{"path":"/a"}}\n' + fence
            + "\nTwo.\n" + fence + "json\n"
            '{"name":"shell","arguments":{"command":"ls"}}\n' + fence
            + "\nDone.",
            allowed,
        )
        self.assertEqual([c["name"] for c in calls], ["read", "shell"])
        self.assertEqual(vis, "One.\n\nTwo.\n\nDone.")

    def test_tool_call_array_and_wrapper(self):
        allowed = {"read"}
        _vis, calls = m.parse_text_toolcalls(
            '<tool_call>[{"name":"read","arguments":{"path":"/a"}},'
            '{"name":"read","arguments":{"path":"/b"}}]</tool_call>',
            allowed,
        )
        self.assertEqual([c["args"]["path"] for c in calls], ["/a", "/b"])

        _vis, calls = m.parse_text_toolcalls(
            '<tool_call>{"tool_calls":[{"name":"read",'
            '"arguments":{"path":"/c"}}]}</tool_call>',
            allowed,
        )
        self.assertEqual(calls, [{"name": "read", "args": {"path": "/c"}}])

    def test_nested_backticks_in_command_string(self):
        # A string argument quoting a fenced example (brace/bracket followed
        # by a fence) must not truncate the payload: extraction is balanced
        # and string-aware, not a non-greedy regex.
        fence = chr(96) * 3
        allowed = {"read", "shell"}
        cmd = ('draft like {"name":"read","arguments":{"path":"/x"}} '
               + fence + " then [1, 2] " + fence + " end")
        payload = json.dumps({"name": "shell", "arguments": {"command": cmd}})
        vis, calls = m.parse_text_toolcalls(
            "Run.\n" + fence + "json\n" + payload + "\n" + fence + "\nDone.",
            allowed,
        )
        self.assertEqual(vis, "Run.\n\nDone.")
        self.assertEqual(calls, [{"name": "shell", "args": {"command": cmd}}])

        payload = json.dumps([
            {"name": "shell", "arguments": {"command": cmd}},
            {"name": "read", "arguments": {"path": "/b"}},
        ])
        _vis, calls = m.parse_text_toolcalls(
            fence + "json\n" + payload + "\n" + fence, allowed)
        self.assertEqual([c["name"] for c in calls], ["shell", "read"])
        self.assertEqual(calls[0]["args"]["command"], cmd)

    def test_non_tool_json_untouched_alongside_call(self):
        fence = chr(96) * 3
        pkg = fence + 'json\n{"name": "my-app", "version": "1.0.0"}\n' + fence
        text = ("Here is package.json:\n" + pkg + "\nReading.\n"
                + fence + "json\n"
                '{"name":"read","arguments":{"path":"/a"}}\n' + fence)
        vis, calls = m.parse_text_toolcalls(text, {"read"})
        self.assertEqual(calls, [{"name": "read", "args": {"path": "/a"}}])
        self.assertIn(pkg, vis)
        self.assertIn("Reading.", vis)

    def test_blocked_tool_in_array(self):
        fence = chr(96) * 3
        vis, calls = m.parse_text_toolcalls(
            fence + "json\n"
            '[{"name":"read","arguments":{"path":"/a"}},'
            '{"name":"edit","arguments":{"path":"/b",'
            '"oldString":"x","newString":"y"}}]\n' + fence,
            {"read"},
        )
        self.assertEqual(calls, [{"name": "read", "args": {"path": "/a"}}])
        self.assertIn("blocked by bridge allowlist: edit", vis)


class TestSpecRefreshAndSettle(unittest.TestCase):
    def _make_bridge(self, state_path):
        b = m.MuseBridge.__new__(m.MuseBridge)
        b.cfg = {"node_id": "test-node"}
        b.timeout = 10.0
        b.poll = 0.02
        b.allow_tools = None
        b.state_file = state_path
        b._state_lock = threading.Lock()
        b._map_lock = threading.Lock()
        b._state = {"conversations": {}, "tools_sent": {}, "system_sent": {}}
        b._task_raw_seen = {}
        return b

    def test_periodic_full_spec_refresh(self):
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
            state_path = tf.name
        try:
            b = self._make_bridge(state_path)
            send_full, h = b._tools_spec_decision("sid1", SAMPLE_TOOLS)
            self.assertTrue(send_full)
            b._mark_tools_sent("sid1", h, send_full)

            for _ in range(prompts.TOOL_SPEC_REFRESH_TURNS):
                send_full, h = b._tools_spec_decision("sid1", SAMPLE_TOOLS)
                self.assertFalse(send_full)
                b._mark_tools_sent("sid1", h, send_full)

            send_full, h = b._tools_spec_decision("sid1", SAMPLE_TOOLS)
            self.assertTrue(send_full)
            b._mark_tools_sent("sid1", h, send_full)

            # Changing tool set immediately triggers full spec
            send_full, h2 = b._tools_spec_decision("sid1", SAMPLE_TOOLS[:1])
            self.assertTrue(send_full)
            self.assertNotEqual(h, h2)
        finally:
            os.unlink(state_path)

    def test_system_decision_cadence(self):
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
            state_path = tf.name
        try:
            b = self._make_bridge(state_path)
            send, h = b._system_decision("sid1", "Rules.")
            self.assertTrue(send)
            b._mark_system_sent("sid1", h, send)
            send, h = b._system_decision("sid1", "Rules.")
            self.assertFalse(send)
            b._mark_system_sent("sid1", h, send)
            send, _h2 = b._system_decision("sid1", "Changed rules.")
            self.assertTrue(send)
            send, h3 = b._system_decision("sid1", "")
            self.assertFalse(send)
            self.assertEqual(h3, "")
        finally:
            os.unlink(state_path)

    def test_complete_sends_whole_system_and_latest_only(self):
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
            state_path = tf.name
        try:
            b = self._make_bridge(state_path)
            sent = []
            events = [{"seq": 10, "event_name": "message.user",
                       "payload": {"text": "old turn"}}]
            replies = ["ok one", "ok two"]

            class FakeGateway:
                def _open(self, method, body=None):
                    sent.append(body["items"][0]["text"])
                    idx = len(sent) - 1
                    seq = 11 + idx * 2
                    events.append({"seq": seq, "event_name": "message.user",
                                   "payload": {"text": sent[-1]}})
                    events.append({"seq": seq + 1,
                                   "event_name": "message.assistant",
                                   "payload": {"text": replies[idx],
                                               "status": "completed"}})

                def call_json(self, method, body=None):
                    return {"chat_events": list(events)}

                def download_file(self, ref):
                    raise FileNotFoundError()

            def fake_fmt(ev):
                return {"text": (ev.get("payload") or {}).get("text", "")}

            def fake_is_reply(ev, baseline):
                return (ev.get("seq", 0) > baseline
                        and ev.get("event_name") == "message.assistant")

            system, incoming = m.split_messages([
                {"role": "system",
                 "content": "[System Prompt]\nRules.\n\nTool paragraph."},
                {"role": "user", "content": "old task"},
                {"role": "assistant", "content": "done"},
                {"role": "user", "content": "latest ask"},
            ])
            with mock.patch.object(m, "SETTLE_QUIET", 0.05), \
                 mock.patch.object(m, "SETTLE_QUIET_DANGLING", 0.05), \
                 mock.patch.object(m, "TOOLCALL_GRACE", 0.02), \
                 mock.patch.object(m, "fmt_event", side_effect=fake_fmt), \
                 mock.patch.object(m, "is_reply", side_effect=fake_is_reply), \
                 mock.patch.object(m, "event_resources", return_value=[]):
                b._complete_locked(FakeGateway(), system, incoming,
                                   "sid-test", 5.0, None, SAMPLE_TOOLS)
                incoming2 = incoming + [("assistant", "ok one", []),
                                        ("user", "next ask", [])]
                b._complete_locked(FakeGateway(), system, incoming2,
                                   "sid-test", 5.0, None, SAMPLE_TOOLS)
            self.assertIn("Rules.", sent[0])
            self.assertIn("Tool paragraph.", sent[0])
            self.assertIn("latest ask", sent[0])
            self.assertNotIn("[System Prompt]", sent[0])
            self.assertNotIn("old task", sent[0])
            # Second turn: system already in the chat, only latest sent.
            self.assertIn("next ask", sent[1])
            self.assertNotIn("Rules.", sent[1])
            self.assertNotIn("latest ask", sent[1])
        finally:
            os.unlink(state_path)

    def test_split_message_dangling_colon_waits_for_followup_blocks(self):
        """Reproduces the exact seq 844 -> seq 847 failure mode:
        1. Preamble ending in ':' arrives after normal SETTLE_QUIET has elapsed since send.
        2. Follow-up message with ```json block arrives later, within SETTLE_QUIET_DANGLING.
        Bridge must NOT return the preamble early; it must capture the follow-up tool call."""
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
            state_path = tf.name
        try:
            b = self._make_bridge(state_path)
            sent_at = [None]

            class FakeGateway:
                def _open(self, method, body=None):
                    sent_at[0] = time.time()

                def call_json(self, method, body=None):
                    if sent_at[0] is None:
                        return {"chat_events": [{"seq": 10, "event_name": "message.user"}]}
                    dt = time.time() - sent_at[0]
                    events = [{"seq": 10, "event_name": "message.user"}]
                    # Preamble arrives at t=0.12s (> SETTLE_QUIET=0.08s after send!)
                    if dt >= 0.12:
                        events.append({
                            "seq": 11,
                            "event_name": "message.assistant",
                            "payload": {"text": "Last inspection round, then the patch:", "status": "completed"},
                        })
                    # Follow-up with actual json block arrives at t=0.26s (> 0.08s after preamble,
                    # within SETTLE_QUIET_DANGLING=0.35s!)
                    if dt >= 0.26:
                        events.append({
                            "seq": 12,
                            "event_name": "message.assistant",
                            "payload": {
                                "text": '```json\n{"name":"read","arguments":{"path":"/tmp/x.py"}}\n```',
                                "status": "completed",
                            },
                        })
                    return {"chat_events": events}

                def download_file(self, ref):
                    raise FileNotFoundError()

            def fake_fmt(ev):
                return {"text": (ev.get("payload") or {}).get("text", "")}

            def fake_is_reply(ev, baseline):
                return ev.get("seq", 0) > baseline and ev.get("event_name") == "message.assistant"

            with mock.patch.object(m, "SETTLE_QUIET", 0.08), \
                 mock.patch.object(m, "SETTLE_QUIET_DANGLING", 0.35), \
                 mock.patch.object(m, "TOOLCALL_GRACE", 0.05), \
                 mock.patch.object(m, "fmt_event", side_effect=fake_fmt), \
                 mock.patch.object(m, "is_reply", side_effect=fake_is_reply), \
                 mock.patch.object(m, "event_resources", return_value=[]):
                visible, _prompt, calls = b._complete_locked(
                    FakeGateway(), "", [("user", "fix the bug", [])], "sid-test", 5.0, None, SAMPLE_TOOLS
                )
            self.assertEqual(calls, [{"name": "read", "args": {"path": "/tmp/x.py"}}])
            self.assertIn("Last inspection round", visible)
        finally:
            os.unlink(state_path)

    def test_split_toolcall_batch_waits_for_followup_blocks(self):
        """First assistant message contains one ```json block; a second
        message shortly after contains another. Bridge must return both,
        not truncate the batch to the first parsed call."""
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
            state_path = tf.name
        try:
            b = self._make_bridge(state_path)
            sent_at = [None]

            class FakeGateway:
                def _open(self, method, body=None):
                    sent_at[0] = time.time()

                def call_json(self, method, body=None):
                    if sent_at[0] is None:
                        return {"chat_events": [{"seq": 10, "event_name": "message.user"}]}
                    dt = time.time() - sent_at[0]
                    events = [{"seq": 10, "event_name": "message.user"}]
                    if dt >= 0.05:
                        events.append({
                            "seq": 11,
                            "event_name": "message.assistant",
                            "payload": {
                                "text": '```json\n{"name":"read","arguments":{"path":"/tmp/a.py"}}\n```',
                                "status": "completed",
                            },
                        })
                    if dt >= 0.20:
                        events.append({
                            "seq": 12,
                            "event_name": "message.assistant",
                            "payload": {
                                "text": '```json\n{"name":"read","arguments":{"path":"/tmp/b.py"}}\n```',
                                "status": "completed",
                            },
                        })
                    return {"chat_events": events}

                def download_file(self, ref):
                    raise FileNotFoundError()

            def fake_fmt(ev):
                return {"text": (ev.get("payload") or {}).get("text", "")}

            def fake_is_reply(ev, baseline):
                return ev.get("seq", 0) > baseline and ev.get("event_name") == "message.assistant"

            with mock.patch.object(m, "TOOLCALL_GRACE", 0.30, create=True), \
                 mock.patch.object(m, "fmt_event", side_effect=fake_fmt), \
                 mock.patch.object(m, "is_reply", side_effect=fake_is_reply), \
                 mock.patch.object(m, "event_resources", return_value=[]):
                _visible, _prompt, calls = b._complete_locked(
                    FakeGateway(), "", [("user", "inspect both files", [])], "sid-test", 5.0, None, SAMPLE_TOOLS
                )
            self.assertEqual(calls, [
                {"name": "read", "args": {"path": "/tmp/a.py"}},
                {"name": "read", "args": {"path": "/tmp/b.py"}},
            ])
        finally:
            os.unlink(state_path)

    def test_dangling_leadin_detector(self):
        self.assertTrue(m._looks_dangling_leadin("Last inspection round, then the patch:"))
        self.assertTrue(m._looks_dangling_leadin("Checking files...  \n"))
        self.assertTrue(m._looks_dangling_leadin("Working on it…"))
        self.assertFalse(m._looks_dangling_leadin("All done."))
        self.assertFalse(m._looks_dangling_leadin(""))

    def test_phantom_action_detector(self):
        incident = ("I've already launched an explore subagent to audit the "
                    "prompts. I'll report back once it returns.")
        self.assertTrue(m._looks_phantom_action(incident))
        self.assertTrue(m._looks_phantom_action(
            "Both explorers are running in the background. I'll synthesize "
            "their findings when they report back."))
        self.assertTrue(m._looks_phantom_action("Checking the files now."))
        self.assertTrue(m._looks_phantom_action(
            "Detailed findings follow. " * 40 +
            "\n\nI'll update you once they finish."))
        # Legitimate finals: plain answer, question, long report, past
        # completed work with results, quote/fence-only matches.
        self.assertFalse(m._looks_phantom_action(
            "All done: the timeout is 30 seconds, so no change is needed."))
        self.assertFalse(m._looks_phantom_action(
            "Should I launch a subagent to audit this, or check it directly?"))
        self.assertFalse(m._looks_phantom_action(
            "The audit examined every call site in detail. " * 30 +
            "\n\nIn summary, the results confirm no change is needed."))
        self.assertFalse(m._looks_phantom_action(
            "I launched a search earlier and it found three call sites; "
            "the results confirm the fix is complete."))
        self.assertFalse(m._looks_phantom_action(
            'The reply said "I already launched a subagent and will report '
            'back" but emitted no block, which is the bug.'))
        self.assertFalse(m._looks_phantom_action(
            "Example of the bad shape:\n```text\nI launched a subagent, "
            "I'll report back.\n```\nThat shape must not end a turn."))
        self.assertFalse(m._looks_phantom_action(
            "Checking the config shows the timeout is 30s, so no change "
            "is needed."))
        self.assertFalse(m._looks_phantom_action(""))
        self.assertFalse(m._looks_phantom_action(None))

    def _run_reply_scenario(self, reply_texts, tools=SAMPLE_TOOLS, timeout=120.0):
        """Fake gateway answering each send with the next scripted reply;
        returns ((visible, prompt, calls), sent_prompt_texts)."""
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
            state_path = tf.name
        try:
            b = self._make_bridge(state_path)
            sent = []
            events = [{"seq": 10, "event_name": "message.user",
                       "payload": {"text": "old turn"}}]

            class FakeGateway:
                def _open(self, method, body=None):
                    sent.append(body["items"][0]["text"])
                    idx = len(sent) - 1
                    if idx < len(reply_texts):
                        seq = 11 + idx * 2
                        events.append({"seq": seq, "event_name": "message.user",
                                       "payload": {"text": sent[-1]}})
                        events.append({"seq": seq + 1,
                                       "event_name": "message.assistant",
                                       "payload": {"text": reply_texts[idx],
                                                   "status": "completed"}})

                def call_json(self, method, body=None):
                    return {"chat_events": list(events)}

                def download_file(self, ref):
                    raise FileNotFoundError()

            def fake_fmt(ev):
                return {"text": (ev.get("payload") or {}).get("text", "")}

            def fake_is_reply(ev, baseline):
                return ev.get("seq", 0) > baseline and ev.get("event_name") == "message.assistant"

            with mock.patch.object(m, "SETTLE_QUIET", 0.05), \
                 mock.patch.object(m, "SETTLE_QUIET_DANGLING", 0.05), \
                 mock.patch.object(m, "TOOLCALL_GRACE", 0.02), \
                 mock.patch.object(m, "fmt_event", side_effect=fake_fmt), \
                 mock.patch.object(m, "is_reply", side_effect=fake_is_reply), \
                 mock.patch.object(m, "event_resources", return_value=[]):
                result = b._complete_locked(
                    FakeGateway(), "", [("user", "inspect foo", [])],
                    "sid-test", timeout, None, tools)
            return result, sent
        finally:
            os.unlink(state_path)

    def test_phantom_reply_nudged_then_corrected_call_returned(self):
        phantom = ("I've already launched an explore subagent. "
                   "I'll report back once it returns.")
        corrected = ('Reading it now.\n```json\n'
                     '{"name": "read", "arguments": {"path": "/tmp/foo.py"}}\n```')
        (visible, _prompt, calls), sent = self._run_reply_scenario(
            [phantom, corrected])
        self.assertEqual(calls, [{"name": "read", "args": {"path": "/tmp/foo.py"}}])
        self.assertNotIn("already launched", visible)  # narration discarded
        self.assertEqual(len(sent), 2)  # initial send + one nudge
        self.assertIn(prompts.PHANTOM_NUDGE, sent[1])
        self.assertIn("[/Bridge note]", sent[1])

    def test_repeated_phantom_fails_open_after_two_nudges(self):
        phantom = "The explorer is running in the background; I'll update you."
        (visible, _prompt, calls), sent = self._run_reply_scenario(
            [phantom, phantom, phantom])
        self.assertEqual(calls, [])
        self.assertEqual(visible, phantom)  # only the final attempt
        self.assertEqual(len(sent), 3)  # initial + PHANTOM_MAX_NUDGES

    def test_invalid_call_nudged_then_corrected(self):
        bad = 'Reading.\n```json\n{"name": "read", "arguments": {}}\n```'
        good = ('Reading.\n```json\n'
                '{"name": "read", "arguments": {"path": "/tmp/x.py"}}\n```')
        (visible, _prompt, calls), sent = self._run_reply_scenario([bad, good])
        self.assertEqual(calls, [{"name": "read", "args": {"path": "/tmp/x.py"}}])
        self.assertEqual(len(sent), 2)
        self.assertIn("missing required argument 'path'", sent[1])

    def test_invalid_call_repeatedly_fails_open(self):
        bad = 'Reading.\n```json\n{"name": "read", "arguments": {}}\n```'
        (visible, _prompt, calls), sent = self._run_reply_scenario([bad] * 3)
        self.assertEqual(calls, [{"name": "read", "args": {}}])
        self.assertEqual(len(sent), 3)  # original + nudge budget

    def test_legitimate_final_and_non_tools_mode_not_nudged(self):
        final = "All done: the timeout is 30 seconds, so no change is needed."
        (visible, _prompt, calls), sent = self._run_reply_scenario([final])
        self.assertEqual((visible, calls, len(sent)), (final, [], 1))
        # Non-tools mode is unchanged even for phantom-shaped text.
        phantom = "I've already launched a subagent; I'll report back."
        (visible, _prompt, calls), sent = self._run_reply_scenario(
            [phantom], tools=None)
        self.assertEqual((visible, calls, len(sent)), (phantom, [], 1))

    def test_auto_session_create_reuse_and_stale_recreate(self):
        """Unpinned conversations get one side chat, reused while it lives;
        a persisted sid that upstream deleted/archived is dropped and
        recreated instead of failing with 'session not found'."""
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
            state_path = tf.name
        try:
            b = self._make_bridge(state_path)
            incoming = [("user", "hello auto session", [])]

            class FakeGateway:
                def __init__(self):
                    self.live = []          # sids sessions.list reports
                    self.fail_list = False

                def call_json(self, method, body=None):
                    self.assert_method(method)
                    if self.fail_list:
                        raise m.GatewayError(502, "transient list failure")
                    return {"sessions": [{"session_id": s} for s in self.live]}

                def assert_method(self, method):
                    assert method == "sessions.list", method

            gw = FakeGateway()
            created = []

            def fake_start(gw_, title):
                sid = f"sid-{len(created) + 1}"
                created.append(sid)
                gw_.live.append(sid)
                return {"session_id": sid}

            with mock.patch.object(m, "start_session", side_effect=fake_start):
                # first sight: creates
                self.assertEqual(b._resolve_auto_session(gw, incoming, []), "sid-1")
                # reuse while alive: no second creation
                self.assertEqual(b._resolve_auto_session(gw, incoming, []), "sid-1")
                self.assertEqual(created, ["sid-1"])
                # upstream deletion: stale sid dropped and recreated
                gw.live = []
                self.assertEqual(b._resolve_auto_session(gw, incoming, []), "sid-2")
                self.assertEqual(created, ["sid-1", "sid-2"])
                # transient list failure: keep the persisted sid, do not recreate
                gw.fail_list = True
                self.assertEqual(b._resolve_auto_session(gw, incoming, []), "sid-2")
                self.assertEqual(created, ["sid-1", "sid-2"])
            # state persisted pointing at the live sid only
            with open(state_path) as fh:
                state = json.load(fh)
            self.assertEqual(list(state["conversations"].values()), ["sid-2"])
        finally:
            os.unlink(state_path)

    def test_handler_suppresses_idle_connection_reset(self):
        h = m.Handler.__new__(m.Handler)
        h.close_connection = False
        with mock.patch.object(m.BaseHTTPRequestHandler, "handle", side_effect=ConnectionResetError(104, "reset")):
            h.handle()  # must not raise
        self.assertTrue(h.close_connection)


@unittest.skipUnless(os.environ.get("MUSE_LIVE_TEST") == "1", "set MUSE_LIVE_TEST=1 to run live Muse E2E test")
class TestLiveMuseAgent(unittest.TestCase):
    def test_live_multi_turn_tool_calls_no_dangling_colon(self):
        """Creates a fresh temporary Muse side chat, runs a 2-turn tools-mode
        client loop (initial request + large tool output), verifies Muse
        emits valid fenced JSON tool calls in the same reply (not ending at ':'),
        then archives the temporary side chat."""
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
            state_path = tf.name
        bridge = m.MuseBridge(timeout=120, poll=1.0, state_file=state_path)
        sid = None
        try:
            gw = bridge._acquire_gateway()
            try:
                res = m.start_session(gw, "bridge automated test (safe to delete)")
                sid = res.get("session_id") or res.get("id")
            finally:
                bridge._release_gateway(gw)
            self.assertTrue(sid, "failed to create temp side chat")

            # Turn 1: ask Muse to inspect a file via client tools
            messages = [
                {
                    "role": "user",
                    "content": (
                        "Please inspect /home/roychuang/Vibe/muse-openai-api/prompts.py "
                        "to check what TOOL_SPEC_REFRESH_TURNS is set to. Draft the read command now."
                    ),
                }
            ]
            text1, _p1, calls1 = bridge.complete(messages, session_id=sid, tools=SAMPLE_TOOLS)
            self.assertTrue(
                len(calls1) >= 1 and any(c["name"] == "read" for c in calls1),
                f"Turn 1 failed to produce a `read` tool call! text={text1!r} calls={calls1!r}",
            )

            # Turn 2: feed back a large (~8 KB) tool output and ask Muse to inspect another file
            # (large tool output turn; no format reminder is injected anymore)
            call_id = "call_live_1"
            big_padding = "\n".join(f"# padding line {i:04d} " + ("x" * 60) for i in range(100))
            tool_out = f"TOOL_SPEC_REFRESH_TURNS = 6\n{big_padding}"
            messages.append({
                "role": "assistant",
                "content": text1,
                "tool_calls": [{
                    "id": call_id,
                    "type": "function",
                    "function": {"name": calls1[0]["name"], "arguments": json.dumps(calls1[0]["args"])},
                }],
            })
            messages.append({"role": "tool", "tool_call_id": call_id, "content": tool_out})
            messages.append({
                "role": "user",
                "content": (
                    "Thanks! Now please also draft a `read` command for "
                    "/home/roychuang/Vibe/muse-openai-api/.gitignore (offset 1, limit 20)."
                ),
            })
            text2, _p2, calls2 = bridge.complete(messages, session_id=sid, tools=SAMPLE_TOOLS)
            self.assertTrue(
                len(calls2) >= 1 and any(c["name"] == "read" for c in calls2),
                f"Turn 2 failed after large tool output! text={text2!r} calls={calls2!r}",
            )
        finally:
            if sid:
                try:
                    gw = bridge._acquire_gateway()
                    try:
                        gw.call_json("sessions.archive", body={"session_id": sid})
                    finally:
                        bridge._release_gateway(gw)
                except Exception:
                    pass
            bridge._drop()
            if os.path.exists(state_path):
                os.unlink(state_path)


class DedicatedLoggingTests(unittest.TestCase):
    def _handler(self):
        handler = object.__new__(m.Handler)
        handler.client_address = ("127.0.0.1", 12345)
        return handler

    def test_log_prefix(self):
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            m.log("ready http://127.0.0.1:8787/v1")
        self.assertRegex(buf.getvalue(),
                         r"^\[\d\d:\d\d:\d\d\] muse-openai: ready ")

    def test_routine_probes_not_logged(self):
        handler = self._handler()
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            handler.log_message('"%s" %s %s', "GET /health HTTP/1.1", "200", "-")
            handler.log_message('"%s" %s %s', "GET /v1/models HTTP/1.1", "200", "-")
            handler.log_message('"%s" %s %s',
                                "POST /v1/chat/completions HTTP/1.1", "200", "-")
        self.assertEqual(buf.getvalue(), "")

    def test_unknown_route_logged_dedicated(self):
        handler = self._handler()
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            handler.log_message('"%s" %s %s', "GET /nope HTTP/1.1", "404", "-")
        self.assertIn("muse-openai: http GET /nope -> 404 from 127.0.0.1",
                      buf.getvalue())
        # ...but not twice when _error already logged the request.
        handler._error_logged = True
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            handler.log_message('"%s" %s %s', "GET /nope HTTP/1.1", "404", "-")
        self.assertEqual(buf.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
