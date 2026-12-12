"""mix_it: the whole Mix System loop as one job, with one approval in the middle.

    plan   1. check: Studio Pro, The Master (1.19+), the Servants, the master bus
           2. references folder -> a My Profiles profile in The Master (measured), and aim at it
           3. START OVER (every Mix System plugin to pass-through, measurements cleared)
           4. listen: an offline export (The Master and every Servant measure the bounce as it renders)
           5. PRESCRIBE, compare the bounce to the references -> the plan, for the user to approve
    apply  6. BALANCE: the level moves on the track faders first (visible in the mixer), then
              APPLY, export (The Master hears the result), REFINE, final export
           7. compare the final bounce to the references, before vs after

Runs on a background thread; mix_status() reports progress and the result.
"""

from __future__ import annotations

import threading
import time
import traceback
from pathlib import Path

from . import analysis, config, export
from .audio_io import AUDIO_EXTENSIONS
from .cdlink import CDLink

DEFAULT_REFS = Path.home() / "Music" / "Overlord" / "References"


class MixJob:
    def __init__(self, cd: CDLink, balance=None):
        self.cd = cd
        self.balance = balance          # callable([{track, fader_change_db}]) -> {moved, faders, skipped}; None = no surface
        self.lock = threading.Lock()
        self.thread: threading.Thread | None = None
        self.state = "idle"          # idle | running | waiting_for_approval | done | failed
        self.phase = ""
        self.log: list[str] = []
        self.result: dict = {}
        self.error: str | None = None
        self.refs: list[Path] = []
        self.before_bounce: str | None = None

    # ----------------------------------------------------------------- public
    def start(self, phase: str, references: str | None, profile: str | None) -> dict:
        with self.lock:
            if self.state == "running":
                raise RuntimeError("mix_it is already running: check mix_status")
            if phase == "apply" and self.state != "waiting_for_approval":
                raise RuntimeError("nothing to apply: run mix_it with step 'plan' first")
            self.state, self.phase, self.error = "running", phase, None
            if phase == "plan":
                self.log, self.result = [], {}
        target = self._plan if phase == "plan" else self._apply
        args = (references, profile) if phase == "plan" else ()
        self.thread = threading.Thread(target=self._guard, args=(target, *args), daemon=True)
        self.thread.start()
        return self.status()

    def status(self) -> dict:
        with self.lock:
            out = {"state": self.state, "step": self.phase, "progress": self.log[-12:]}
            if self.error:
                out["error"] = self.error
            if self.state in ("waiting_for_approval", "done"):
                out["result"] = self.result
            return out

    # ---------------------------------------------------------------- helpers
    def _say(self, text: str) -> None:
        with self.lock:
            self.log.append(f"{time.strftime('%H:%M:%S')} {text}")

    def _guard(self, fn, *args) -> None:
        try:
            fn(*args)
        except Exception as exc:  # report, never crash the server
            with self.lock:
                self.state = "failed"
                self.error = f"{exc}"
                self.log.append(f"FAILED: {exc}")
                self.log.append(traceback.format_exc(limit=2).strip().splitlines()[-1])

    def _master(self, command: str, value: str = "", timeout: float = 120.0, **extra) -> dict:
        res = self.cd.master_command(command, value, timeout=timeout, **extra)
        if not res["ok"]:
            raise RuntimeError(f"The Master refused {command.upper()}: {res.get('error')}")
        return res

    def _bounce(self, label: str) -> str:
        self._say(f"exporting ({label}) - The Master and the Servants listen while it renders")
        out = export.export("mixdown", timeout=1200)
        for note in out.get("notes", []):
            self._say(note)
        path = out["files"][-1]
        length = out.get("bounce_seconds")
        self._say(f"bounce ready: {Path(path).name}" + (f" ({length} s of audio)" if length else f" ({out['seconds']} s)"))
        if out.get("short_bounce"):   # only part of the song: planning from it would be wrong
            raise RuntimeError(out["short_bounce"][0].upper() + out["short_bounce"][1:] + ".")
        return path

    def _compare(self, mix: str) -> dict:
        if not self.refs:
            rep = analysis.analyze_file(mix)
            return {"mix": rep["loudness"], "notes": rep["notes"]}
        per, skipped = [], []
        for r in self.refs:
            try:
                per.append(analysis.compare(mix, r))
            except Exception as e:   # a reference Overlord can't read: compare with the rest (The Master still uses it)
                skipped.append(f"{Path(r).name}: {e}")
        for sk in skipped:
            self._say(f"couldn't read reference {sk}")
        if not per:
            rep = analysis.analyze_file(mix)
            return {"mix": rep["loudness"], "notes": rep["notes"] + ["No reference Overlord could read: compare left to The Master."]}
        bands = {}
        for name in per[0]["band_difference_db"]:
            vals = [p["band_difference_db"][name] for p in per if p["band_difference_db"][name] is not None]
            bands[name] = round(sum(vals) / len(vals), 1) if vals else None
        return {
            "tone_vs_references_db": bands,
            "worst_ranges": sorted(((k, v) for k, v in bands.items() if v is not None), key=lambda kv: -abs(kv[1]))[:3],
            "mix": per[0]["mix_summary"]["loudness"] | {"true_peak_dbtp": per[0]["mix_summary"]["peaks"]["true_peak_dbtp"],
                                                       "clipped_runs": per[0]["mix_summary"]["peaks"]["clipped_runs"]},
        }

    def _wait_profile(self, name: str, n_songs: int, timeout: float = 240.0) -> None:
        end = time.time() + timeout
        while time.time() < end:
            rep = self.cd.master_report()
            for f in rep.get("my_profiles", []):
                if f.get("name", "").lower() == name.lower():
                    done = f.get("songs_measured", 0) + f.get("songs_unreadable", 0)
                    if done >= n_songs:
                        if f.get("songs_measured", 0) == 0:
                            raise RuntimeError(f"The Master couldn't read any song in '{name}'")
                        if f.get("songs_unreadable"):
                            self._say(f"{f['songs_unreadable']} reference song(s) couldn't be read and are left out")
                        return
            time.sleep(1.5)
        raise TimeoutError(f"The Master is still measuring the references for '{name}'")

    # ------------------------------------------------------------------ steps
    def _plan(self, references: str | None, profile: str | None) -> None:
        cd = self.cd
        cd.refresh()
        peers = cd.plugins()
        if not any(p.kind == "master" for p in peers):
            raise RuntimeError("The Master isn't on the master bus (or isn't linked)")
        servants = [p for p in peers if p.kind == "servant"]
        rep = cd.master_report()
        if "my_profiles" not in rep:
            raise RuntimeError("mix_it needs The Master 1.19 or newer")
        self._say(f"found The Master and {len(servants)} Servant(s); master bus: "
                  + (", ".join(s["plugin"] for s in rep.get("master_bus_status", [])) or "no bus plugins linked yet"))
        no_servant = [t["track"] for t in rep.get("your_tracks", []) if t.get("plugin") == "The Servant" and not t.get("linked")]
        if no_servant:
            self._say(f"not linked: {', '.join(no_servant)}")

        # references -> profiles, before anything else: every subfolder of References is a profile named
        # after it (References/Earshot -> "Earshot"). Each one is synced (new songs linked in) and measured
        # first; then the run aims at the one asked for. Songs loose in References (no subfolders) make
        # "Overlord References", as before. A subfolder never adds songs to another profile.
        folder = Path(references).expanduser() if references else DEFAULT_REFS
        exts = AUDIO_EXTENSIONS | {".mp3", ".m4a", ".ogg", ".aac"}
        def songs_in(d: Path) -> list[Path]:
            return sorted(p for p in d.glob("*") if p.is_file() and p.suffix.lower() in exts) if d.is_dir() else []
        subs = [d for d in sorted(folder.iterdir()) if d.is_dir() and not d.name.startswith(".") and songs_in(d)] \
            if folder.is_dir() else []
        loose = songs_in(folder)
        sets: dict[str, list[Path]] = {d.name: songs_in(d) for d in subs}
        if loose and not subs:
            sets["Overlord References"] = loose
        elif loose:
            self._say(f"{len(loose)} song(s) loose in {folder} are left out: put them in a subfolder to make them a profile")
        for pname, songs in sets.items():
            self._say(f"profile '{pname}': syncing {len(songs)} reference song(s)")
            self._master("make-profile", pname, songs=[str(p) for p in songs])
        for pname, songs in sets.items():
            self._wait_profile(pname, len(songs))
        known = {p.get("name", "").lower(): p.get("name") for p in self.cd.master_report().get("my_profiles", [])}
        name = None
        if profile:
            name = known.get(profile.lower()) or next((n for n in sets if n.lower() == profile.lower()), None)
            if name is None:
                raise RuntimeError(f"No profile called '{profile}'. Profiles: " + ", ".join(sorted(known.values()))
                                   + f". To make one, put its songs in {folder / profile}.")
        elif len(sets) == 1:
            name = next(iter(sets))
        elif sets:
            raise RuntimeError("Which profile? " + ", ".join(sorted(known.values()))
                               + ". Run mix_it again with profile_name set to one of them.")
        self.refs = sets.get(name, []) if name else []
        if name:
            self._master("genre", name)
            got = self.cd.master_report()
            if (got.get("compared_with") or "").lower() != name.lower():
                raise RuntimeError(f"The Master didn't take profile '{name}' (it's comparing with "
                                   f"'{got.get('compared_with')}'). Nothing was changed: check the profile in The Master's genre menu.")
            self._say(f"aiming at profile '{name}'")
        else:
            self._say("no references found: The Master keeps its current genre")

        self._master("start-over")
        self._say("START OVER: every Mix System plugin set to pass-through, measurements cleared")
        time.sleep(1.0)
        before = self._bounce("listening pass")
        self.before_bounce = before
        self._say("PRESCRIBE (waits for the Servants)")
        res = self._master("prescribe", timeout=180)
        rep = self.cd.master_report()
        p = rep.get("prescription", {})
        compare = self._compare(before)
        with self.lock:
            self.result = {
                "aimed_at": rep.get("compared_with"),
                "score_before": (rep.get("report") or {}).get("score"),
                "fix_items": [i["title"] for i in (rep.get("report") or {}).get("items", []) if i.get("type") in ("FIX", "CHECK")],
                "master_bus": [{"plugin": s["plugin"], "role": s["role"]} for s in p.get("master_bus", [])],
                "balance_faders": [{"track": m["track"], "role": m.get("role"), "fader_change_db": m["fader_change_db"]}
                                   for m in p.get("balance_faders", [])],
                "tracks": [{"track": t["track"], "plugin": t["plugin"], "plan": t["summary"], "why": t["why"]} for t in p.get("tracks", [])],
                "asked_to_add": p.get("asked_to_add", []),
                "cant_fix": p.get("cant_fix", []),
                "missing_bus_plugins": [s["plugin"] for s in rep.get("master_bus_status", []) if not s.get("linked")],
                "before_bounce": before,
                "before_vs_references": compare,
                "next": "Show the user this plan. With their OK, call mix_it with step 'apply'.",
            }
            self.state = "waiting_for_approval"
        self._say(f"plan ready ({res['report'].get('next_step')}): waiting for the user's OK")

    def _apply(self) -> None:
        # 1) levels first: the BALANCE on the faders, where you can see and adjust it
        rep = self.cd.master_report()
        moves = [m for m in (rep.get("prescription") or {}).get("balance_faders", []) if not m.get("done")]
        balance_note = None
        if moves:
            if self.balance is None:
                self._say("BALANCE: no control surface, so The Master puts the level moves on TRIM instead")
            else:
                self._say(f"BALANCE: moving {len(moves)} fader(s) first")
                try:
                    got = self.balance(moves)
                except Exception as e:
                    if "selected in Studio Pro" in str(e):   # stop before anything changes: the user can fix it
                        raise
                    # surface trouble: the moves go on TRIM at APPLY
                    got = {"moved": [], "faders": [], "skipped": [{"track": m["track"], "why": str(e)} for m in moves]}
                for f in got.get("faders", []):
                    self._say(f"  fader {f['channel']}: {f['from_db']:+.1f} -> {f['to_db']:+.1f} dB ({', '.join(f['tracks'])})")
                if got.get("moved"):
                    self._master("faders-done", tracks=got["moved"])
                for sk in got.get("skipped", []):
                    self._say(f"  {sk['track']}: left to TRIM ({sk['why']})")
                balance_note = got
        self._say("APPLY")
        self._master("apply")
        time.sleep(2.0)
        self._bounce("The Master hears the applied mix")
        self._say("REFINE")
        self._master("refine")
        time.sleep(2.0)
        final = self._bounce("final")
        rep = self.cd.master_report()
        compare = self._compare(final)
        with self.lock:
            before = self.result.get("before_vs_references", {})
            self.result = {
                "aimed_at": rep.get("compared_with"),
                "score_after": (rep.get("report") or {}).get("score"),
                "changes": [f"{e['plugin']}: {e['title']}" for e in rep.get("what_i_changed", [])],
                "unconfirmed": [f"{e['plugin']}: {e['title']}" for e in rep.get("what_i_changed", []) if not e.get("confirmed")],
                "final_bounce": final,
                "before_bounce": self.before_bounce,
                "tone_vs_references_before_db": before.get("tone_vs_references_db"),
                "tone_vs_references_after_db": compare.get("tone_vs_references_db"),
                "final_mix": compare.get("mix"),
                "remaining": compare.get("worst_ranges"),
                "balance_faders": balance_note,
            }
            self.state = "done"
        self._say("done")
