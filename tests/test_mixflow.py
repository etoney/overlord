"""mix_it end to end against a pretend Master (Castle Danger Link) with the Studio Pro export faked."""
import json
from pathlib import Path
import socket
import struct
import threading
import time

import numpy as np
import pytest

from overlord import export, mixflow
from overlord.audio_io import write_wav
from overlord.cdlink import MAGIC, CDLink, encode

FS = 48000


class MasterHub:
    def __init__(self):
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen()
        self.port = self.srv.getsockname()[1]
        self.commands = []
        self.extras = []
        self.faders_done = False
        self.genre = "Rock"
        self.broken = set()   # profiles The Master lists but won't take (like the Earshot bug)
        self.stage = "not prescribed"
        self.profiles = []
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
                if len(buf) < 8 + size:
                    break
                yield json.loads(buf[8:8 + size]); buf = buf[8 + size:]

    def report(self):
        return {"stage": self.stage, "next_step": "APPLY", "compared_with": self.genre, "my_profiles": self.profiles,
                "report": {"score": 60, "items": [{"type": "FIX", "title": "DIGITAL CLIPPING"}]},
                "master_bus_status": [{"plugin": "Dominatrix", "linked": True}],
                "your_tracks": [{"track": "Drums", "plugin": "The Servant", "linked": True}],
                "prescription": {"master_bus": [{"plugin": "Dominatrix", "role": "glue"}],
                                 "tracks": [{"track": "Drums", "plugin": "The Servant", "summary": "TRIM -3.0", "why": ["TRIM -3.0 dB"]}],
                                 "balance_faders": [{"track": "Drums", "role": "Drums", "fader_change_db": -3.0, "done": self.faders_done}],
                                 "asked_to_add": [], "cant_fix": []},
                "what_i_changed": [{"plugin": "Dominatrix", "title": "DISCIPLINE 25", "confirmed": True}]}

    def serve(self):
        conn, _ = self.srv.accept()
        def send(m):
            conn.sendall(encode({"from": "mst", "kind": "master", "protocol": 1, **m}))
        send({"type": "status", "to": "*", "name": "The Master"})
        for m in self.frames(conn):
            if m["type"] == "hello":
                send({"type": "status", "to": m["from"], "name": "The Master"})
            elif m["type"] == "master-query":
                send({"type": "master-report", "to": m["from"], "report": self.report()})
            elif m["type"] == "master-command":
                cmd = m["command"]
                self.commands.append(cmd)
                self.extras.append({k: v for k, v in m.items() if k not in ("type", "from", "to", "command")})
                if cmd == "faders-done":
                    self.faders_done = True
                if cmd == "make-profile":
                    self.profiles = [p for p in self.profiles if p["name"] != m["value"]] + \
                        [{"name": m["value"], "songs_measured": len(m["songs"]), "songs_unreadable": 0}]
                if cmd == "genre" and m["value"] not in self.broken:
                    self.genre = m["value"]
                self.stage = {"prescribe": "prescribed", "apply": "applied", "start-over": "not prescribed"}.get(cmd, self.stage)
                send({"type": "master-result", "to": m["from"], "command": cmd, "ok": True, "report": self.report()})


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("OVERLORD_BOUNCE_DIR", str(tmp_path / "bounces"))
    refs = tmp_path / "refs"; refs.mkdir()
    rng = np.random.default_rng(3)
    write_wav(refs / "ref.wav", rng.normal(0, 0.1, (FS * 5, 2)).astype(np.float32), FS)
    n = {"i": 0}
    def fake_export(kind="mixdown", timeout=900, **_):
        n["i"] += 1
        p = tmp_path / f"bounce{n['i']}.wav"
        write_wav(p, rng.normal(0, 0.05, (FS * 5, 2)).astype(np.float32), FS)
        return {"files": [str(p)], "seconds": 1.0}
    monkeypatch.setattr(export, "export", fake_export)
    hub = MasterHub()
    cd = CDLink(port=hub.port); cd.start()
    end = time.time() + 3
    while not cd.connected and time.time() < end:
        time.sleep(0.05)
    cd.refresh(0.3)
    yield cd, hub, refs, n
    cd.stop()


def wait(job, states=("waiting_for_approval", "done", "failed"), t=30):
    end = time.time() + t
    while time.time() < end:
        st = job.status()
        if st["state"] in states:
            return st
        time.sleep(0.1)
    raise AssertionError(job.status())


def test_plan_then_apply(setup):
    cd, hub, refs, n = setup
    job = mixflow.MixJob(cd)
    with pytest.raises(RuntimeError):
        job.start("apply", None, None)  # nothing planned yet
    job.start("plan", str(refs), None)
    st = wait(job)
    assert st["state"] == "waiting_for_approval", st
    assert hub.commands == ["make-profile", "genre", "start-over", "prescribe"]
    assert hub.extras[0]["value"] == "Overlord References"   # loose songs, no subfolders
    r = st["result"]
    assert r["tracks"][0]["plan"] == "TRIM -3.0" and "tone_vs_references_db" in r["before_vs_references"]
    assert n["i"] == 1  # one listening export
    job.start("apply", None, None)
    st = wait(job, ("done", "failed"))
    assert st["state"] == "done", st
    assert hub.commands[-2:] == ["apply", "refine"] and n["i"] == 3
    assert st["result"]["tone_vs_references_after_db"] and st["result"]["final_bounce"].endswith("bounce3.wav")


