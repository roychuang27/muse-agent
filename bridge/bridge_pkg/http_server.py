"""HTTP / SSE surface: GET /health, POST /v1/turns."""
import json
import time
import uuid
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse

from .common import PROTOCOL
from .errors import BridgeError, BridgeTimeout, ClientGone
from .log import log


def sse_frame(event, obj):
    return f"event: {event}\ndata: {json.dumps(obj, ensure_ascii=False)}\n\n".encode()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "muse-bridge/1.0"

    def handle(self):
        try:
            super().handle()
        except (ConnectionResetError, BrokenPipeError):
            self.close_connection = True

    @property
    def bridge(self):
        return self.server.bridge

    def log_message(self, fmt, *args):
        request = str(args[0]) if args else ""
        parts = request.split()
        path = (urlparse(parts[1]).path.rstrip("/") or "/") if len(parts) > 1 else ""
        if path in ("/", "/health", "/v1/turns"):
            return
        if getattr(self, "_error_logged", False):
            return
        status = str(args[1]) if len(args) > 1 else "-"
        if len(parts) >= 2:
            log(f"http {parts[0]} {path} -> {status} from {self.address_string()}")
        else:
            log(f"http {fmt % args} from {self.address_string()}")

    def _send_json(self, status, obj):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _error_json(self, status, message, code):
        self._error_logged = True
        route = f"{getattr(self, 'command', '?')} {urlparse(getattr(self, 'path', '')).path or '/'}"
        log(f"error {status} {route}: {message}")
        self._send_json(status, {"error": {"message": str(message), "code": code}})

    def _authorized(self):
        key = self.server.api_key
        if not key:
            return True
        auth = self.headers.get("Authorization", "")
        return (auth == f"Bearer {key}" or self.headers.get("x-api-key") == key
                or auth.removeprefix("Bearer ").strip() == key)

    def _body_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            return json.loads(raw or b"{}")
        except ValueError:
            raise BridgeError(400, "request body is not valid JSON", "invalid_request")

    def _sse_start(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

    def _sse_write(self, data_bytes):
        try:
            self.wfile.write(b"%x\r\n%s\r\n" % (len(data_bytes), data_bytes))
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError) as e:
            raise ClientGone() from e

    def _sse_event(self, event, obj):
        self._sse_write(sse_frame(event, obj))

    def _sse_end(self):
        try:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path in ("/health", "/"):
            bridge = self.bridge
            allow = bridge.allow_tools
            self._send_json(200, {
                "status": "ok", "object": "muse-bridge", "protocol": PROTOCOL,
                "endpoints": ["/v1/turns"],
                "auth_required": bool(self.server.api_key),
                "uptime_s": max(0, int(time.time() - bridge.started_at)),
                "max_concurrent": bridge.max_concurrent,
                "timeout_s": bridge.timeout,
                "allow_tools": "all" if allow is None else sorted(allow),
                "sessions": bridge.session_count(),
            })
        else:
            self._error_json(404, f"unknown route {path}", "not_found")

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/")
        if path != "/v1/turns":
            return self._error_json(404, f"unknown route {path}", "not_found")
        if not self._authorized():
            return self._error_json(401, "invalid api key", "unauthorized")
        try:
            req = self._body_json()
        except BridgeError as e:
            return self._error_json(e.status, e, e.code)
        self._turn(req)

    def _turn(self, req):
        started_at = time.monotonic()
        kind = str(req.get("kind") or "primary") if isinstance(req, dict) else "?"
        session_id = req.get("session_id") if isinstance(req, dict) else None
        tools_req = req.get("tools") if isinstance(req, dict) else None
        log(f"turn start kind={kind} session={session_id or '-'} "
            f"agent={(req.get('agent') if isinstance(req, dict) else None) or '-'} "
            f"tools={len(tools_req) if isinstance(tools_req, list) else '-'} "
            f"reset={bool(req.get('reset')) if isinstance(req, dict) else False}")
        self._sse_start()
        streamed = []

        def on_delta(suffix):
            if suffix is None:
                self._sse_write(b": keepalive\n\n")
            elif suffix:
                streamed.append(suffix)
                self._sse_event("text", {"delta": suffix})

        try:
            result = self.bridge.complete_turn(req, on_delta=on_delta)
        except ClientGone:
            log(f"turn client-gone kind={kind} session={session_id or '-'} "
                f"elapsed={time.monotonic() - started_at:.1f}s")
            return
        except BridgeTimeout as e:
            log(f"turn timeout kind={kind} session={session_id or '-'} "
                f"partial_chars={len(e.partial)} "
                f"elapsed={time.monotonic() - started_at:.1f}s")
            try:
                if e.partial and not streamed:
                    self._sse_event("text", {"delta": e.partial})
                self._sse_event("error", {"message": str(e), "code": e.code})
            except ClientGone:
                pass
            self._sse_end()
            return
        except BridgeError as e:
            log(f"turn error kind={kind} session={session_id or '-'} "
                f"status={e.status} code={e.code}: {e}")
            try:
                self._sse_event("error", {"message": str(e), "code": e.code})
            except ClientGone:
                pass
            self._sse_end()
            return
        except Exception as e:
            log(f"turn error kind={kind} session={session_id or '-'} "
                f"status=500 internal: {e}")
            try:
                self._sse_event("error", {"message": f"internal bridge error: {e}",
                                          "code": "server_error"})
            except ClientGone:
                pass
            self._sse_end()
            return
        try:
            text = result["text"]
            sent = "".join(streamed)
            if text and not sent:
                self._sse_event("text", {"delta": text})
            elif text.startswith(sent) and text[len(sent):]:
                self._sse_event("text", {"delta": text[len(sent):]})
            elif sent and text != sent:
                # Rewritten mid-stream: final text is authoritative in done.
                pass
            if result["calls"]:
                self._sse_event("tool_calls", {"calls": [
                    {"id": f"call_{uuid.uuid4().hex[:24]}",
                     "name": c["name"], "input": c["args"]}
                    for c in result["calls"]]})
            self._sse_event("done", {
                "text": text,
                "finishReason": result["finish_reason"],
                "usage": result["usage"],
                "sideChatId": result["side_chat_id"],
                "revision": result["revision"],
            })
        except ClientGone:
            pass
        self._sse_end()
        log(f"turn done kind={kind} session={session_id or '-'} "
            f"finish={result['finish_reason']} "
            f"calls={[c['name'] for c in result['calls']]} "
            f"side_chat={result['side_chat_id']} revision={result['revision']} "
            f"prompt_chars={len(result['prompt'])} reply_chars={len(result['text'])} "
            f"elapsed={time.monotonic() - started_at:.1f}s")
