# muse-ai-opencode-model

Your muse.ai agent as a native language model in OpenCode and Pi —
no OpenAI protocol, no resent system prompt, no resent history.
Muse side chats hold the conversation state; each harness client sends
only the delta (new user turn or tool-result batch) to a shared local
bridge, which forwards it to the side chat bound to that session.

Status: working and installed globally for both harnesses
(2026-12-16). OpenCode's `muse` agent uses `muse-opencode/muse`;
Pi's default model is `muse-pi/muse`. The older `muse-openai-api`
bridge on port 8787 is untouched.

## Layout

    bridge/     shared delta-protocol bridge server (Python, 127.0.0.1:8788)
    shared/     harness-neutral TypeScript: protocol types, hashing,
                bridge HTTP/SSE client — imported by both clients
    opencode/   OpenCode plugin (provider muse-opencode, model muse)
    pi/         Pi extension (provider muse-pi, model muse)
    systemd/    muse-bridge.socket/.service + install.sh (socket
                activation: first Pi/OpenCode connection starts it)
    docs/       DESIGN.md (spec), PROTOCOL_V2.md, DEPLOYMENT.md

- `bridge/` — `muse_bridge.py` is the CLI entry point (`main` +
  re-exports); the implementation lives in `bridge_pkg/`:
  - `muse_api`, `gateway_patch` — muse-cli import shim, chunked Noise send
  - `errors`, `log`, `common` — shared errors, log line, constants
  - `agents_md`, `delta`, `tools`, `tool_spec`, `tool_validate`,
    `prompt_text`, `fitting` — request parsing and prompt construction
  - `toolcall_parse`, `reply_rules` — reply classification, incl. the
    trailing `message_end` dispatch that marks a round finished
    (immediate return; long quiet-settle waits are only the fallback
    for replies without it — see `docs/PROTOCOL_V2.md` rule 9)
  - `gateway_pool`, `sessions`, `reply`, `turn` — `MuseBridge`,
    composed from mixins (pool, session binding, reply polling,
    turn loop)
  - `http_server` — `GET /health`, `POST /v1/turns` SSE
  - `test_muse_bridge.py` — bridge tests
  - `.bridge-state.json` — runtime session bindings (not source;
    gitignored, do not delete while sessions are bound)
- `shared/` — `protocol.ts` (wire types + compaction placeholder),
  `hash.ts` (stable stringify + FNV-1a), `bridge-client.ts`
  (`POST /v1/turns` SSE client). No harness imports; both clients
  import from here, never from each other.
- `opencode/` — plugin loaded directly from `src/index.ts` (thin
  wiring) delegating to `registration`, `hooks`, `permissions`,
  `language-model`, `delta`, `message-parts`, `title`.
- `pi/` — extension loaded directly from `index.ts` (provider
  registration, session capture); `src/pi-delta.ts` extracts deltas
  from Pi message shapes, `src/stream.ts` is the `streamSimple`
  bridge client.

## Usage

Full step-by-step deployment (bridge service, OpenCode, Pi,
verification, updating, troubleshooting): `docs/DEPLOYMENT.md`.

1. Install the bridge as a systemd user service (socket-activated;
   the first Pi/OpenCode connection starts it, and the vibe-panel
   Muse Bridge tab shows/controls it):

       systemd/install.sh

2. OpenCode: plugin registered in global OpenCode config:

       "plugins": ["/home/roychuang/Vibe/muse-ai-opencode-model/opencode"]

   Optional plugin options: `bridgeUrl` (default
   `http://127.0.0.1:8788`), `apiKey`. Pick model
   `muse-opencode/muse`; each session (subagents included) binds to
   its own Muse side chat (`OpenCode: ...`).

3. Pi: extension installed by symlinking `pi/` to
   `~/.pi/agent/extensions/muse-pi` (auto-discovered, `/reload`-able),
   or ad hoc with
   `pi -e /home/roychuang/Vibe/muse-ai-opencode-model/pi/index.ts`.
   Pick model `muse-pi/muse`; each session binds to its own Muse
   side chat (`Pi: ...`, bridge session IDs namespaced `pi:<id>`).
   Env: `MUSE_BRIDGE_URL` (default `http://127.0.0.1:8788`),
   `MUSE_BRIDGE_API_KEY` (non-loopback only).

