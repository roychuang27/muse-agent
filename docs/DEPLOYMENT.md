# Deploying the Muse agent in OpenCode and Pi

This deploys your muse.ai agent as a native model in two coding
harnesses at once:

- OpenCode: provider `muse-opencode`, model `muse`
  (select it as `muse-opencode/muse`)
- Pi: provider `muse-pi`, model `muse`
  (select it as `muse-pi/muse`)

Both clients talk to one shared local bridge on
`http://127.0.0.1:8788`. Each harness session (OpenCode subagents
included) binds to its own Muse side chat, which holds the
conversation state, so neither client resends the system prompt or
history per turn. See `DESIGN.md` for how it works and
`PROTOCOL_V2.md` for the wire encoding.

Verified against: OpenCode v2.5.1, Pi 1.10.0, Bun 1.4.5,
muse-cli 0.3.33 (2026-12-16).

## 0. Prerequisites

- A muse.ai account and `muse-cli` installed and signed in.
  The bridge imports the muse-cli Python package, so it must run
  under muse-cli's own interpreter
  (`~/.local/share/uv/tools/muse-cli/bin/python` for a uv-tool
  install). Check with `muse-cli status`; sign in via
  `muse-cli auth --help` if needed.
- OpenCode and/or Pi installed.
- Bun, only if you want to run the client tests.

Get the code (skip if you already have the checkout):

    git clone https://github.com/roychuang27/muse-agent muse-ai-opencode-model
    cd muse-ai-opencode-model

All paths below assume this checkout; substitute your own absolute
path where shown. No `npm install` / `bun install` is needed: both
clients load TypeScript directly and import only harness APIs plus
`shared/`.

## 1. Install the bridge service (shared by both harnesses)

The bridge runs as its own systemd user service with socket
activation: systemd listens on `127.0.0.1:8788` and starts
`muse-bridge.service` on the first client connection, so Pi or
OpenCode connecting is what launches it — nothing to start by hand,
and it survives the Vibe Control Panel closing. Install:

    systemd/install.sh

That renders `systemd/muse-bridge.socket` + `muse-bridge.service`
into `~/.config/systemd/user/` (with this checkout's path and the
muse-cli interpreter baked in; override the interpreter with
`MUSE_BRIDGE_PYTHON`), creates `~/.config/muse-bridge/env`
(settings the service reads), and enables + starts the socket.
Verify:

    systemctl --user status muse-bridge.socket muse-bridge.service
    curl http://127.0.0.1:8788/health

The `curl` is itself a first connection: it starts the service.
Expect JSON with `"status": "ok"`, `"object": "muse-bridge"`.
Endpoints are `GET /health` and `POST /v1/turns` (SSE). Logs:
`journalctl --user -u muse-bridge.service -f`.

Once started the service stays up. Stopping it
(`systemctl --user stop muse-bridge.service`, or Stop in the Vibe
Control Panel Muse Bridge tab) leaves the socket listening, so the
next Pi/OpenCode connection starts it again; fully off is
`systemctl --user stop muse-bridge.socket muse-bridge.service`
(and `disable` the socket to keep it off across logins).

On the author's machine the Vibe Control Panel Muse Bridge tab
shows this service (Running / Listening / Stopped), controls it
through systemctl, tails its journal, and mirrors its settings
into `~/.config/muse-bridge/env` (port changes go to a socket
drop-in). The panel does not health-probe while only the socket is
listening, since that probe would start the service itself.

Foreground, for a first run or debugging without systemd:

    ~/.local/share/uv/tools/muse-cli/bin/python bridge/muse_bridge.py --port 8788

Keep exactly one bridge instance per port/state file — stop the
socket/service before a foreground run on the same port. Session
bindings persist in `bridge/.bridge-state.json` across restarts —
do not delete it while sessions are bound, and never commit it
(it is gitignored).

Bridge options (flags or `MUSE_BRIDGE_*` env equivalents):
`--host` (default `127.0.0.1`), `--port` (8788), `--api-key`,
`--timeout` (300s per turn), `--poll-interval`, `--allow-tools`
(default `all`; the harness permission layer is the approval
gate), `--max-concurrent` (8), `--state-file`.

Security: keep the bridge on loopback. It refuses a non-loopback
`--host` without `--api-key` / `MUSE_BRIDGE_API_KEY`; if you do
expose it, set the same key on both clients (below) and treat it
as full access to your Muse agent.

## 2. OpenCode

Edit the global config `~/.config/opencode/opencode.json`.

Add the plugin directory to `plugins` (absolute path):

    "plugins": [
      "/home/roychuang/Vibe/muse-ai-opencode-model/opencode"
    ]

Non-default bridge address or key: use the object form instead:

    {
      "package": "/home/roychuang/Vibe/muse-ai-opencode-model/opencode",
      "options": { "bridgeUrl": "http://127.0.0.1:8788", "apiKey": "..." }
    }

Note the key then sits in plaintext config; loopback needs none.

Add a dedicated agent bound to the model:

    "agents": {
      "muse": {
        "description": "Muse remote agent via the delta bridge. Drafted commands run behind OpenCode's permission gate.",
        "mode": "primary",
        "model": "muse-opencode/muse"
      }
    }

