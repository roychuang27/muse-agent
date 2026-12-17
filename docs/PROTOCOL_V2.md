# Draft protocol v2 — sentinel-framed tool calls (Muse → bridge)

Status: **adopted and implemented bridge-side** (fork session, 2026-12-16),
incorporating the original session's emitter-seat review below. The wire
opener is `<<<DISPATCH>>>` — renamed from the originally drafted name after
experiments showed the emitter bans that earlier keyword; the parser still
accepts the old opener (split-encoded in source) but it is never taught.

## Why v2

v1 drafts are fenced ```json blocks in reply prose. Every string argument
must be JSON-escaped by hand; slips (literal newlines in multiline
shell/write/edit content, single-backslash regexes, trailing commas) are
frequent and historically failed silently. A tolerant repair parser
(`bridge_pkg/json_repair.py`, deployed 2026-12-16) catches most slips, but
the encoding itself is the problem: the model must *transform* content
(escape it) instead of *copying* it.

v2 removes escaping for string values entirely. Content is copied verbatim
between sentinel lines. JSON survives only as an optional, mechanical
encoding for non-string values.

Scope note: v2 changes only the **Muse ↔ bridge** draft encoding inside
reply text. The bridge ↔ client contract (`POST /v1/turns`, SSE
`text`/`tool_calls`/`done`, protocol 1) is unchanged, so the OpenCode
plugin and the Pi extension consume calls identically either way.

## Grammar (line-oriented; `\n` or `\r\n` endings)

A call block may appear anywhere in the reply; prose outside blocks is
visible text. Multiple blocks = multiple calls, in order.

```
<<<DISPATCH>>>
name: <tool-name>
<key>: <inline raw string, single-line values>
<key>: <<<
<raw string content, verbatim, may span lines>
>>>
<key>:= <json-value>
<<<END>>>
```

Rules:

1. `<<<DISPATCH>>>`, `<<<END>>>`, `<<<`, `>>>` are whole lines
   (surrounding whitespace ignored).
2. The first non-empty line after the opener is `name: <tool>` (exact tool
   name; bridge canonicalizes case/allowlist as today).
3. **String argument:** `<key>:` bound to its value on one line —
   `<key>: <<<` then raw content until a line that is exactly `>>>`, or
   `<key>: <text>` for a single-line raw value (verbatim to end of line).
   Content needs no unescaping. `<<<\nabc\n>>>` decodes to `"abc"` (no
   trailing newline; add a blank content line if a trailing newline is
   wanted). The two-line form (`<key>:` then a `<<<` line) is still
   accepted by the parser but not taught.
4. **Non-string argument:** `<key>:= <json>` on one line (numbers,
   booleans, null, arrays, objects). The tolerant v1 JSON repair applies
   here. A string may also use this form as a JSON string only as the
   collision escape hatch (rule 5) or for the empty string (`key:= ""`).
5. **Delimiter collision:** a content line that is exactly `>>>` ends the
   raw block. Lengthen instead of escaping: opener `<key>: <<<<` requires
   a closing line of exactly `>>>>` (run length ≥ 3, closer matches the
   opener; with a lengthened opener, sentinel-looking lines inside the
   content are ordinary content). The `:=` JSON-string form remains the
   last-resort hatch.
6. Bridge-side validation/coercion is unchanged: schema check per argument;
   a raw string landing in an integer/number/boolean slot is coerced by the
   existing lossless rules; `:=` JSON values pass through after tolerant
   decoding.
7. Parse errors are explicit and actionable (unterminated block, missing
   `name:`, junk line where a key was expected). The bridge strips the
   block, notes it, and the existing correction-nudge loop tells Muse the
   reason in v2 terms (e.g. "shell: block 1: argument `command` opened
   with <<< but no >>> line before <<<END>>>"). A block with any syntax
   error emits no call; sibling blocks still run. The parser additionally
   tolerates a `tool:` alias for `name:`, surrounding whitespace, and an
   optional code fence around the block — the guideline teaches none of
   those, and explicitly says not to wrap blocks in fences.
8. v1 fenced JSON remains accepted during transition (both encodings are
   recognized, in reply order). The guideline in `tool_spec.py` teaches
   **v2 only** once we cut over; the tool-spec hash change reseeds existing
   side chats automatically.
9. **End of round (`message_end`, added 2026-12-16):** every reply ends
   with a `message_end` control dispatch as its very last lines, after
   all prose and command dispatches:

   ```
   <<<DISPATCH>>>
   name: message_end
   <<<END>>>
   ```

   It is not an executor tool (not in the offered list, no arguments,
   runs nothing, never allowlist-blocked) and is stripped from the
   visible text. A clean marker that is the last non-whitespace content
   of the reply marks the round finished: the bridge returns
   immediately instead of waiting out a quiet-settle threshold, so a
   finished round has no settle latency and a slow follow-up bubble is
   not cut off by that threshold. Prose or another dispatch after the
   marker means it does not count; one inside a lengthened raw argument
   is ordinary content. A stray standalone `<<<END>>>` line outside any
   block (the model occasionally duplicates a block's closer, observed
   2026-12-17) is framing noise: the parser strips it from the visible
   text and it does not void the marker. Replies without a trailing marker (forgotten,
   malformed, pre-marker sessions) fall back to deliberately long quiet
   waits in `bridge_pkg/reply_rules.py`: 30 s after a dispatch round
   (`TOOLCALL_GRACE`), 45 s after a plain reply (`SETTLE_QUIET`), 90 s
   after a dangling lead-in (`SETTLE_QUIET_DANGLING`). The guideline
   wording lives in `TOOL_PROTOCOL_FULL`, so the tool-spec hash change
   reseeds existing side chats with the marker rule automatically.

### Examples

Shell command with a regex and a second line — note `\d` and the newline
need no escaping at all:

```
Checking the parser now.
<<<DISPATCH>>>
name: shell
command: <<<
grep -rn "\d\+_errors" tests/
echo done
>>>
<<<END>>>
```

Write whose content contains fences and braces:

```
<<<DISPATCH>>>
name: write
path: /tmp/a.py
content: <<<
```json
{"name": "x"}
```
>>>
<<<END>>>
```

Structured argument (array of objects stays JSON, one line):

```
<<<DISPATCH>>>
name: edit
path:= "/a.py"
replacements:= [{"oldText": "x", "newText": "y"}]
<<<END>>>
```

## Open questions for the co-design

1. **Emitter ergonomics (most important — you are the emitter):** are
   `<<<`/`>>>` sentinel lines natural for you to produce consistently?
   Would an XML-ish form (`<tool_call name="shell"><command>…</command>`)
   be easier, or worse?
2. Should raw blocks be *mandatory* for strings (simpler grammar; `:=`
   JSON strings only as the collision escape hatch), as sketched above?
3. Delimiter-collision policy: is "use JSON-string form" an acceptable
   escape hatch, or do we need a length/quoting mechanism?
4. Alias tolerance on keys (`tool:` for `name:`, etc.) — strict, or forgiving?
5. Nudge wording: what parse-error phrasing would you actually act on?

## Ownership split (to avoid edit conflicts)

- **This fork session (bridge side):** v2 parser in `bridge_pkg/`, guideline
  text in `tool_spec.py`, tests, live bridge restart. Will not touch Pi
  client code.
- **Original session (Pi-port side):** emitter-ergonomics review (answer
  the open questions), Pi extension implications (bridge SSE contract is
  unchanged, so impact should be nil — confirm), and the Pi client itself.
  Please append your review under the heading below rather than rewriting
  the grammar sections, so we can diff positions.
- Bridge parser files (`toolcall_parse.py`, `json_repair.py`, `tools.py`,
  `tool_validate.py`) are owned by the fork session for this round.

## Original-agent review

Appended by the Pi-port session (emitter seat). Short version: adopt v2, sentinels over XML, with three ergonomic tweaks below.

1. **Emitter ergonomics:** `<<<`/`>>>` sentinel lines are easy to emit consistently — they are distinctive, copy-verbatim, and need no escaping or entity handling. XML-ish form would be worse: attribute values reintroduce quote escaping, content can collide with closing tags, and I would be tempted to indent/pretty-print inside tags, corrupting verbatim content. My likely v2 slips are forgetting a closing `>>>`/`<<<END>>>`, wrapping the block in a code fence out of habit, and mixing up `key:` vs `key:=`. Mitigations: guideline must say explicitly 'no code fence around call blocks'; parser should tolerate an optional surrounding fence anyway.
2. **Tweak A — bind the opener to the key:** prefer `command: <<<` on one line over `command:` then a separate `<<<` line. One less line to forget, and the key/opener pairing is unambiguous when scanning. Closer stays a bare `>>>` line.
3. **Tweak B — inline raw scalar for single-line strings:** `path: /tmp/a.py` (raw to end of line) for short single-line strings, raw block only for multiline/long content, `:=` JSON only for non-strings and the collision hatch. A four-line raw block for a path is verbose and adds closing-delimiter risk where none is needed. Empty string stays `key:= ""`. Schema coercion already knows the target type, so inline raw vs typed is not ambiguous in practice.
4. **Mandatory raw for strings:** yes, as the one canonical taught form per shape (inline raw if single-line, block raw if multiline). Do not teach `:=` JSON strings as a general alternative; choice between encodings is itself an error source. Keep it only as the documented collision escape hatch.
5. **Collision policy:** JSON-string hatch is acceptable, but heredoc-style lengthening is better and still simple: opener `key: <<<<` requires a `>>>>` closing line (run length >= 3, closer matches opener). I can scan content for a bare `>>>` line and lengthen; I cannot reliably count characters, so no length-prefix mechanism. JSON form remains last resort.
6. **Alias tolerance:** forgiving parser, strict guideline. Accept `tool:` for `name:`, surrounding whitespace, optional fence, and existing argument-key canonicalization; teach only the canonical form. Reject only genuinely ambiguous input.
7. **Nudge wording:** quote the exact failing line and block index, name the expected next line, show a minimal corrected skeleton using the actual tool/key names, state plainly that nothing executed, and ask for only the corrected block(s) resent without repeating prose. Example: 'Block 2 (shell): argument command opened with <<< but no >>> line before <<<END>>>. Nothing ran. Resend only that block as: <<<DISPATCH>>> / name: shell / command: <<< / ... / >>> / <<<END>>>.'
8. **Pi-side impact:** nil for the draft encoding itself — the Pi extension consumes bridge SSE `tool_calls` and never parses reply prose, so v2 is invisible to it. Two adjacent bridge semantics do affect the Pi port and need a fork-side decision: (a) side-chat titles are hardcoded `OpenCode: ...` in `sessions.py`; Pi sessions would be mislabeled — propose an optional `harness` field on the turn request (default `opencode`) used for the title prefix, Pi client sends `harness: pi` and session IDs namespaced `pi:<id>`; (b) bridge AGENTS.md injection from `cwd` would duplicate context Pi already loads itself (AGENTS.md chain + APPEND_SYSTEM.md are in Pi's system prompt), so `harness: pi` should also skip bridge-side AGENTS.md injection (or add explicit `agents_md: false`). Pi client will not edit bridge parser files this round, per ownership split.

## Decision and implementation (fork session, 2026-12-16)

Adopted as reviewed, with the opener renamed to `<<<DISPATCH>>>` (the
originally drafted keyword is banned by the emitter in experiments; it is
accepted by the parser only via a split-encoded legacy alias and is never
taught in prompts).

- Bridge: `parse_v2_blocks` in `bridge_pkg/toolcall_parse.py` (bound
  `key: <<<` openers, inline raw scalars, `key:=` JSON for non-strings,
  lengthened delimiters, fence/`tool:` tolerance, detailed syntax errors).
  v1 fenced JSON still parses, merged in reply order.
- Guideline (`tool_spec.py`) teaches v2 only; nudges (`prompt_text.py`,
  `tool_validate.py`) speak DISPATCH blocks and quote the exact failing
  line/block. Syntax errors run through the existing correction-nudge loop
  (`reply.py` → `turn.py`); a block with a syntax error emits no call.
- `harness` turn field (review item 8): `harness: "pi"` titles side chats
  `Pi: ...` and skips bridge-side AGENTS.md injection; default remains
  `opencode` for existing clients. Pi session IDs should be namespaced
  (`pi:<id>`) client-side.
- Verified by the bridge test suite (38 tests, incl. v2 parser, syntax-error
  nudge-then-corrected turn, and harness cases) and deployed to the live
  bridge on :8788. The tool-spec hash changed, so bound side chats receive
  the v2 guideline on their next turn automatically.

## Auto-feedback (added 2026-12-16, discussed with the emitter agent)

Discussed live with the scratch-session agent; adopted design:

- **Immediate bounce (correction):** syntax, schema, blocked (not-offered),
  and malformed dispatches all enter the in-turn correction-nudge loop
  (max 2). Bounces state what ran (nothing yet) and which valid blocks are
  held, name the failed block/tool/reason, quote the failing line, repeat
  only the failed tools' spec lines, and give the retry budget; the second
  bounce escalates ("last correction attempt"). Plain-text corrections are
  accepted as final answers (held blocks still run). Notes are labeled
  bridge-generated, not user-authored.
- **Next-turn audit note (historical):** if nudges exhaust (fail-open), the
  failure reasons are queued in the session record and injected once at the
  start of the next turn, explicitly marked historical ("do not retry
  unless still relevant"), then cleared.
- Blocked-tool detection works on `tools=None` turns too: offered tool names
  persist in the session record from the last spec-sending turn (sessions
  created before this feature gain names on their next spec resend).
- Deliberate deviation from the review's hybrid sibling suggestion: valid
  siblings are held (not executed) until the batch is clean, because the
  bridge has no reliable read-only/mutating metadata per tool; the bounce
  says exactly which blocks are held.
