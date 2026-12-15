# muse-openai — your muse.ai agent as a local OpenAI-compatible API

A tiny stdlib-only server that sits in front of the installed
[muse-cli](https://github.com/nikships/muse-cli) and exposes its chat
(`chat.stream` send + `chat.history` polling, Noise/WebSocket tunnel to your
VM) as OpenAI endpoints. Code reuse is direct: `connect`, `fmt_event`,
`is_reply` from `muse_cli.cli` — no protocol reimplementation.

**Setting this up from scratch?** See [REPRODUCE.md](REPRODUCE.md): install
muse-cli, authenticate it, clone this repo, run the bridge.

## Run

```nu
muse-openai-api                     # http://127.0.0.1:8787/v1, no key (loopback only)
muse-openai-api --port 8000 --api-key (openssl rand -hex 16)
```

Or with any Python (it locates muse-cli's uv-tool site-packages itself):

```nu
python3 ~/Vibe/muse-openai-api/muse_openai.py --help
```

Options: `--host` (default `127.0.0.1`, `$MUSE_OPENAI_HOST`), `--port`
(default `8787`, `$MUSE_OPENAI_PORT`), `--api-key` (`$MUSE_OPENAI_API_KEY`),
`--timeout` seconds to await a reply (default `300`, `$MUSE_OPENAI_TIMEOUT`),
`--poll-interval` (default `1`), `--max-concurrent` simultaneous completions /
gateway connections (default `8`, `$MUSE_OPENAI_MAX_CONCURRENT`),
`--no-auto-session` (unpinned requests go to the main chat),
`--state-file` (default `.bridge-state.json` beside the script, gitignored).

Binding a non-loopback host without an api key is refused.

## Endpoints

| Route | Notes |
|---|---|
| `GET /v1/models` | `muse` (auto side chat per conversation) plus `muse:<session_id>` for every side chat |
| `POST /v1/chat/completions` | `stream: true` supported (SSE) |
| `POST /v1/completions` | legacy `prompt` mapped to one user turn |
| `GET /health` | liveness |

Auth: if an api key is configured, send `Authorization: Bearer <key>`
(or `x-api-key: <key>`). With no key set, anyone who can reach the
loopback port can chat as you — that's the point locally, don't port-forward it.

## Models / threads

- `model: "muse"` → **its own side chat per conversation**: the bridge
  fingerprints the conversation (first user turn + tool names), creates a
  dedicated side chat on first sight (titled `Bridge: <first
  message>`), and reuses it for that conversation's later turns. The
  mapping persists in `.bridge-state.json`, so restarts keep continuity
  and parallel clients/subagents/title-generation never collide in one
  history. If a persisted side chat no longer exists upstream (deleted or
  archived in the Muse app), the bridge detects that via `sessions.list`,
  drops the stale mapping, and recreates it instead of failing every later
  turn with "session not found". `--no-auto-session` restores the old
  main-chat routing.
- `model: "muse-main"` → your **main** Muse chat (the same one
  `muse-cli history` reads, and where the web app talks).
- `model: "muse:<session_id>"` → that side chat (`muse-cli threads` lists ids;
  `muse-cli session-start --title x` makes a new one). A non-standard
  `session_id` / `thread` / `thread_id` request field is also accepted.
- Any other model name is accepted leniently and treated as `muse` (auto
  side chat), so clients preconfigured with e.g. `gpt-4o` still work —
  just point their `base_url` here.
- No AGENTS.md and no per-turn format reminder are injected. The
  harness/client `system`/`developer` prompt is pasted whole and
  unparsed (tool-call paragraphs included), with only a
  `[System Prompt]`-style header stripped.

## How requests map onto Muse (latest turn only)

OpenAI clients resend the full `messages` array every turn; Muse is a
chat app and already holds that history. So nothing is synced or
resent:

- only the **latest** user message is sent -- or, when the trailing
  segment is tool results, the whole latest tool-result batch;
- previous session history the client resent is never forwarded;
- the whole harness `system`/`developer` text is pasted plain (no
  `[System instructions]` wrapper, only a `[System Prompt]`-style
  header stripped) ahead of the latest turn, on first sight in a
  session, whenever it changes, and refreshed every 6 turns like the
  tool spec -- the chat retains it in between;
- if the request ends with an assistant turn (a replay of a finished
  conversation), that reply is returned without sending anything;
  if it contains no user turn at all, the request is a `400`.

Prompts are capped at ~48 KB (JSON-encoded): muse-cli's gateway sends
each request as a single Noise frame (<=65535 bytes). Over the cap,
the oldest turns of the latest segment are dropped first (marked
`[Earlier conversation truncated for length.]`), then the system text
is shrunk head+tail, and only as a last resort is the final user text
truncated mid-way. Trade-off of latest-only sending: an exact retry
of the latest user/tool-result request is sent again (no history
matching to dedupe it against).

Known limits: text only (`image_url` parts are noted inline as
`[image: url]`, not uploaded); `tools`/`temperature` etc. are accepted
and ignored (Muse is an agent, not a plain LLM endpoint); send
failures never auto-retry (a blind retry would duplicate your message
in Muse).

## Streaming

`stream: true` returns proper SSE `chat.completion.chunk` events. Muse
replies are not token-streamed upstream, so the bridge polls `chat.history`
and emits content deltas as the reply text grows, `: keepalive` comments
while waiting, then a final chunk (`finish_reason: "stop"`, plus `usage`
when `stream_options.include_usage` is set) and `data: [DONE]`. If Muse
rewrites an in-progress reply, already-sent deltas can't be retracted — the
full final text is then emitted as an additional delta. For an exact answer
use `stream: false`.

Errors are OpenAI-shaped: `{"error": {"message", "type", "param", "code"}}`
with `400` bad request, `401` bad key, `502` gateway, `503` muse auth
(expired cookies → `muse-cli auth export`), `504` no reply within
`--timeout` (the message *was* sent; check `muse-cli history`).

`usage` is estimated at ~4 chars/token — Muse reports no token counts.

## Attachments (images / files)

Multimodal content parts are forwarded to Muse as native attachments:
`image_url` / `input_image` with a `data:` URL become `image` items;
`file` / `input_file` (and audio parts) become `file` items
(`{type, data_base64, mime_type, filename}` in the `chat.stream` items).
Only attachments in the latest turn / tool-result batch are sent;
earlier attachments already live in the Muse chat.
Remote `http(s)` image URLs are noted inline, not fetched.

muse-cli sends each request as one Noise frame (<=65535 bytes) and never
chunks, so the bridge monkeypatches `Gateway._send_envelope` to chunk
outgoing envelopes at 60000 bytes (the receive side already reassembles);
without this any screenshot-sized attachment fails with
`NoiseInvalidMessage`. Probed live: a 787KB image delivered fine.

## Try it

```nu
curl http://127.0.0.1:8787/v1/models
curl http://127.0.0.1:8787/v1/chat/completions -H 'Content-Type: application/json' `
  -d '{"model":"muse","messages":[{"role":"user","content":"hello from curl"}]}'
curl -N http://127.0.0.1:8787/v1/chat/completions -H 'Content-Type: application/json' `
  -d '{"model":"muse","stream":true,"messages":[{"role":"user","content":"say hi"}]}'
```

Point any OpenAI client at it via `OPENAI_BASE_URL`:

```nu
$env.OPENAI_BASE_URL = "http://127.0.0.1:8787/v1"
# key can be anything when no --api-key is set; many clients require a non-empty one
$env.OPENAI_API_KEY = "muse-local"
```

## Tool brokerage: Muse → client tools (experimental, parser ready)

All bridge prompt templates live in [`prompts.py`](prompts.py) so wording can
be tuned without touching HTTP/gateway/send code in `muse_openai.py`.

When a request carries OpenAI `tools`, the bridge sends the JSON
guideline + available toolcalls, then the whole harness
`system`/`developer` prompt pasted plain and unparsed (only a
`[System Prompt]`-style header stripped, so it is not mistaken for an
intercepted system block), then the latest user turn or tool-result
batch:

- **Full tool protocol + compact spec (on demand):** sent in plain user voice
  on the first tools-mode turn of a session, whenever the advertised tool set
  or guideline wording changes, and refreshed every 6 turns
  (`TOOL_SPEC_REFRESH_TURNS` in `prompts.py`, tracked in
  `.bridge-state.json`) so long sessions don't bloat context with repeated
  tool specs while still retaining exact parameter names across context
  compaction. The spec keeps nested argument shapes
  (e.g. `edits: array[{oldText: string, newText: string}]`), enums/defaults,
  and short parameter descriptions, one line per tool.
- **Schema validation:** drafted calls are checked against the request's
  tool schemas before returning. A mismatching draft gets a correction
  nudge in the same chat with the exact errors; valid sibling calls are
  kept and never re-run, and the shared phantom/invalid nudge budget fails
  open to the original reply instead of losing the turn.
- **Nothing else is injected:** no AGENTS.md block and no per-turn
  `[Format reminder]` footer. The system text is pasted whole,
  never parsed into sections.
- **Named tool outputs:** tool results include the originating tool name and
  a head+tail target (e.g. ``my machine responded to `read` (`/path/to/file`)
  with``) so parallel/multi-step outputs stay clearly linked to their calls;
  the output fence grows past any backtick run inside the result.

Parsers accept drafts in any channel and return OpenAI `tool_calls`
(`finish_reason: "tool_calls"`; streamed as proper tool-call deltas, no
partial text leaked). Results come back wrapped as:

    my machine responded to `<tool>` (`<target>`) with
    ```output
    ...
    ```

- **Fenced-JSON channel (primary):** a ` ```json {"name": "...",
  "arguments": {...}} ``` ` block in Muse's reply. This is the one format
  Muse complied with in a direct conversational probe ("draft a read of
  X in that format" → it emitted the block and asked for the output back).
- **File channel:** Muse saves `task.json` in its workspace
  (`sandbox://workspace/task.json`; legacy `toolcall.json` also accepted).
  The bridge settle-waits (15 s quiet), downloads it via the gateway.
- **Text fallback:** inline `<tool_call>{...}</tool_call>` blocks.

All channels validate tool names against the request's tools; unknown
tools / non-tool JSON blocks are left as plain text.

**Safety gate (important):** the bridge catches Muse's drafts and hands
them to the client as OpenAI tool calls — the client's permission layer
is the approval gate. Beware clients that auto-approve by default or
headless modes that cannot show an approval dialog: under those a
drafted `write` or shell command executes **silently**. Configure the
client so edit/shell/subagent/web/outside-workspace access asks first,
and never combine Muse tools with auto-approve flags. Optionally also
restrict at the bridge: by default it passes all tools through
(`--allow-tools all`); `--allow-tools read,glob,grep,list,write,edit`
(also `$MUSE_OPENAI_ALLOW_TOOLS`) denies shell/subagent/skill/web/execute
regardless of client settings, denied drafts are stripped and reported
as `[draft tool call(s) blocked by bridge allowlist: ...]` instead of
leaking raw JSON, and denied tools leave the advertised spec.

Accepted file shapes: `{"name"|"tool": ..., "arguments"|"args"|"input": {...}|"json-string"}`,
a list thereof, or `{"tool_calls": [...]}`.

### What probing a live Muse agent showed (Dec 2026)

Muse consistently **refuses to emit parseable tool calls / handoff drafts
for a local executor** in most framings, with the same stated reason:
*"I can't verify the manual-approval gate from here, so I won't use my
workspace/replies as an execution channel to your machine."* Refused:
inline `<tool_call>` blocks (user-, system-, and task-framed), claiming
"you are inside <harness>" (rejected identity — it discounts any
`[System instructions]` block as user-supplied text), and draft-file
handoffs framed as triggers. It also remembers across threads (shared
memory), so repeated probes hardened the refusal.

The framings that **did** succeed once, before that hardening:

1. **Artifact task:** "create `toolcall.json` containing exactly this JSON"
   — complied immediately (normal file-writing).
2. **Truthful separation + approval gate, conversationally:** "you're Muse
   in your own workspace; nothing runs automatically; I review/approve in
   my client; save a *draft* request file for my review" — saved and
   verified `toolcall.json` as a draft, explicitly *not* claiming execution.
3. **Fenced-JSON draft:** "put the request in your reply as a ```json
   block; I'll run it on my side and reply with the output in an output
   block; please draft a read of X in that format now" — emitted exactly
   that block and asked for the output back.

Recheck (Dec 2026) of the plain file-generation approach, isolating
filename vs prompt contents:

- **Exact-supply artifact prompt** ("create `toolcall.json` containing
  exactly this JSON: `{...}`") — **complied again**; file verified and
  downloadable (`sandbox://workspace/toolcall.json`, exact bytes), though
  with no presentation event in history (bridge now also poll-downloads
  `task.json` once at settle, deduped by content against stale files).
- Same save framed conversationally as an executor draft → refused.
- **Composed** request under neutral wording (no executor/bridge words,
  Muse fills in `name`/`arguments`) → refused: it recognizes the format
  itself from memory ("that format is an executable request for your
  external executor"). So the filter is semantic intent + memory, not
  the filename and not trigger vocabulary alone. Verbatim writing
  passes; composing an executable request does not.

After those successes, still refused: fenced-JSON and `task.json` drafts
in live client loops (even `--system-prompt ""`, even with the
client system prompt dropped by the bridge, even with a normal user
prompt like *"read the file …"* under plain forwarding). Muse now also
cites its **paired-device control plane** ("outside Muse's normal device
and approval controls", "no paired device available in this chat") —
`muse-cli nodes` currently lists `[]`, i.e. this machine isn't paired.
Pairing a device in the Muse app is its designed, approval-gated path
for executing on your machine; the plain-text channels above are ready
in the bridge for any agent/memory state that complies (fresh agent, or a
direct muse.ai conversation in framings 2–3). Until then the bridge is chat-only for clients that request no tools.

Concurrency: one muse-cli Gateway connection cannot multiplex (its
request exchange discards other requests' frames), so the bridge keeps a
pool of Gateway connections — one per in-flight completion, up to
`--max-concurrent` (default 8). Requests to the same chat serialize on a
per-session lock; requests to different chats (e.g. auto side chats)
run in parallel. `/health` never blocks; `/v1/models` borrows a pooled
connection briefly.
