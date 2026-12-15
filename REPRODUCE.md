# Reproducing this setup from scratch

Goal: your muse.ai agent reachable as a local OpenAI-compatible API at
`http://127.0.0.1:8787/v1`, usable from any coding harness, curl, or any OpenAI
client. Two pieces:

1. **muse-cli** — third-party CLI for muse.ai
   ([nikships/muse-cli](https://github.com/nikships/muse-cli)); holds the
   authenticated Noise/WebSocket tunnel to your Muse VM.
2. **muse_openai.py** (this repo) — stdlib-only Python server that imports
   the installed `muse_cli` package and exposes OpenAI endpoints in front
   of it. See README.md for endpoints, model routing, and semantics.

## Prerequisites

- A muse.ai account, logged in in a local browser (auth is copied out
  of the browser — see step 2).
- Python 3.10+ and [uv](https://docs.astral.sh/uv/) (`curl -LsSf
  https://astral.sh/uv/install.sh | sh`, or your distro package).
- git.

## 1. Install muse-cli

```bash
uv tool install 'muse-cli[voice]'
muse-cli --version        # developed against v0.3.33
```

(The `voice` extra is optional; plain `uv tool install muse-cli` is enough
for the API bridge.) This puts `muse-cli` in `~/.local/bin` and its Python
package in `~/.local/share/uv/tools/muse-cli/` — that location matters in
step 3. Upgrade later with `uv tool upgrade muse-cli` or `muse-cli update`.

## 2. Authenticate muse-cli

```bash
muse-cli auth export      # copies the muse.ai login out of your browser
muse-cli status           # VM, session count, identity — should succeed
muse-cli threads          # list main + side chats and their session ids
```

If the bridge later returns `503` (muse auth), the exported cookies have
expired: re-run `muse-cli auth export`. Never commit anything auth-related;
this repo contains no credentials and needs none.

## 3. Get and run the OpenAI bridge

```bash
git clone https://github.com/roychuang27/muse-agent ~/Vibe/muse-openai-api
cd ~/Vibe/muse-openai-api
./muse-openai-api         # http://127.0.0.1:8787/v1, loopback only, no key
```

`./muse-openai-api` is a tiny launcher that runs `muse_openai.py` with
muse-cli's own uv-tool Python. Equivalently, any Python works —
`muse_openai.py` locates muse-cli's site-packages itself:

```bash
python3 ~/Vibe/muse-openai-api/muse_openai.py --help
python3 ~/Vibe/muse-openai-api/muse_openai.py --port 8000 --api-key "$(openssl rand -hex 16)"
```

Options: `--host` (default `127.0.0.1`, `$MUSE_OPENAI_HOST`), `--port`
(default `8787`, `$MUSE_OPENAI_PORT`), `--api-key` (`$MUSE_OPENAI_API_KEY`),
`--timeout` seconds to await a reply (default `300`, `$MUSE_OPENAI_TIMEOUT`),
`--poll-interval` (default `1`), `--allow-tools` (tool-brokerage allowlist,
`$MUSE_OPENAI_ALLOW_TOOLS`; see README), `--max-concurrent` (default `8`),
chat; `none` disables), `--no-auto-session`, `--state-file` (default
`.bridge-state.json` beside the script). Binding a non-loopback host
without an api key is refused.

Optional: put the launcher on your PATH, e.g.
`ln -s ~/Vibe/muse-openai-api/muse-openai-api ~/.local/bin/`.

## 4. Verify

```bash
curl http://127.0.0.1:8787/health
curl http://127.0.0.1:8787/v1/models
curl http://127.0.0.1:8787/v1/chat/completions -H 'Content-Type: application/json' \
  -d '{"model":"muse","messages":[{"role":"user","content":"hello from curl"}]}'
```

`model: "muse"` gets its own auto-created side chat per conversation
(fingerprinted and persisted in `.bridge-state.json`); `model:
"muse-main"` talks to your main chat; `model: "muse:<session_id>"`
(from `muse-cli threads`; create one with `muse-cli session-start --title x`)
talks to that side chat. Point clients at `http://127.0.0.1:8787/v1` with
any non-empty api key when no `--api-key` is set.

## 5. Configure your client

Point any OpenAI-compatible client at `http://127.0.0.1:8787/v1` with
model `muse` (tools) or `muse-main` (main chat, chat-only if the client
requests no tools). Two things to get right:

- **Dedicated side chat, not the main chat.** The bridge syncs the
  client's resent history against the Muse chat's own history; sharing
  a chat with another client makes the histories diverge. Unpinned
  `model: "muse"` auto-creates a dedicated side chat per conversation
  (fingerprinted, persisted in `.bridge-state.json`, recreated if
  deleted/archived upstream). Pinning `muse:<session_id>` still works
  but breaks when that chat is deleted.
- **Timeouts and permissions.** Muse replies can take minutes; give the
  client a generous header/chunk timeout (bridge `--timeout` defaults to
  300 s). Tool brokerage turns drafted commands into client tool calls,
  so configure the client to ask before edit/shell/subagent/web/
  outside-workspace access, and never combine with auto-approve flags.
  Optionally restrict at the bridge:
  `./muse-openai-api --allow-tools read,glob,grep,write,edit`.

## Notes / gotchas

- **Concurrency.** One Gateway connection cannot multiplex, so the
  bridge pools connections (one per in-flight completion,
  `--max-concurrent`, default 8). Same-chat requests serialize;
  different chats run in parallel. This is still a personal agent
  bridge, not a multi-tenant server.
- **Stateful sync.** OpenAI clients resend full history; the bridge diffs
  against Muse's own history and sends only the new suffix. Unpinned
  clients (`model: "muse"`) automatically get one side chat per
  conversation; don't point two clients with divergent histories at the
  same pinned chat/model id.
- **Security.** With no `--api-key`, anyone who can reach the loopback port
  can chat as you. Don't port-forward it; set `--api-key` for anything
  beyond loopback.
- **Tool brokerage is experimental** and gated by the client's permission
  layer — read the safety section in README.md before enabling tools in a
  coding harness, and never combine it with auto-approve flags.
- Logs: the server logs to stdout; redirect if you want a file
  (`./muse-openai-api >> server.log 2>&1 &`). `server.log` is gitignored.
