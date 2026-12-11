"""Castle Danger Link client: talk to the Castle Danger plugins in the DAW.

The plugins already link to each other (see CDLink.h in each plugin): the first
one to load listens on 127.0.0.1:47391 as the hub, the rest connect to it, and
the hub relays every message to everyone. Each linked plugin reports its
controls 4 times a second ("status") and applies "set" messages exactly as if
its knobs were turned (the DAW sees it; undo and automation work). A plugin
with REBEL on, or a locked section, ignores what it keeps locked.

Overlord joins as a client only (it never becomes the hub) with kind
"overlord". It never sends "status", so The Master doesn't count it as a
plugin in the chain.

Wire format (JUCE InterprocessConnection): 4-byte magic 0xCDA51701 and 4-byte
payload length, both little-endian, then the UTF-8 JSON payload.
"""

from __future__ import annotations

import json
import logging
import socket
import struct
import threading
import time
import uuid

log = logging.getLogger("overlord.cdlink")

PORT = 47391
MAGIC = 0xCDA51701
PROTOCOL = 1
STALE_S = 3.0

PLUGIN_NAMES = {
    "master": "The Master", "servant": "The Servant", "freak": "The Freak", "lowblow": "Low Blow",
    "flatliner": "Flatliner", "dominatrix": "Dominatrix", "chopshop": "Cutthroat", "deadair": "Dead Air",
}


def encode(payload: dict) -> bytes:
    data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return struct.pack("<II", MAGIC, len(data)) + data


class Peer:
    def __init__(self, pid: str, kind: str):
        self.id = pid
        self.kind = kind
        self.name = PLUGIN_NAMES.get(kind, kind)
        self.version = ""
        self.params: dict = {}
        self.extra: dict = {}
        self.seen = time.time()

    def summary(self, with_params: bool = True) -> dict:
        out = {
            "id": self.id,
            "plugin": self.name,
            "kind": self.kind,
            "version": self.version,
            "track": (self.extra or {}).get("track") or None,
            "role": (self.extra or {}).get("role") or None,
            "rebel": bool(self.params.get("rebel", 0) >= 0.5) if "rebel" in self.params else None,
        }
        if with_params:
            out["params"] = {k: (round(v, 3) if isinstance(v, float) else v) for k, v in self.params.items()}
            # every short status value the plugin reports (e.g. Low Blow's sidechain / kickSeconds),
            # plus The Servant's clean-up summaries; big measurement arrays are left out
            extra = {k: v for k, v in (self.extra or {}).items()
                     if k not in ("track", "role") and v not in ("", None)
                     and (isinstance(v, (bool, int, float)) or (isinstance(v, str) and len(v) < 300)
                          or k in ("noise", "sib"))}
            if extra:
                out["status"] = extra
        return out