Do not put permission overrides on this agent: agent rules append
after global rules and would win. Govern access with your global
`permissions` rules instead (the author's policy mirrors Pi's
passive policy: allowed by default, only sensitive/dangerous access
asks; image reads and `/tmp/opencode/` allowed, screenshot capture
intercepted). The plugin additionally enforces that policy via a
permission `evaluate` hook in Muse-model sessions under any
agent, with configured `deny` final.

Restart OpenCode (the shared server included) so it loads the
plugin from the configured path, then pick the `muse` agent or
model `muse-opencode/muse`. Each session binds to a Muse side
chat titled `OpenCode: ...`.

## 3. Pi

Install the extension by symlink (auto-discovered, `/reload`-able):

    mkdir -p ~/.pi/agent/extensions
    ln -sfn "$PWD/pi" ~/.pi/agent/extensions/muse-pi

Or try it ad hoc without installing:

    pi -e /home/roychuang/Vibe/muse-ai-opencode-model/pi/index.ts

Restart Pi or run `/reload`, then confirm the model is listed and
select it:

    pi --list-models | grep muse-pi

Pick `muse-pi/muse` in Pi. Optionally pin it in
`~/.pi/agent/settings.json`:

    "enabledModels": ["muse-pi/muse"]

Each Pi session binds to a Muse side chat titled `Pi: ...`
(bridge session IDs namespaced `pi:<id>`). Pi permissions are
governed by Pi's own permission system, not by this extension.

Non-default bridge: set env before launching Pi —
`MUSE_BRIDGE_URL` (default `http://127.0.0.1:8788`) and
`MUSE_BRIDGE_API_KEY` (non-loopback only). No key is needed on
loopback; the extension falls back to a dummy `apiKey: "local"`
because Pi hides providers without configured auth.

## 4. Verify end to end

1. `curl http://127.0.0.1:8788/health` returns `"status": "ok"`.
2. In each harness, with the Muse model selected, send
   `Reply with exactly: ok` and expect exactly that back.
3. Ask it to read a known file (e.g. this repo's `README.md`)
   and confirm the tool call round-trips through the harness
   permission gate.
4. Check muse.ai: a new side chat (`OpenCode: ...` /
   `Pi: ...`) exists per session and holds the conversation.

Run the test suites after any code change:

    (cd opencode && bun test)
    (cd pi && bun test)
    (cd bridge && ~/.local/share/uv/tools/muse-cli/bin/python -m unittest test_muse_bridge.py)

Live bridge E2E is opt-in via `MUSE_BRIDGE_LIVE_TEST=1`.

## 5. Updating

    git pull

Then, in order, at a moment when no turn is in flight:

1. Restart the bridge (bindings survive in
   `bridge/.bridge-state.json`; a changed system-prompt/tool-spec
   hash reseeds bound side chats automatically).
2. Restart OpenCode so it reloads the plugin.
3. `/reload` Pi (or restart it) so it reloads the extension.

Never restart the bridge mid-turn for a session you care about;
in-flight turns are not resumable across a bridge restart.

## 6. Troubleshooting

- `Muse bridge unreachable at http://127.0.0.1:8788` — socket
  not listening (units not installed/enabled, or socket stopped),
  wrong port, or client `bridgeUrl` / `MUSE_BRIDGE_URL` pointing
  elsewhere. Check `systemctl --user status muse-bridge.socket`
  and `journalctl --user -u muse-bridge.service`.
- Model missing in Pi — symlink target wrong or Pi not reloaded;
  check `ls -l ~/.pi/agent/extensions/muse-pi` and
  `pi --list-models`.
- Model/agent missing in OpenCode — plugin path in `plugins`
  must be the absolute path to the `opencode/` directory, and
  OpenCode must be restarted after editing the config.
- `401` from the bridge — bridge was started with `--api-key`
  but the client has no/different key (OpenCode plugin option
  `apiKey`, Pi env `MUSE_BRIDGE_API_KEY`).
- Port already in use on socket start — a manually started
  bridge already owns 8788; stop it, then
  `systemctl --user start muse-bridge.socket`. Two bridges must
  not share one state file.
- Turns hang then time out — check muse-cli auth
  (`muse-cli status`) and bridge logs; the per-turn wait is
  `--timeout` (default 300s). A gateway reset before the prompt
  lands retries automatically (up to 3 attempts).
- A session lost its context — its binding lives in
  `bridge/.bridge-state.json`; if that file was deleted, the
  next turn binds a fresh side chat and resends prompt + tools.

## 7. Uninstall

1. OpenCode: remove the plugin entry and the `muse` agent from
   `~/.config/opencode/opencode.json`; restart OpenCode.
2. Pi: `rm ~/.pi/agent/extensions/muse-pi`; `/reload` or restart.
3. Stop the bridge service:
   `systemctl --user disable --now muse-bridge.socket muse-bridge.service`,
   then remove `~/.config/systemd/user/muse-bridge.*` and
   `~/.config/muse-bridge/` if you want the units gone.
4. Bound Muse side chats remain on muse.ai; delete them with
   `muse-cli session-delete <id>` (`muse-cli threads` lists IDs)
   if you want them gone.