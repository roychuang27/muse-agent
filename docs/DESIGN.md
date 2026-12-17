# muse-ai-opencode-model — design

Thorough rewrite of `muse-openai-api`. Instead of exposing Muse as an
OpenAI-compatible endpoint (which forces the harness to resend the
system prompt and full history every turn), each harness gets a native
model client that speaks a delta-only protocol to a shared local
bridge server. Muse side chats hold the conversation state; neither
the harness nor the bridge resends previous context.

Two harnesses are supported, as peers: OpenCode (`opencode/`) and Pi
(`pi/`). They share the bridge (`bridge/`) and the harness-neutral
TypeScript in `shared/`; neither client imports from the other.

## Components

1. **Shared client code** (TypeScript, `shared/`)
   - `protocol.ts` — delta-protocol wire types and the compaction
     placeholder summary.
   - `hash.ts` — stable serialization + FNV-1a hashing for change
     detection (system/tools/message-prefix hashes).
   - `bridge-client.ts` — HTTP/SSE client for `POST /v1/turns`
     (`streamTurnEvents`, `collectTurnText`).

2. **OpenCode plugin** (TypeScript, server part, `opencode/`)
   - `src/index.ts` is a thin entry point; the implementation is
     split into small modules: `registration`, `permissions`,
     `hooks`, `delta`, `message-parts`, `title`, `language-model`.
   - Registers a custom `LanguageModelV3` for provider
     `muse-opencode`, model `muse`, via the `aisdk.sdk` hook.
   - Computes the delta for each model call: new user turn or latest
     tool-result batch, including multimodal parts.
   - Sends the OpenCode system prompt only at the start of a session
     and on change; binds the OpenCode session ID (subagents get
     their own) to a Muse side chat via the bridge.
   - Translates bridge replies (text deltas, tool calls, finish,
     usage) into AI SDK stream parts.

3. **Pi extension** (TypeScript, `pi/`)
   - `index.ts` registers provider `muse-pi`, model `muse`, via a
     custom `streamSimple`, and captures session ID/cwd from Pi
     lifecycle events. Installed by symlinking `pi/` into
     `~/.pi/agent/extensions/muse-pi`.
   - `src/pi-delta.ts` extracts the same delta from Pi message
     shapes; `src/stream.ts` adapts bridge SSE events to Pi's
     assistant-message event stream.
   - Bridge session IDs are namespaced `pi:<id>` so Pi and OpenCode
     sessions can never collide in the bridge state file.
   - Pi hides providers without configured auth, so the extension
     falls back to a dummy `apiKey: "local"` when
     `MUSE_BRIDGE_API_KEY` is unset (loopback bridge needs no key).

4. **Bridge server** (Python, stdlib-only, `bridge/`, successor to
   muse-openai-api)
   - `muse_bridge.py` is the entry point; the implementation is
     split into small single-responsibility modules under
     `bridge_pkg/`.
   - Delta protocol endpoint; no OpenAI routes. Harness-agnostic:
     both clients speak the identical contract.
   - Persists client session ID -> Muse side chat ID binding in
     `bridge/.bridge-state.json`.
   - On first turn of a session: creates a side chat, sends guideline
     + tool spec + system prompt + first user turn.
   - Later turns: sends only the delta (user turn or tool-result
     batch).
   - Parses/validates drafted tool calls (protocol v2, see
     `PROTOCOL_V2.md`), correction nudges, attachment forwarding,
     reply polling/streaming — carried over from the old bridge core.

## Requirements

Common to both harnesses:

- No previous context resent: the chatbot has its own memory system;
  the Muse side chat is the conversation state.
- System prompt sent only at the start of a session, resent once when
  it changes mid-session (hash comparison), same side chat. Forwarded
  verbatim (live A/B 2026-12-16: Muse accepts the OpenCode
  `[System Instructions]` header unmodified, so no regex rewriting).
- Inject AGENTS.md into the session's first system send, ahead of the
  harness system prompt: `~/.config/opencode/AGENTS.md` plus every
  `AGENTS.md` from `$HOME` down to the session cwd (clients pass cwd
  with the turn), deduped. Tracked by content hash (`agents_hash`)
  so a changed AGENTS.md resends even when the system text is
  unchanged. Primary sessions only.
- Follow the chat template from muse-openai-api (guideline + compact
  tool spec, named tool-result wrapping) so the agent knows drafted
  commands run in a fully controlled space with an approval gate.
  Draft encoding is protocol v2 (`PROTOCOL_V2.md`), including the
  trailing `message_end` dispatch that ends a round immediately.
- Gateway reconnect: if the Muse gateway connection is reset before
  the prompt lands (WS_SEND / connection reset), the turn retries on
  a fresh gateway (up to 3 attempts) and the idle gateway pool is
  drained, so a transient disconnect does not need a bridge restart.
- Bind client session ID <-> Muse side chat ID, persisted across
  bridge restarts. Subagent/parallel sessions each bind to their own
  fresh side chat, never the parent's room; parallel sessions must
  never collapse into one binding.
- Multimodal support: image/file parts in the delta turn forwarded as
  native Muse attachments.
- Compaction returns the placeholder summary; the bound side chat
  keeps the real context.

OpenCode-specific:

- Permissions mirror the Pi passive policy: allowed by default, only
  sensitive/dangerous patterns ask (screenshot capture, secrets,
  policy/config/system writes, sudo/pkexec, destructive actions,
  ssh/scp/curl|sh; powershell asks, doom_loop denies). Image reads
  and /tmp/opencode/ file access are allowed; screenshot capture is
  intercepted. Global OpenCode config `permissions` rules carry this
  for every agent; the muse agent carries no overrides (agent rules
  append after global rules and would win). The plugin enforces the
  same policy via a permission evaluate hook in Muse-model sessions
  under any agent; configured deny stays final.