class CDLink:
    def __init__(self, port: int = PORT):
        self.port = port
        self.id = "overlord-" + uuid.uuid4().hex[:6]
        self.peers: dict[str, Peer] = {}
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self.replies: dict[str, dict] = {}  # last "applied" per peer id
        self.master_replies: dict[str, dict] = {}  # last master-report / master-result
        self.sock: socket.socket | None = None
        self.connected = False
        self.last_error: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="cdlink", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                s = socket.create_connection(("127.0.0.1", self.port), timeout=1.0)
            except OSError as exc:
                self.connected = False
                self.last_error = f"no Castle Danger plugin is open ({exc.__class__.__name__})"
                self._stop.wait(1.0)
                continue
            s.settimeout(None)
            self.sock = s
            self.connected = True
            self.last_error = None
            log.info("joined Castle Danger Link on port %d", self.port)
            try:
                self.send({"type": "hello"})
                self._read(s)
            except OSError as exc:
                self.last_error = f"link dropped: {exc}"
            finally:
                self.connected = False
                try:
                    s.close()
                except OSError:
                    pass
            self._stop.wait(0.5)  # the hub may be moving to another plugin; reconnect

    def _read(self, s: socket.socket) -> None:
        buf = b""
        while not self._stop.is_set():
            chunk = s.recv(65536)
            if not chunk:
                raise ConnectionError("hub closed the connection")
            buf += chunk
            while len(buf) >= 8:
                magic, size = struct.unpack("<II", buf[:8])
                if magic != MAGIC:
                    raise ConnectionError("unexpected data on the Castle Danger Link port")
                if len(buf) < 8 + size:
                    break
                payload, buf = buf[8:8 + size], buf[8 + size:]
                try:
                    self._handle(json.loads(payload.decode("utf-8", "replace")))
                except ValueError:
                    continue

    # --------------------------------------------------------------- messages
    def send(self, msg: dict, to: str = "*") -> None:
        msg = dict(msg, **{"from": self.id, "kind": "overlord", "to": to, "protocol": PROTOCOL})
        if not self.sock or not self.connected:
            raise RuntimeError(self.last_error or "not connected to the Castle Danger Link")
        self.sock.sendall(encode(msg))

    def _handle(self, m: dict) -> None:
        if not isinstance(m, dict) or m.get("protocol") != PROTOCOL:
            return
        to = m.get("to", "*")
        if to not in ("*", self.id):
            return
        pid, kind, mtype = m.get("from", ""), m.get("kind", ""), m.get("type", "")
        if not pid or kind == "overlord":
            return
        with self.lock:
            if mtype in ("master-report", "master-result") and to == self.id:
                self.master_replies[mtype] = m
                self.changed.notify_all()
                return
            if mtype == "bye":
                self.peers.pop(pid, None)
            elif mtype in ("status", "applied"):
                p = self.peers.get(pid) or Peer(pid, kind)
                self.peers[pid] = p
                p.seen = time.time()
                if mtype == "status":
                    p.name = m.get("name", p.name)
                    p.version = m.get("version", p.version)
                    if isinstance(m.get("extra"), dict):
                        p.extra = m["extra"]
                if isinstance(m.get("params"), dict):
                    p.params = m["params"]
                if mtype == "applied" and to == self.id:
                    self.replies[pid] = m
            self.changed.notify_all()

    # ------------------------------------------------------------------ API
    def plugins(self) -> list[Peer]:
        now = time.time()
        with self.lock:
            for pid in [k for k, p in self.peers.items() if now - p.seen > STALE_S]:
                self.peers.pop(pid)
            return sorted(self.peers.values(), key=lambda p: (p.kind != "master", p.name, (p.extra or {}).get("track") or ""))

    def refresh(self, wait: float = 0.6) -> None:
        if self.connected:
            self.send({"type": "hello"})
            time.sleep(wait)

    def find(self, target: str) -> Peer:
        """target: a plugin id, a track name (The Servant reports its track), or a plugin
        name/kind when only one of it is open."""
        t = target.strip().lower()
        peers = self.plugins()
        if not peers:
            raise LookupError(self.last_error or "no Castle Danger plugins are reporting on the link")
        for p in peers:
            if p.id.lower() == t:
                return p
        by_track = [p for p in peers if ((p.extra or {}).get("track") or "").lower() == t]
        if not by_track:
            by_track = [p for p in peers if t and t in ((p.extra or {}).get("track") or "").lower()]
        if len(by_track) == 1:
            return by_track[0]
        by_kind = [p for p in peers if t in (p.kind.lower(), p.name.lower(), p.name.lower().replace("the ", ""))]
        if len(by_kind) == 1:
            return by_kind[0]
        options = [f"{p.name} on '{(p.extra or {}).get('track') or '?'}' (id {p.id})" for p in by_track or by_kind or peers]
        raise LookupError(f"'{target}' matches {'several' if (by_track or by_kind) else 'no'} plugins. Use an id: {options}")

    def set_params(self, target: str, params: dict, note: str = "", timeout: float = 2.0) -> dict:
        peer = self.find(target)
        with self.lock:
            self.replies.pop(peer.id, None)
        msg = {"type": "set", "params": params}
        if note:
            msg["note"] = note
        self.send(msg, to=peer.id)
        end = time.time() + timeout
        with self.lock:
            while peer.id not in self.replies and time.time() < end:
                self.changed.wait(timeout=0.1)
            reply = self.replies.get(peer.id)
        if reply is None:
            raise TimeoutError(f"{peer.name} didn't confirm the change within {timeout} s")
        changed = [c for c in str(reply.get("changed", "")).split(",") if c]
        ignored = [k for k in params if k not in changed]
        out = {
            "plugin": peer.name,
            "track": (peer.extra or {}).get("track") or None,
            "changed": changed,
            "now": {k: reply.get("params", {}).get(k) for k in params if k in reply.get("params", {})},
        }
        if reply.get("rebel"):
            out["note"] = "REBEL is on: this plugin keeps its settings. Turn REBEL off on the plugin to allow changes."
        elif ignored:
            out["ignored"] = ignored
            out["note"] = "Some settings were kept: the plugin locks them (e.g. a LOCK switch) or doesn't have them."
        return out

    # ------------------------------------------------------------- The Master
    MASTER_COMMANDS = ("prescribe", "update", "apply", "refine", "measure-again", "start-over", "genre", "output", "listen",
                       "make-profile", "faders-done")

    def _master(self) -> Peer:
        masters = [p for p in self.plugins() if p.kind == "master"]
        if not masters and self.connected:
            self.refresh(0.5)  # ask everyone to report again before giving up
            masters = [p for p in self.plugins() if p.kind == "master"]
        if not masters:
            raise LookupError("The Master isn't open in the session (or is older than 1.18.0, which added Overlord support).")
        return masters[0]

    def _ask_master(self, msg: dict, reply_type: str, timeout: float) -> dict:
        master = self._master()
        with self.lock:
            self.master_replies.pop(reply_type, None)
        self.send(msg, to=master.id)
        end = time.time() + timeout
        with self.lock:
            while reply_type not in self.master_replies and time.time() < end:
                self.changed.wait(timeout=0.1)
            reply = self.master_replies.get(reply_type)
        if reply is None:
            raise TimeoutError("The Master didn't answer. It needs version 1.18.0 or newer for Overlord.")
        return reply

    def master_report(self, timeout: float = 3.0) -> dict:
        return self._ask_master({"type": "master-query"}, "master-report", timeout).get("report", {})

    def master_command(self, command: str, value: str = "", timeout: float = 90.0, **extra) -> dict:
        if command not in self.MASTER_COMMANDS:
            raise ValueError(f"command must be one of {self.MASTER_COMMANDS}")
        msg = {"type": "master-command", "command": command, **extra}
        if value:
            msg["value"] = value
        reply = self._ask_master(msg, "master-result", timeout)
        return {"command": command, "ok": bool(reply.get("ok")), "error": reply.get("error"), "report": reply.get("report", {})}
