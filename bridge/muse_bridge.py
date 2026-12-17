#!/usr/bin/env python3
"""Delta-protocol bridge: OpenCode/Pi clients <-> muse.ai agent (via muse-cli).

    GET  /health
    POST /v1/turns    (SSE: text / tool_calls / done / error events)

The plugin sends only the delta per turn (new user turn or tool-result
batch, system prompt and tool spec only on first turn / hash change);
the Muse side chat bound to the client session_id holds all prior
context. See ../docs/DESIGN.md for the protocol. Adapted from
muse-openai-api (gateway pool, chunked Noise envelope, reply polling
with settle/phantom/invalid-call nudges, 48 KB prompt fitting, fenced
JSON tool-call parsing + schema validation, attachment conversion,
atomic state file); the OpenAI surface, fingerprinting, latest-turn
extraction and refresh cadence are dropped.

Stdlib only, on top of the installed muse-cli package. Binds 127.0.0.1
by default; non-loopback requires --api-key (Bearer or x-api-key).
Supports systemd socket activation: when LISTEN_FDS/LISTEN_PID say a
listening socket was passed on fd 3 (see ../systemd/), that socket is
served instead of binding --host/--port, so the first client
connection (Pi/OpenCode) starts the service.
"""
import argparse
import os
import socket
import sys
from http.server import ThreadingHTTPServer
from pathlib import Path  # noqa: F401  (tests use m.Path)

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import bridge_pkg  # noqa: E402,F401  (applies the chunked-send patch)
from bridge_pkg.agents_md import load_agents_blocks  # noqa: F401
from bridge_pkg.common import LOOPBACK, MAX_PROMPT_BYTES, PROTOCOL, _now_iso, _sha, safe_delta, usage  # noqa: F401
from bridge_pkg.delta import _attachment_item, _file_part, _output_text, parse_delta  # noqa: F401
from bridge_pkg.errors import BridgeError, BridgeTimeout, ClientGone  # noqa: F401
from bridge_pkg.fitting import build_prompt, build_prompt_fitted  # noqa: F401
from bridge_pkg.gateway_patch import _chunked_send_envelope  # noqa: F401
from bridge_pkg.gateway_pool import GatewayPoolMixin  # noqa: F401
from bridge_pkg.http_server import Handler, sse_frame  # noqa: F401
from bridge_pkg.log import _LOG_LOCK, log  # noqa: F401
from bridge_pkg.prompt_text import BRIDGE_NOTE_END, BRIDGE_NOTE_START, MIDDLE_TRUNCATED_NOTE, PHANTOM_NUDGE, SYSTEM_TRUNCATED_NOTE, TOOL_RESULT_NAMED, TOOL_RESULT_PLAIN, TOOL_RESULT_TARGETED, TRUNCATED_EARLIER_NOTE, _TARGET_KEYS, extract_call_target, format_tool_result, phantom_nudge_section  # noqa: F401
from bridge_pkg.reply import ReplyMixin  # noqa: F401
from bridge_pkg.reply_rules import FILE_GRACE, PHANTOM_MAX_NUDGES, PHANTOM_MIN_REMAINING, SETTLE_QUIET, SETTLE_QUIET_DANGLING, TOOLCALL_GRACE, TOOLCALL_PATH_SUFFIXES, _PHANTOM_COMPLETED_RE, _PHANTOM_OPENING_RE, _PHANTOM_STRONG_RES, _looks_dangling_leadin, _looks_phantom_action, _reply_relation  # noqa: F401
from bridge_pkg.sessions import SessionStoreMixin  # noqa: F401
from bridge_pkg.tool_spec import TOOL_PROTOCOL_FULL, _dummy_value, _param_spec, _schema_type, _short_text, compact_tool_spec, example_call, example_call_v2, tool_parts, tool_protocol_section  # noqa: F401
from bridge_pkg.tool_validate import _type_ok, _validate_args, invalid_call_nudge_section, validate_tool_calls  # noqa: F401
from bridge_pkg.toolcall_parse import _CLOSE_TAG, _JSON_DECODER, _LANG_RE, _OPEN_RE, _V2_END, _V2_OPEN, _consume_closers, _consume_openers, _fence_lang_end, _looks_like_tool_call, _skip_ws, parse_reply_drafts, parse_text_toolcalls, parse_text_toolcalls_detailed, parse_v2_blocks  # noqa: F401
from bridge_pkg.tools import ARGS_KEYS, DEFAULT_ALLOW_TOOLS, _call_name, _norm_call, canonical_tool_name, normalize_tools, parse_tool_file, tools_hash  # noqa: F401
from bridge_pkg.turn import MuseBridge  # noqa: F401


