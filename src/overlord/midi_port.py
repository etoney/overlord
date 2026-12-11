"""MIDI plumbing between Overlord and Studio Pro (python-rtmidi / CoreMIDI).

Two ways to connect:

* Virtual ports (default): Overlord creates a MIDI port named "Overlord" while
  it runs. Zero setup, but the port only exists while Claude has Overlord
  running, so open Overlord before (or re-select it in) Studio Pro.
* Named ports: set OVERLORD_MIDI_IN / OVERLORD_MIDI_OUT to existing ports,
  e.g. two IAC Driver buses. They always exist, so Studio Pro never loses them.
"""

from __future__ import annotations

import logging
import os
from typing import Callable

log = logging.getLogger("overlord.midi")

VIRTUAL_NAME = os.environ.get("OVERLORD_PORT_NAME", "Overlord")


class MidiLink:
    def __init__(self, on_message: Callable[[list[int]], None]):
        self.on_message = on_message
        self.midi_in = None
        self.midi_out = None
        self.description = "not connected"
        self.error: str | None = None

    def open(self) -> None:
        try:
            import rtmidi  # python-rtmidi
        except ImportError as exc:  # pragma: no cover - depends on platform
            self.error = f"python-rtmidi is not installed: {exc}"
            log.error(self.error)
            return

        in_name = os.environ.get("OVERLORD_MIDI_IN")  # port Overlord LISTENS on (Studio Pro sends to it)
        out_name = os.environ.get("OVERLORD_MIDI_OUT")  # port Overlord SENDS on (Studio Pro receives from it)

        try:
            self.midi_in = rtmidi.MidiIn(name="Overlord")
            self.midi_in.ignore_types(sysex=False, timing=True, active_sense=True)
            self.midi_out = rtmidi.MidiOut(name="Overlord")

            if not (in_name or out_name):
                # Prefer the permanent IAC buses when they exist: every running copy of
                # Overlord can share them, so Studio Pro can't pick the "wrong" one.
                ins = [p for p in self.midi_in.get_ports() if "overlord in" in p.lower()]
                outs = [p for p in self.midi_out.get_ports() if "overlord out" in p.lower()]
                if ins and outs:
                    in_name, out_name = "Overlord In", "Overlord Out"

            if in_name or out_name:
                self._open_named(self.midi_in, in_name, "input")
                self._open_named(self.midi_out, out_name, "output")
                self.description = f"listening on '{in_name}', sending on '{out_name}'"
            else:
                self.midi_in.open_virtual_port(VIRTUAL_NAME)
                self.midi_out.open_virtual_port(VIRTUAL_NAME)
                self.description = f"virtual port '{VIRTUAL_NAME}'"

            self.midi_in.set_callback(self._callback)
            self.error = None
            log.info("MIDI open: %s", self.description)
        except Exception as exc:  # pragma: no cover - hardware dependent
            self.error = f"could not open MIDI: {exc}"
            log.error(self.error)

    @staticmethod
    def _open_named(port, wanted: str | None, kind: str) -> None:
        if not wanted:
            raise RuntimeError(f"OVERLORD_MIDI_IN and OVERLORD_MIDI_OUT must both be set (missing {kind})")
        names = port.get_ports()
        for i, name in enumerate(names):
            if wanted.lower() in name.lower():
                port.open_port(i)
                return
        raise RuntimeError(f"no MIDI {kind} named like '{wanted}'. Available: {names}")

    def _callback(self, event, _data=None) -> None:
        message, _delta = event
        try:
            self.on_message(list(message))
        except Exception:  # never let a bad message kill the MIDI thread
            log.exception("error handling MIDI message %s", message)

    def send(self, msg: list[int]) -> None:
        if self.midi_out is None:
            raise RuntimeError(self.error or "MIDI is not open")
        self.midi_out.send_message(msg)

    def ports(self) -> dict:
        try:
            import rtmidi
        except ImportError:
            return {"inputs": [], "outputs": []}
        return {"inputs": rtmidi.MidiIn().get_ports(), "outputs": rtmidi.MidiOut().get_ports()}

    def close(self) -> None:
        for p in (self.midi_in, self.midi_out):
            if p is not None:
                try:
                    p.close_port()
                except Exception:
                    pass
