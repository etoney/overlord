"""Overlord MCP server: Fender Studio Pro control and mix analysis for Claude.

Run with `overlord` (or `python -m overlord`). Speaks MCP over stdio.
"""

from __future__ import annotations

import functools
import logging
import os
import sys
from typing import Annotated, Literal
from pathlib import Path

import anyio
from pydantic import Field

from . import __version__, analysis, cdlink, config, export, mixflow, studio_app
from .mcu import BUTTONS, MASTER, MCUSurface
from .midi_port import MidiLink
from .mixer import Mixer

logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="overlord %(levelname)s: %(message)s")
log = logging.getLogger("overlord")

INSTRUCTIONS = """\
Overlord controls Fender Studio Pro through a virtual Mackie Control surface,
drives its menus, bounces the song, and measures audio. You cannot hear the
audio: judge it with the analysis tools and the user's ears.

Hands-off: mix_it (plan) -> show the user the plan -> with their OK mix_it
(apply) -> report before/after. Poll mix_status meanwhile. It needs The Master
1.19+ on the master bus, The Servant on each track, and reference songs in
~/Music/Overlord/References (or a folder the user names).

Manual mixing loop: get_mixer -> change faders/pan/knobs -> export_mixdown ->
compare_to_reference (or analyze_audio) -> adjust -> repeat. Make small moves
(1-2 dB) and re-measure. Tell the user what you changed and why.

- The surface shows 8 channels at a time ("strips"); tracks can be named and
  Overlord banks to them. Only tracks in Studio Pro's Remote Bank are reachable.
- Fader dB values are estimates until calibrate_fader has been run.
- Ask before recording, before exporting over a file the user cares about,
  and before menu commands that delete or overwrite. Suggest saving the song
  (press_keys cmd+s) before a big batch of changes.
- Studio Pro's display lags ~0.2 s; tools wait for it.
- In the normal 'pan' overview the display's bottom row shows each track's
  VOLUME, while the knobs pan each track. set_pan handles pan with a readout.
- Castle Danger plugins (The Master, The Servant, Dominatrix...): use
  linked_plugins / set_plugin and master_report / master_step. The Master's
  workflow: Servants on every track -> measure-again -> play the whole song
  (transport play) -> master_step prescribe -> show the user the plan -> with
  their OK master_step apply -> play again -> refine.
- Plugin parameters: knob_mode 'plugin' is Studio Pro's Control Link mode; only
  parameters the user has mapped show up. Read them with get_mixer and set them
  with set_knob_value, then go back to knob_mode 'pan'.
"""

Track = Annotated[str, Field(description="Track name as shown in Studio Pro (partial is fine), a strip number 1-8, or 'master'")]

mcp_server = None
surface: MCUSurface | None = None
mixer: Mixer | None = None
link: MidiLink | None = None
cd: cdlink.CDLink | None = None
mix_job: "mixflow.MixJob | None" = None


EXPECTED_ERRORS = (ValueError, LookupError, RuntimeError, OSError, TimeoutError, studio_app.AutomationError)


def _blocking(fn):
    """Run a tool body in a worker thread (keeps the server responsive) and turn
    expected failures into messages the model can read and act on."""
    from mcp.server.mcpserver.exceptions import ToolError

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            return await anyio.to_thread.run_sync(functools.partial(fn, *args, **kwargs))
        except EXPECTED_ERRORS as exc:
            raise ToolError(str(exc)) from exc
    return wrapper


def _need_surface() -> tuple[MCUSurface, Mixer]:
    if surface is None or mixer is None or link is None or link.midi_out is None:
        msg = link.error if link and link.error else "MIDI isn't connected"
        raise RuntimeError(f"{msg}. See overlord_status for setup help.")
    if not surface.state.host_seen:
        # Overlord may have (re)started after Studio Pro last drew the surface. Studio Pro
        # only sends on changes, so nudge it: toggling Pan twice makes it redraw.
        import time as _t
        for _ in range(2):
            surface.press_named("assign_pan")
            _t.sleep(0.25)
        end = _t.time() + 1.5
        while not surface.state.host_seen and _t.time() < end:
            _t.sleep(0.05)
        surface.wait_quiet(0.2, 1.5)
    if not surface.state.host_seen:
        raise RuntimeError(
            "Studio Pro hasn't talked to Overlord yet. In Studio Pro: Settings > External Devices > Add > "
            "Mackie > Control, with Receive From and Send To set to the Overlord port."
        )
    return surface, mixer