def test_balance_faders_move_before_apply(setup):
    cd, hub, refs, n = setup
    moved = []
    job = mixflow.MixJob(cd, lambda moves: moved.append(moves) or {"moved": [m["track"] for m in moves],
                                                                  "faders": [{"channel": "Drums", "from_db": -10.0, "to_db": -13.0, "tracks": ["Drums"]}],
                                                                  "skipped": []})
    job.start("plan", str(refs), None)
    st = wait(job)
    assert st["result"]["balance_faders"] == [{"track": "Drums", "role": "Drums", "fader_change_db": -3.0}]
    job.start("apply", None, None)
    st = wait(job, ("done", "failed"))
    assert st["state"] == "done", st
    assert moved and moved[0][0]["track"] == "Drums"
    i = hub.commands.index("faders-done")
    assert hub.commands[i + 1] == "apply" and hub.extras[i].get("tracks") == ["Drums"]   # levels first, then the plugins
    assert any("fader Drums" in line for line in st["progress"])


def test_profiles_from_subfolders(setup):
    cd, hub, refs, n = setup
    (refs / "ref.wav").unlink()
    for name in ("Godsmack", "Caged Elephant"):
        d = refs / name; d.mkdir()
        write_wav(d / f"{name}.wav", np.random.default_rng(5).normal(0, 0.1, (FS * 5, 2)).astype(np.float32), FS)
    job = mixflow.MixJob(cd)
    job.start("plan", str(refs), None)
    st = wait(job, ("failed", "waiting_for_approval"))
    assert st["state"] == "failed" and "Which profile?" in st["error"] and "Caged Elephant" in st["error"]
    job.start("plan", str(refs), "Caged Elephant")
    st = wait(job)
    assert st["state"] == "waiting_for_approval", st
    made = {hub.extras[i]["value"]: [Path(s).name for s in hub.extras[i]["songs"]] for i, c in enumerate(hub.commands) if c == "make-profile"}
    assert made["Caged Elephant"] == ["Caged Elephant.wav"] and made["Godsmack"] == ["Godsmack.wav"]   # every subfolder synced first
    assert hub.commands.index("genre") > max(i for i, c in enumerate(hub.commands) if c == "make-profile")
    assert hub.genre == "Caged Elephant"


def test_stops_if_the_master_wont_take_the_profile(setup):
    cd, hub, refs, n = setup
    (refs / "ref.wav").unlink()
    d = refs / "Earshot"; d.mkdir()
    write_wav(d / "wait.wav", np.random.default_rng(5).normal(0, 0.1, (FS * 5, 2)).astype(np.float32), FS)
    hub.broken = {"Earshot"}
    job = mixflow.MixJob(cd)
    job.start("plan", str(refs), "earshot")   # any case
    st = wait(job, ("failed", "waiting_for_approval"))
    assert st["state"] == "failed" and "didn't take profile 'Earshot'" in st["error"]
    assert "start-over" not in hub.commands   # nothing changed


def test_unreadable_reference_doesnt_stop_the_plan(setup):
    cd, hub, refs, n = setup
    (refs / "ref.wav").unlink()
    d = refs / "Earshot"; d.mkdir()
    (d / "01 Wait.m4a").write_bytes(b"not audio")   # Overlord can't read it (The Master can)
    job = mixflow.MixJob(cd)
    job.start("plan", str(refs), "Earshot")
    st = wait(job)
    assert st["state"] == "waiting_for_approval", st
    assert any("couldn't read reference 01 Wait.m4a" in line for line in st["progress"])


def test_refuses_without_new_master(setup, monkeypatch):
    cd, hub, refs, n = setup
    monkeypatch.setattr(hub, "report", lambda: {"stage": "x"})  # an older Master: no my_profiles
    job = mixflow.MixJob(cd)
    job.start("plan", str(refs), None)
    st = wait(job)
    assert st["state"] == "failed" and "1.19" in st["error"]


def test_stops_when_the_bounce_is_only_part_of_the_song(setup, monkeypatch):
    cd, hub, refs, n = setup
    real = export.export
    monkeypatch.setattr(export, "export", lambda *a, **k: {**real(*a, **k), "bounce_seconds": 41.7,
                                                           "short_bounce": "the bounce is 42 s but the song's audio runs 214 s: Studio Pro probably exported a loop or a selection"})
    job = mixflow.MixJob(cd)
    job.start("plan", str(refs), None)
    st = wait(job, ("failed", "waiting_for_approval"))
    assert st["state"] == "failed" and "loop or a selection" in st["error"]
    assert "prescribe" not in hub.commands   # no plan from part of the song
