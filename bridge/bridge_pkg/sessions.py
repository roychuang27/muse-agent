"""Persisted session -> side-chat binding: {sessions: {opencode_id: record}}."""
import json
import os
import threading

from . import muse_api  # noqa: F401  (puts muse-cli on sys.path)
from muse_cli.gateway import AuthError, GatewayError

from .common import _now_iso
from .errors import BridgeError
from .log import log


class SessionStoreMixin:
    def _session_lock(self, key):
        with self._session_locks_guard:
            return self._session_locks.setdefault(key, threading.Lock())

    def _load_state(self):
        if self.state_file:
            try:
                with open(self.state_file) as fh:
                    data = json.load(fh)
                if isinstance(data, dict) and isinstance(data.get("sessions"), dict):
                    return data
            except (OSError, ValueError):
                pass
        return {"sessions": {}}

    def _save_state_locked(self):
        """Caller holds _state_lock. Atomic tmp+replace."""
        if not self.state_file:
            return
        try:
            parent = os.path.dirname(os.path.abspath(self.state_file))
            os.makedirs(parent, exist_ok=True)
            tmp = self.state_file + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(self._state, fh, indent=2, sort_keys=True)
            os.replace(tmp, self.state_file)
        except OSError as e:
            log(f"could not save bridge state: {e}")

    def session_count(self):
        with self._state_lock:
            return len(self._state.get("sessions", {}))

    def _session_alive(self, gw, sid):
        """True confirmed alive, False gone/archived, None unknown
        (transient list failure: keep binding, do not duplicate)."""
        try:
            sessions = gw.call_json("sessions.list").get("sessions", [])
        except (GatewayError, TimeoutError):
            return None
        return any(s.get("session_id") == sid and not s.get("archived")
                   for s in sessions if isinstance(s, dict))

    def _create_side_chat(self, gw, title):
        try:
            res = self._start_session(gw, title)
        except (AuthError, GatewayError, TimeoutError) as e:
            raise BridgeError(502, f"could not create side chat: {e}",
                              "gateway_error", retryable=True) from e
        sid = res.get("session_id") or res.get("id") if isinstance(res, dict) else None
        if not sid:
            raise BridgeError(502, f"side chat creation returned no id: {res!r}",
                              "gateway_error")
        return str(sid)

    @staticmethod
    def _title(first_user, agent, kind, harness="opencode"):
        prefix = "Pi" if harness == "pi" else "OpenCode"
        snippet = " ".join(str(first_user or "").split())[:60]
        if snippet:
            return f"{prefix}: {snippet}"
        return f"{prefix}: {agent or kind or 'session'}"

    def _resolve_session(self, gw, session_id, kind, reset, first_user, agent,
                         harness="opencode"):
        """-> (side_chat_id, record|None). Primary binds session_id to a
        side chat (create / reuse / reset / stale-recreate); generate
        gets an ephemeral unbound chat. Caller holds the per-session
        lock for primary turns, so parallel subagents (distinct
        session_ids) never collapse and same-session creates never race.
        A fresh/reset/stale room clears system/tools hashes so whatever
        the plugin sent this turn is (re)sent into the new room."""
        if kind == "generate":
            sid = self._create_side_chat(gw, self._title(first_user, agent, kind, harness))
            log(f"generate side chat created {sid}")
            return sid, None
        with self._state_lock:
            rec = self._state["sessions"].get(session_id)
            rec = dict(rec) if isinstance(rec, dict) else None
        if rec and not reset:
            alive = self._session_alive(gw, rec.get("side_chat_id"))
            if alive is not False:
                return rec["side_chat_id"], rec
            log(f"side chat {rec.get('side_chat_id')} for session {session_id} "
                "no longer exists; recreating")
        sid = self._create_side_chat(gw, self._title(first_user, agent, kind, harness))
        now = _now_iso()
        new_rec = {
            "side_chat_id": sid,
            "system_hash": "",
            "tools_hash": "",
            "revision": int(rec.get("revision") or 0) if rec else 0,
            "created_at": (rec or {}).get("created_at") or now,
            "last_used_at": now,
        }
        with self._state_lock:
            self._state["sessions"][session_id] = new_rec
            self._save_state_locked()
        log(f"side chat {'reset' if reset and rec else 'created'} {sid} "
            f"session={session_id}")
        return sid, dict(new_rec)

    def _update_record(self, session_id, **fields):
        if not session_id:
            return None
        with self._state_lock:
            rec = self._state["sessions"].get(session_id)
            if not isinstance(rec, dict):
                return None
            rec.update(fields)
            rec["last_used_at"] = _now_iso()
            self._save_state_locked()
            return dict(rec)