def build_server():
    from mcp.server.mcpserver import MCPServer

    app = MCPServer(name="overlord", title="Overlord", version=__version__, instructions=INSTRUCTIONS,
                    website_url="https://castledangermusic.com")

    # ------------------------------------------------------------- status
    @app.tool(description="Connection status: MIDI port, whether Studio Pro is talking, bounce folder, calibration.")
    @_blocking
    def overlord_status() -> dict:
        state = surface.state if surface else None
        warning = None
        if link and link.description.startswith("virtual"):
            names = link.ports().get("inputs", [])
            if sum(1 for n in names if n == link.description.split("'")[1]) > 1:
                warning = ("More than one Overlord is running (the Claude app can start one per window or "
                           "session), so Studio Pro may be connected to a different copy. Use the IAC buses "
                           "'Overlord In' / 'Overlord Out' (see README: Always-on MIDI); Overlord picks them up automatically.")
        return {
            "warning": warning,
            "version": __version__,
            "midi": link.description if link else None,
            "midi_error": link.error if link else None,
            "studio_pro_connected": bool(state and state.host_seen),
            "messages_from_studio_pro": state.messages_in if state else 0,
            "bounce_folder": str(config.bounce_dir()),
            "fader_calibrated": mixer.is_calibrated() if mixer else False,
            "settings_folder": str(config.data_dir()),
            "castle_danger_link": ("connected" if cd and cd.connected else (cd.last_error if cd else "off")),
            "castle_danger_plugins": len(cd.plugins()) if cd else 0,
        }

    @app.tool(description="List the MIDI inputs and outputs on this computer (to troubleshoot the connection).")
    @_blocking
    def midi_ports() -> dict:
        return link.ports() if link else {}

    @app.tool(description="Diagnostics: the most recent raw MIDI messages from and to Studio Pro (hex), with SysEx text decoded.")
    @_blocking
    def midi_log(count: Annotated[int, Field(ge=1, le=400)] = 60, direction: Literal["in", "out", "both"] = "in") -> dict:
        if surface is None:
            raise RuntimeError("not started")
        def fmt(entries):
            out = []
            for t, m in list(entries)[-count:]:
                row = {"t": round(t % 1000, 3), "hex": " ".join(f"{b:02X}" for b in m)}
                if m and m[0] == 0xF0 and len(m) > 7:
                    row["text"] = "".join(chr(b) if 32 <= b < 127 else "." for b in m[6:-1])
                out.append(row)
            return out
        res = {}
        if direction in ("in", "both"):
            res["from_studio_pro"] = fmt(surface.log_in)
        if direction in ("out", "both"):
            res["to_studio_pro"] = fmt(surface.log_out)
        return res

    # -------------------------------------------------------------- mixer
    @app.tool(description="The 8 channels currently on the surface: names, display values, fader positions/dB, mute/solo/arm/select, meters, plus the master fader.")
    @_blocking
    def get_mixer() -> dict:
        s, m = _need_surface()
        snap = s.snapshot()
        for st in snap["strips"]:
            st["fader_db"] = round(m.pos_to_db(st["fader"]), 2) if st["fader"] is not None else None
        if snap["master_fader"] is not None:
            snap["master_db"] = round(m.pos_to_db(snap["master_fader"]), 2)
        snap["knob_mode"] = m.knob_mode
        snap["db_is_estimate"] = not m.is_calibrated()
        return snap

    @app.tool(description="Set a track's fader. Give exactly one of db (absolute), change_db (relative), or position (0-1 raw).")
    @_blocking
    def set_fader(track: Track,
                  db: Annotated[float | None, Field(description="Target level in dB, e.g. -6")] = None,
                  change_db: Annotated[float | None, Field(description="Relative change in dB, e.g. -1.5")] = None,
                  position: Annotated[float | None, Field(ge=0, le=1, description="Raw fader position 0-1")] = None) -> dict:
        _, m = _need_surface()
        if sum(v is not None for v in (db, change_db, position)) != 1:
            raise ValueError("give exactly one of db, change_db, position")
        strip = m.resolve(track)
        if position is not None:
            surface.set_fader(strip, position)
            surface.wait_quiet()
            return m.fader_info(strip)
        if change_db is not None:
            return m.nudge_fader_db(strip, change_db)
        return m.set_fader_db(strip, db)

    @app.tool(description="Set a track's pan: -100 hard left, 0 center, 100 hard right. Closes the loop on Studio Pro's pan readout.")
    @_blocking
    def set_pan(track: Track, pan: Annotated[float, Field(ge=-100, le=100)]) -> dict:
        _, m = _need_surface()
        strip = m.resolve(track)
        if strip == MASTER:
            raise ValueError("the master has no pan on the surface")
        return m.set_pan(strip, pan)

    @app.tool(description="Turn mute, solo, record-arm or select on/off for a track (omit 'on' to toggle).")
    @_blocking
    def set_switch(track: Track, switch: Literal["mute", "solo", "rec", "select"], on: bool | None = None) -> dict:
        _, m = _need_surface()
        strip = m.resolve(track)
        if strip == MASTER:
            raise ValueError("not available on the master")
        state = m.set_button(switch, strip, on)
        return {"track": m.names()[strip], "strip": strip + 1, switch: state}

    @app.tool(description=(
        "Choose what the 8 knobs control (Studio Pro's Mackie modes): "
        "pan = track overview (names + volumes on the display, knobs pan each track); "
        "pan_focus = the selected track's pan parameters; "
        "send = sends (press again to switch between the selected channel's sends and send slot 1-8 on all channels); "
        "plugin = Control Link (only parameters mapped in Studio Pro appear); "
        "track = selected track's settings; eq = bypass inserts 1-8 of the selected channel. "
        "Return to 'pan' when done so track names show again."))
    @_blocking
    def knob_mode(mode: Literal["pan", "pan_focus", "send", "plugin", "eq", "track"]) -> dict:
        s, m = _need_surface()
        m.set_knob_mode(mode)
        return {"knob_mode": mode, "view": m.view(), "names": s.lcd_cells(0), "values": s.lcd_cells(1)}

    @app.tool(description="Press a knob (strip 1-8): Studio Pro resets that parameter to its default (e.g. pan to center).")
    @_blocking
    def reset_knob(strip: Annotated[int, Field(ge=1, le=8)]) -> dict:
        import time as _t
        s, _ = _need_surface()
        t = _t.time()
        s.push_knob(strip - 1)
        s.wait_display(t, 1.0)
        return {"strip": strip, "name": s.lcd_cells(0)[strip - 1], "display": s.lcd_cells(1)[strip - 1]}

    @app.tool(description="Turn one knob (strip 1-8) by relative ticks; returns what the display shows afterwards.")
    @_blocking
    def turn_knob(strip: Annotated[int, Field(ge=1, le=8)], ticks: Annotated[int, Field(ge=-200, le=200)]) -> dict:
        import time as _t
        s, _ = _need_surface()
        t = _t.time()
        s.turn_knob(strip - 1, ticks)
        if ticks:
            s.wait_display(t, 1.0)
        return {"strip": strip, "name": s.lcd_cells(0)[strip - 1], "display": s.lcd_cells(1)[strip - 1]}

    @app.tool(description="Turn a knob until its display reads the target number (e.g. a plugin threshold of -18). Works for any knob mode whose display shows a number.")
    @_blocking
    def set_knob_value(strip: Annotated[int, Field(ge=1, le=8)], target: float,
                       tolerance: Annotated[float, Field(gt=0)] = 0.5) -> dict:
        _, m = _need_surface()
        return m.set_knob_to(strip - 1, target, tolerance=tolerance)

    @app.tool(description="Bank the surface to other channels: by 8 ('bank') or by 1 ('channel').")
    @_blocking
    def bank(direction: Literal["left", "right"], by: Literal["bank", "channel"] = "bank") -> dict:
        s, _ = _need_surface()
        s.press_named(f"{by}_{direction}")
        s.wait_quiet(0.2, 2.0)
        return {"names": s.lcd_cells(0)}

    @app.tool(description="Transport: play, stop, record, rewind, fast_forward, cycle (loop), click (metronome), marker.")
    @_blocking
    def transport(action: Literal["play", "stop", "record", "rewind", "fast_forward", "cycle", "click", "marker"]) -> dict:
        s, _ = _need_surface()
        s.press_named(action)
        return {"pressed": action}

    @app.tool(description="Press any Mackie Control button by name (see the list in the error if unsure), e.g. 'undo', 'save', 'f1', 'flip', 'name_value'.")
    @_blocking
    def press_button(name: str) -> dict:
        s, _ = _need_surface()
        if name not in BUTTONS:
            raise ValueError(f"unknown button. Options: {sorted(BUTTONS)}")
        s.press_named(name)
        s.wait_quiet()
        return {"pressed": name, "names": s.lcd_cells(0), "values": s.lcd_cells(1)}

    @app.tool(description="Make Studio Pro resend track names and fader positions to the surface.")
    @_blocking
    def refresh_surface() -> dict:
        s, m = _need_surface()
        m.refresh()
        return {"names": s.lcd_cells(0)}

    @app.tool(description="Save the fader curve so dB values match Studio Pro's mixer. points = [[position 0-1, dB shown in Studio Pro], ...], at least 3, ideally 8+ spread from bottom to top.")
    @_blocking
    def calibrate_fader(points: list[tuple[float, float]]) -> dict:
        if mixer is None:
            raise RuntimeError("not started")
        mixer.save_fader_curve(points)
        return {"saved_points": mixer.fader_curve()}

    # ------------------------------------------------- Castle Danger plugins
    @app.tool(description=(
        "List the Castle Danger plugins open in the DAW (via Castle Danger Link): plugin, track "
        "(The Servant reports its track), role, REBEL, and current settings in real units."))
    @_blocking
    def linked_plugins(details: bool = True) -> dict:
        if cd is None:
            raise RuntimeError("Castle Danger Link is off")
        cd.refresh()
        peers = cd.plugins()
        return {"connected": cd.connected, "plugins": [p.summary(details) for p in peers],
                "note": None if peers else (cd.last_error or "no Castle Danger plugins are open")}

    @app.tool(description=(
        "Change a Castle Danger plugin's settings, exactly as if its knobs were turned (undo and automation work). "
        "target: track name (for The Servant), plugin name if only one is open, or the id from linked_plugins. "
        "params: {param_id: value in real units}. The Servant: hpf 20-400 Hz (20 = off), lpf 2000-20000 Hz "
        "(20000 = off), t1..t6 + f/g/q tone EQ bands (e.g. t1g gain -12..12 dB, t1f Hz, t1q 0.3-6), trim -24..12 dB, "
        "compOn 0/1, comp 0-100 %, compStyle 0-4, deessOn 0/1, deess 0-100, deessHz, transOn 0/1, transAtk/transSus "
        "-100..100, amount 0-150 %. Settings the plugin keeps locked (REBEL, LOCK) are left alone and reported. "
        "Ask the user before changing their plugins, and say what you changed."))
    @_blocking
    def set_plugin(target: str, params: dict[str, float], note: str = "") -> dict:
        if cd is None:
            raise RuntimeError("Castle Danger Link is off")
        if not params:
            raise ValueError("give at least one parameter")
        return cd.set_params(target, params, note=note or "Set by Overlord")

    @app.tool(description=(
        "The Master's report (needs The Master 1.18+ on the master bus): stage and next step "
        "(PLAY YOUR SONG / PRESCRIBE / APPLY / REFINE / UPDATE), the genre it compares with, score and FIX/CHECK/GOOD "
        "items, measurements, the prescription (master bus plugins, every track plan with reasons), bus/track status "
        "and the change log. Set brief=false for every measurement."))
    @_blocking
    def master_report(brief: bool = True) -> dict:
        if cd is None:
            raise RuntimeError("Castle Danger Link is off")
        rep = cd.master_report()
        if brief:
            rep.pop("genres", None)
            for k in ("heard", "heard_after"):
                if isinstance(rep.get(k), dict):
                    rep[k] = {x: v for x, v in rep[k].items() if x not in ("swing", "levelSwing", "swingSpread", "analyzerVersion")}
            if isinstance(rep.get("prescription"), dict):
                rep["prescription"].pop("made_from", None)
        return rep

    @app.tool(description=(
        "Run one of The Master's steps exactly like its buttons: prescribe (needs 20+ s of the song played with The "
        "Servants listening), apply (sends the prescription to the plugins), refine (after a play-through), update "
        "(plugins changed since the prescription), measure-again, start-over (every Mix System plugin back to neutral!), "
        "genre (value: genre name/id or auto), output (value -6 or -1), listen (value on/off). apply, refine, update and "
        "start-over change the user's plugins: get the user's OK first, then report what changed and why from the result."))
    @_blocking
    def master_step(command: Literal["prescribe", "update", "apply", "refine", "measure-again", "start-over", "genre", "output", "listen"],
                    value: str = "") -> dict:
        if cd is None:
            raise RuntimeError("Castle Danger Link is off")
        res = cd.master_command(command, value)
        rep = res.get("report") or {}
        res["report"] = {k: rep.get(k) for k in ("stage", "next_step", "compared_with", "update_pending", "output", "genre_choice", "what_i_changed") if k in rep}
        if isinstance(rep.get("report"), dict):
            res["report"]["score"] = rep["report"].get("score")
        if isinstance(rep.get("report_after"), dict):
            res["report"]["score_after"] = rep["report_after"].get("score")
        return res

    @app.tool(description=(
        "Mix the song with the Mix System in one go (runs in the background; poll mix_status). "
        "step 'plan': first syncs every subfolder of ~/Music/Overlord/References into a profile in The Master "
        "named after it (new songs added, all measured), then aims at profile_name (any existing profile, any "
        "case; with several and no profile_name it stops and lists them, so ask the user which). It stops, "
        "changing nothing, if The Master doesn't take that profile. Songs loose in References (no subfolders) "
        "make 'Overlord References'. Then it runs START OVER (every Mix System plugin to pass-through), "
        "exports once so The Master and the Servants hear the song, PRESCRIBEs, and compares the bounce to the "
        "references. Then it waits: show the user the plan (balance_faders first: the level moves). step 'apply' (only "
        "with the user's OK): the BALANCE moves on the track faders, then APPLY, export, "
        "REFINE, final export, and before/after against the references. Calling mix_it is the user's go-ahead for "
        "START OVER: confirm with them first that they want the Mix System to remix this song."))
    @_blocking
    def mix_it(step: Literal["plan", "apply"] = "plan", references_folder: str | None = None,
               profile_name: str | None = None) -> dict:
        global mix_job
        if cd is None:
            raise RuntimeError("Castle Danger Link is off")
        if mix_job is None:
            def balance(moves):
                _, mx = _need_surface()
                return mx.apply_balance(moves)
            mix_job = mixflow.MixJob(cd, balance)
        return mix_job.start(step, references_folder, profile_name)

    @app.tool(description="Progress and result of mix_it. Poll every 20-30 s while state is 'running'.")
    @_blocking
    def mix_status() -> dict:
        if mix_job is None:
            return {"state": "idle"}
        return mix_job.status()

    @app.tool(description=(
        "Make (or add to) one of The Master's MY PROFILES from songs on this computer: The Master links them into "
        "its profile folder and measures them in the background (a few seconds a song). Needs The Master 1.19+."))
    @_blocking
    def make_profile(name: str, song_paths: list[str]) -> dict:
        if cd is None:
            raise RuntimeError("Castle Danger Link is off")
        from pathlib import Path as _P
        paths = [str(_P(p).expanduser().resolve()) for p in song_paths]
        res = cd.master_command("make-profile", name, songs=paths)
        mine = (res.get("report") or {}).get("my_profiles", [])
        return {"ok": res["ok"], "note": res.get("error"), "my_profiles": mine,
                "next": "Measuring takes a few seconds a song: check master_report's my_profiles, then master_step genre <name>."}

    # ---------------------------------------------------- Studio Pro app
    @app.tool(description="Diagnostics: list what macOS can see in Studio Pro's front window (each control's role, "
                          "name, description and value, and the window's document path if it has one). Read-only.")
    @_blocking
    def inspect_window(limit: Annotated[int, Field(ge=10, le=2000)] = 400) -> dict:
        return studio_app.inspect_front_window(limit)

    @app.tool(description="List a Studio Pro menu's items, e.g. ['Song'] or ['Song','Export']. Empty list returns the menu bar.")
    @_blocking
    def list_menu(path: list[str] | None = None) -> dict:
        if not path:
            return {"menu_bar": studio_app.menu_bar()}
        resolved = studio_app.resolve_menu_path(path)
        return {"menu": resolved, "items": studio_app.menu_items(resolved)}

    @app.tool(description="Click a Studio Pro menu command, e.g. ['Edit','Undo'] or ['Song','Export Mixdown']. Matching is loose.")
    @_blocking
    def click_menu(path: list[str]) -> dict:
        return {"clicked": studio_app.click_menu(path)}

    @app.tool(description="Send a keyboard shortcut to Studio Pro, e.g. 'cmd+s', 'space', 'return', 'escape', 'shift+cmd+e'.")
    @_blocking
    def press_keys(combo: str) -> dict:
        return {"pressed": studio_app.key(combo), "windows": studio_app.windows()}

    # -------------------------------------------------------- bounce & measure
    @app.tool(description="Bounce the song (Session > Export Mixdown, confirms the dialog) and wait for the file in the bounce folder. Returns the file and a quick analysis.")
    @_blocking
    def export_mixdown(timeout_s: Annotated[int, Field(ge=10, le=3600)] = 900, analyze: bool = True) -> dict:
        out = export.export("mixdown", timeout=timeout_s)
        if analyze and out["files"]:
            rep = analysis.analyze_file(out["files"][-1])
            out["analysis"] = {k: rep[k] for k in ("loudness", "peaks", "dynamics", "notes")}
        return out

    @app.tool(description="Export stems (Session > Export Stems, confirms the dialog) and wait for the files.")
    @_blocking
    def export_stems(timeout_s: Annotated[int, Field(ge=10, le=3600)] = 1800) -> dict:
        return export.export("stems", timeout=timeout_s)

    @app.tool(description="Newest audio files in the bounce folder and in Studio Pro's export folder.")
    @_blocking
    def list_bounces(limit: Annotated[int, Field(ge=1, le=200)] = 20) -> dict:
        known = export.studio_export_dir()
        return {"folder": str(config.bounce_dir()), "studio_export_folder": str(known) if known else None,
                "files": export.list_bounces(limit)}

    @app.tool(description="The folder Studio Pro's Export Mixdown dialog saves to. Overlord learns it by "
                          "itself the first time it finds a bounce there; set it here to tell it up front, or "
                          "clear=True to forget it. Bounces found there are used where they are.")
    @_blocking
    def export_folder(path: str | None = None, clear: bool = False) -> dict:
        if clear:
            export.set_studio_export_dir(None)
        elif path:
            p = Path(path).expanduser()
            try:
                os.listdir(p)
            except FileNotFoundError:
                raise ValueError(f"{p} doesn't exist (is the drive plugged in, or the share mounted?)") from None
            except NotADirectoryError:
                raise ValueError(f"{p} is a file, not a folder") from None
            except PermissionError:
                raise ValueError(f"macOS won't let Overlord read {p}. Give Claude access: System Settings > Privacy & "
                                 "Security > Full Disk Access (or Files & Folders > Removable / Network Volumes), "
                                 "then quit and reopen Claude.") from None
            export.set_studio_export_dir(p)
        known = export.studio_export_dir()
        return {"studio_export_folder": str(known) if known else None, "bounce_folder": str(config.bounce_dir())}

    @app.tool(description="Measure an audio file: loudness (LUFS, range), true peak, clipping, dynamics, tonal balance by band, stereo width/phase, plus plain-language notes. Omit path for the newest bounce.")
    @_blocking
    def analyze_audio(path: str | None = None) -> dict:
        target = path or export.latest_bounce()
        if not target:
            raise FileNotFoundError("no path given and the bounce folder is empty")
        return analysis.analyze_file(target)

    @app.tool(description="Compare a mix to a reference song, loudness-matched: tonal balance differences per band and third-octave, loudness, dynamics and width deltas, with notes. Omit mix_path for the newest bounce.")
    @_blocking
    def compare_to_reference(reference_path: str, mix_path: str | None = None) -> dict:
        target = mix_path or export.latest_bounce()
        if not target:
            raise FileNotFoundError("no mix_path given and the bounce folder is empty")
        return analysis.compare(target, reference_path)

    @app.tool(description="Analyze a folder of stems: each stem's loudness and peak, its level relative to the sum, its main frequency band, and which stems compete in the same band.")
    @_blocking
    def analyze_stems(folder: str) -> dict:
        return analysis.analyze_stems(folder)

    return app


def main() -> None:
    global surface, mixer, link, mcp_server

    def outgoing(msg):
        if link is not None:
            link.send(msg)

    surface = MCUSurface(outgoing)
    link = MidiLink(surface.handle)
    link.open()
    mixer = Mixer(surface)
    if link.midi_out is not None:
        try:
            surface.enable_meters()
        except Exception:
            log.exception("enabling meters failed")
    log.info("bounce folder: %s", config.bounce_dir())
    global cd
    cd = cdlink.CDLink()
    cd.start()
    mcp_server = build_server()
    try:
        mcp_server.run("stdio")
    finally:
        link.close()
        cd.stop()


if __name__ == "__main__":
    main()