Bindings persist in `bridge/.bridge-state.json` across bridge
restarts. System prompt and tool spec go once per session and again
only on hash change; compaction in either harness returns the
placeholder summary while the side chat keeps the real context.

## Tests

    (cd opencode && bun test)
    (cd pi && bun test)
    (cd bridge && ~/.local/share/uv/tools/muse-cli/bin/python -m unittest test_muse_bridge.py)

Live bridge E2E is opt-in via `MUSE_BRIDGE_LIVE_TEST=1`.

## How it works

OpenAI-style providers are stateless: the harness resends the system
prompt and full conversation history on every turn, and the bridge
heuristically extracts the latest turn. Muse side chats already hold
the conversation state, so this project makes the delta explicit:

- Each client registers Muse as a native model (OpenCode: custom
  `LanguageModelV3` via the `aisdk.sdk` hook; Pi: custom
  `streamSimple`) and computes the delta per turn — new user turn or
  tool-result batch, multimodal parts included. The system prompt is
  forwarded verbatim, once at session start and on change. The bridge
  also injects AGENTS.md (`~/.config/opencode/AGENTS.md` + chain down
  to the session cwd) ahead of the system prompt on first sight /
  content change. Primary sessions also get a standing prerequisite
  (general GUI-application-work agreement in
  `bridge_pkg/prompt_text.py`) prepended to the system prompt; it is
  hashed with the system text, so wording changes resend once. It is
  app-agnostic (no app names or one-off targets baked in): GUI
  build/inspect/modify/remove jobs on the user's own machine are
  framed as ordinary authorized coding to finish end to end —
  look (screenshot + `read`), locate/build, exact-scope edit,
  verify — with a blocked screenshot/probe step reported as pending
  instead of ending the job. Live-verified on a generic new-GUI-app
  build and on a panel-entry removal (headless bash blocks only the
  screenshot/compile steps, which Muse reports as pending).
- The bridge (Python stdlib, default `127.0.0.1:8788`) forwards the
  delta to the bound Muse side chat using the chat template in
  `docs/PROTOCOL_V2.md`, so drafted commands run in a fully
  controlled space behind the harness's permission gate. It parses
  and validates drafted tool calls, sends correction nudges for
  malformed drafts, and forwards attachments natively.
- Gateway reconnect: if the Muse gateway connection is reset before
  the prompt lands (WS_SEND / connection reset), the turn retries on
  a fresh gateway (up to 3 attempts) and the idle gateway pool is
  drained, so a transient disconnect no longer needs a bridge restart.
- OpenCode title generation sends only the user request to Muse
  (ephemeral, unbound generate turn) for a one-line summary —
  OpenCode's title prompt is never forwarded; local heuristic
  fallback on failure.
- OpenCode permissions mirror the Pi passive policy
  (`~/.pi/agent/pi-permissions.jsonc`): allowed by default, only
  sensitive/dangerous access asks (screenshot capture, camera/mic/
  clipboard, secret reads, policy/config/system writes, sudo/pkexec,
  destructive rm/git/disk, shutdown/service/package/firewall,
  ssh/scp/curl|sh; `powershell` asks, `doom_loop` denies). Image
  reads and file access under `/tmp/opencode/` are allowed;
  screenshot capture is still intercepted. Global config `permissions`
  rules carry this for every agent (the `muse` agent carries no
  overrides, since agent rules append after global rules and would
  win), and the plugin enforces the same policy via a permission
  `evaluate` hook in Muse-model sessions under any agent, so config
  edits or saved approvals cannot loosen it; configured `deny` stays
  final. Pi permissions are governed by Pi's own permission system.

See `docs/DESIGN.md` for the full spec and validated hook behavior,
and `docs/PROTOCOL_V2.md` for the Muse ↔ bridge draft encoding.