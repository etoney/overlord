"""Castle Danger Link client against a pretend hub + Servant speaking the JUCE wire format."""
import json
import socket
import struct
import threading
import time

import pytest

from overlord.cdlink import MAGIC, CDLink, encode


class FakeHub:
    """Hub (like the first plugin to load) with two Servants and a REBEL Dominatrix."""

    def __init__(self):
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen()
        self.port = self.srv.getsockname()[1]
        self.peers = {
            "svt1": {"kind": "servant", "name": "The Servant", "params": {"hpf": 20.0, "t1g": 0.0, "toneOn": 1.0},
                     "extra": {"track": "EZbass1", "role": "Bass"}, "lock": False},
            "svt2": {"kind": "servant", "name": "The Servant", "params": {"hpf": 20.0, "t1g": 0.0},
                     "extra": {"track": "EZdrummer", "role": "Drums"}, "lock": True},
            "dom1": {"kind": "dominatrix", "name": "Dominatrix", "params": {"rebel": 1.0, "drive": 3.0}, "extra": {}, "lock": False},
        }
        self.received = []
        threading.Thread(target=self.serve, daemon=True).start()

    def frames(self, conn):
        buf = b""
        while True:
            chunk = conn.recv(65536)
            if not chunk:
                return
            buf += chunk
            while len(buf) >= 8:
                magic, size = struct.unpack("<II", buf[:8])
                assert magic == MAGIC
                if len(buf) < 8 + size:
                    break
                yield json.loads(buf[8:8 + size]); buf = buf[8 + size:]

    def status(self, conn, pid, to="*"):
        p = self.peers[pid]
        conn.sendall(encode({"type": "status", "from": pid, "kind": p["kind"], "to": to, "protocol": 1,
                             "name": p["name"], "version": "1.0", "params": p["params"], "extra": p["extra"]}))

    def serve(self):
        conn, _ = self.srv.accept()
        conn.sendall(encode({"type": "status", "from": "mst", "kind": "master", "to": "*", "protocol": 1, "name": "The Master"}))
        for m in self.frames(conn):
            self.received.append(m)
            if m["type"] == "hello":
                for pid in self.peers:
                    self.status(conn, pid, m["from"])
            elif m["type"] == "set" and m["to"] in self.peers:
                p = self.peers[m["to"]]
                changed = []
                if p["params"].get("rebel", 0) >= 0.5:
                    reply = {"rebel": True}
                else:
                    for k, v in m["params"].items():
                        if p["lock"] and k.startswith("t"):
                            continue
                        if k in p["params"]:
                            p["params"][k] = v; changed.append(k)
                    reply = {}
                conn.sendall(encode({"type": "applied", "from": m["to"], "kind": p["kind"], "to": m["from"], "protocol": 1,
                                     "params": p["params"], "changed": ",".join(changed), **reply}))


@pytest.fixture
def link():
    hub = FakeHub()
    c = CDLink(port=hub.port)
    c.start()
    end = time.time() + 3
    while not c.connected and time.time() < end:
        time.sleep(0.05)
    c.refresh(0.3)
    yield c, hub
    c.stop()


def test_lists_plugins_with_tracks(link):
    c, hub = link
    kinds = sorted(p.kind for p in c.plugins())
    assert kinds == ["dominatrix", "master", "servant", "servant"]
    bass = c.find("ezbass1")
    assert bass.summary()["role"] == "Bass"
    # Overlord never announces itself as a plugin (The Master would count it)
    assert all(m["type"] in ("hello", "set") and m["kind"] == "overlord" for m in hub.received)


def test_set_servant_highpass(link):
    c, hub = link
    res = c.set_params("EZbass", {"hpf": 35.0})
    assert res["changed"] == ["hpf"] and res["now"]["hpf"] == 35.0
    assert hub.peers["svt1"]["params"]["hpf"] == 35.0


def test_lock_and_rebel_are_respected(link):
    c, hub = link
    res = c.set_params("EZdrummer", {"hpf": 30.0, "t1g": -3.0})
    assert res["changed"] == ["hpf"] and res["ignored"] == ["t1g"]
    res = c.set_params("dominatrix", {"drive": 6.0})
    assert "REBEL" in res["note"] and hub.peers["dom1"]["params"]["drive"] == 3.0


def test_ambiguous_target(link):
    c, _ = link
    with pytest.raises(LookupError, match="several"):
        c.find("servant")


class FakeMasterHub(FakeHub):
    """Adds a Master 1.18 that answers Overlord's query and commands."""

    def serve(self):
        conn, _ = self.srv.accept()
        stage = {"v": "prescribed"}
        conn.sendall(encode({"type": "status", "from": "mst", "kind": "master", "to": "*", "protocol": 1, "name": "The Master"}))
        for m in self.frames(conn):
            self.received.append(m)
            if m["type"] == "hello":
                conn.sendall(encode({"type": "status", "from": "mst", "kind": "master", "to": m["from"], "protocol": 1, "name": "The Master"}))
            elif m["type"] == "master-query" and m["to"] == "mst":
                conn.sendall(encode({"type": "master-report", "from": "mst", "kind": "master", "to": m["from"], "protocol": 1,
                                     "report": {"stage": stage["v"], "next_step": "APPLY", "genres": [1], "heard": {"lufs": -10.3, "bands": [1, 2]}}}))
            elif m["type"] == "master-command" and m["to"] == "mst":
                ok = m["command"] == "apply"
                if ok:
                    stage["v"] = "applied"
                conn.sendall(encode({"type": "master-result", "from": "mst", "kind": "master", "to": m["from"], "protocol": 1,
                                     "command": m["command"], "ok": ok, **({} if ok else {"error": "REFINE comes after APPLY"}),
                                     "report": {"stage": stage["v"]}}))


def test_master_query_and_steps():
    hub = FakeMasterHub()
    c = CDLink(port=hub.port)
    c.start()
    end = time.time() + 3
    while not c.connected and time.time() < end:
        time.sleep(0.05)
    c.refresh(0.3)
    try:
        rep = c.master_report()
        assert rep["stage"] == "prescribed" and rep["next_step"] == "APPLY"
        res = c.master_command("refine")
        assert not res["ok"] and "after APPLY" in res["error"]
        res = c.master_command("apply")
        assert res["ok"] and res["report"]["stage"] == "applied"
        with pytest.raises(ValueError):
            c.master_command("summon")
    finally:
        c.stop()