def make_server(host, port, *, api_key=None, environ=None, listen_fd=3):
    """Return (server, socket_activated).

    With systemd socket activation the listening socket arrives on
    fd 3 and systemd, not this process, owns the bind; the socket's
    own address is authoritative and --host/--port are ignored.
    Otherwise bind (host, port) directly. Either way a non-loopback
    address without an API key is refused.
    """
    env = os.environ if environ is None else environ
    try:
        listen_fds = int(env.get("LISTEN_FDS", "0"))
        listen_pid = int(env.get("LISTEN_PID", "0"))
    except ValueError:
        listen_fds, listen_pid = 0, 0
    if listen_fds >= 1 and listen_pid in (0, os.getpid()):
        sock = socket.socket(fileno=listen_fd)
        sock.setblocking(True)
        address = sock.getsockname()
        if address[0] not in LOOPBACK and not api_key:
            sock.close()
            raise SystemExit(
                f"socket-activated address {address[0]} is not loopback "
                "but no --api-key / MUSE_BRIDGE_API_KEY is set; refusing "
                "to expose your Muse agent unauthenticated")
        server = ThreadingHTTPServer(address[:2], Handler,
                                     bind_and_activate=False)
        server.socket.close()  # placeholder from __init__; use inherited
        server.socket = sock
        server.server_address = address
        return server, True
    if host not in LOOPBACK and not api_key:
        raise SystemExit(
            "--host is not loopback but no --api-key / "
            "MUSE_BRIDGE_API_KEY is set; refusing to expose your Muse "
            "agent unauthenticated")
    return ThreadingHTTPServer((host, port), Handler), False


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Delta-protocol bridge in front of your muse.ai agent (via muse-cli).")
    ap.add_argument("--host", default=os.environ.get("MUSE_BRIDGE_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int,
                    default=int(os.environ.get("MUSE_BRIDGE_PORT", "8788")))
    ap.add_argument("--api-key", default=os.environ.get("MUSE_BRIDGE_API_KEY"),
                    help="require this Bearer/x-api-key key (default: $MUSE_BRIDGE_API_KEY)")
    ap.add_argument("--timeout", type=float,
                    default=float(os.environ.get("MUSE_BRIDGE_TIMEOUT", "300")),
                    help="seconds to wait for Muse's reply per turn (default 300)")
    ap.add_argument("--poll-interval", type=float,
                    default=float(os.environ.get("MUSE_BRIDGE_POLL_INTERVAL", "1.0")),
                    help="history poll seconds (default 1)")
    ap.add_argument("--allow-tools",
                    default=os.environ.get("MUSE_BRIDGE_ALLOW_TOOLS", "all"),
                    help="comma-separated tool names Muse may draft (default 'all'; "
                         "the client's permission layer is the approval gate)")
    ap.add_argument("--max-concurrent", type=int,
                    default=int(os.environ.get("MUSE_BRIDGE_MAX_CONCURRENT", "8")),
                    help="max simultaneous turns / gateway connections (default 8)")
    ap.add_argument("--state-file",
                    default=os.environ.get(
                        "MUSE_BRIDGE_STATE_FILE",
                        os.path.join(_SCRIPT_DIR, ".bridge-state.json")),
                    help="session->side-chat binding state "
                         "(default: .bridge-state.json beside this script)")
    args = ap.parse_args(argv)
    allow_tools = None if args.allow_tools.strip().lower() == "all" else {
        x.strip() for x in args.allow_tools.split(",") if x.strip()}
    try:
        server, socket_activated = make_server(
            args.host, args.port, api_key=args.api_key)
    except SystemExit as exc:
        ap.error(str(exc))
    server.bridge = MuseBridge(timeout=args.timeout, poll=args.poll_interval,
                               allow_tools=allow_tools,
                               max_concurrent=args.max_concurrent,
                               state_file=args.state_file)
    server.api_key = args.api_key
    bound_host, bound_port = server.server_address[:2]
    log(f"ready http://{bound_host}:{bound_port}/v1/turns "
        f"{' (systemd socket-activated)' if socket_activated else ''} "
        f"auth={'bearer key' if args.api_key else 'none (loopback only)'} "
        f"timeout={args.timeout:.0f}s poll={args.poll_interval:g}s "
        f"tools={'all' if allow_tools is None else ','.join(sorted(allow_tools))} "
        f"max-concurrent={args.max_concurrent} state={args.state_file}")
    log("endpoints: GET /health, POST /v1/turns (health probes are not logged)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        log("shutting down")
        server.bridge._drop()
        server.server_close()


if __name__ == "__main__":
    main()