- Title generation: the plugin's title hook sends only the first user
  request to Muse via an ephemeral generate turn (no session binding,
  no side-chat pollution) with a minimal plugin-written instruction
  to reply with a one-line summary; OpenCode's own title prompt is
  never forwarded. Result sanitized to one line; local heuristic
  fallback on any bridge failure/timeout (60 s).

Pi-specific:

- Permissions are Pi's own (`pi-permission-system`); the extension
  adds no policy of its own.

## Decisions

- Provider/model identity: `muse-opencode/muse` in OpenCode and
  `muse-pi/muse` in Pi (clean break; the old OpenAI providers stay
  available during transition).
- One shared bridge and one shared TypeScript core; per-harness code
  is only registration, delta extraction from that harness's message
  shapes, and reply-stream adaptation.
- The project directory keeps its original name
  (`muse-ai-opencode-model`) and `bridge/` keeps its path, because
  vibe-panel, the OpenCode/Pi configs, and the live bridge process
  reference them; the internal layout is what was cleaned up
  (2026-12-16: `plugin/` -> `opencode/`, shared code extracted to
  `shared/`, docs moved to `docs/`).

## Carried over from muse-openai-api (exploration report)

Reusable core: gateway pool (one muse-cli connection per in-flight
completion), chunked Noise envelope patch for large attachments,
side-chat creation/aliveness checks, reply polling with settle/phantom/
invalid-call nudge loop, prompt fitting to the 48 KB cap, compact tool
spec generation, tool-call parsing + schema validation, attachment
conversion to native Muse items, atomic JSON state file, chat
template (guideline, named/targeted tool-result wrapping with
adaptive fences).

Dropped: OpenAI message interpretation, latest-turn extraction,
conversation fingerprinting, system/tools every-6-turns refresh cadence,
model-name session encoding, OpenAI response/SSE shaping, legacy
completions route.

## Validated hook behavior (2026-12-16, OpenCode 2.5.1)

Pattern copied from the local `opencode-agy-auth` plugin and verified
with a stub model (validation fixtures have since been removed;
findings are retained here):

- Plugin registers integration + provider + model via transforms.
  Provider record: `package: aisdk:file://.../placeholder.js`,
  `activation: "enabled"` (not `"auto"` — that waits for a connection
  and the model stays unavailable), cache warming off.
- Models are created with `editor.models.set(...)` in the provider
  transform (`editor.update` on a nonexistent model is a no-op);
  model record needs `time: { released: <epoch ms> }`.
- `ctx.aisdk.hook("sdk", ...)` fires for this provider (it does not
  fire for config-defined npm providers) and supplies
  `event.sdk = { languageModel: (id) => model }`.
- `ctx.session.hook("model.request", ..., { providerID })` sets
  `x-opencode-session-id` and `x-muse-request-kind` headers; both
  reach `doStream(options.headers)`. Session binding is explicit.
- `ctx.session.hook("title", ...)` setting `input.result` skips the
  title model call entirely.
- `ctx.session.hook("retry", ...)` sets `decision = { retry: false }`
  (a replayed turn would duplicate the message in Muse).

Pi port validated live 2026-12-16: exact-reply turn and read/ls/find
tool dispatch round-trip through the same bridge; bash correctly
blocked pending Pi permission approval.

## Delta protocol (client -> bridge)

`POST /v1/turns` on the bridge (default `127.0.0.1:8788`, coexists
with muse-openai-api on 8787). Request JSON:

    {
      "protocol": 1,
      "session_id": "ses_...",          // client session ID
                                        // (Pi: "pi:<id>")
      "kind": "primary" | "generate",
      "agent": "build",
      "cwd": "/home/roychuang/Vibe/...",     // session cwd (AGENTS.md chain)
      "system": "..." | null,           // only first turn / on change;
                                        // bridge hash-dedups anyway
      "tools": [{"name", "description", "inputSchema"}] | null,
      "delta": [
        {"role": "user", "parts": [
          {"type": "text", "text": "..."},
          {"type": "file", "mediaType": "image/png",
           "filename": "x.png", "dataBase64": "..."} ]},
        {"role": "tool", "results": [
          {"toolCallId": "...", "toolName": "read",
           "target": "/path", "output": "...", "isError": false,
           "files": [{"mediaType", "filename", "dataBase64"}]} ]}
      ],
      "reset": false                    // fork/edit: new side chat
    }

Response is SSE: `text` events (`{"delta": "..."}`), a final
`tool_calls` event (`{"calls": [{"id", "name", "input"}]}`) when the
reply drafts calls, then `done` (`{"text", "finishReason", "usage",
"sideChatId", "revision"}`), or `error` (`{"message", "code"}`).

Client delta extraction (both harnesses): hash each non-system prompt
message, keep the previous prompt's hash list per session, send only
suffix user/tool messages after the longest common prefix (assistant
messages are skipped — Muse already has its replies). No client
state (new or resumed session): send system + tools + latest
user/tool batch only; the bridge binding by session ID finds the
existing side chat. Prefix mismatch (compaction/edit): send latest
turn with `reset` only when history was rewritten, not merely
compacted — the compaction hook returns a placeholder summary and
the side chat keeps the real context.

## Remaining open questions

- Fork: new side chat seeded with system + latest turn (default), or
  share the source session's room via a fork-source header.
- Cutover: retire the live muse-openai-api on 8787 once both
  dedicated clients have soaked; finish the vibe-panel delta-bridge
  tab.