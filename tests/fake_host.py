"""A pretend Studio Pro that speaks Mackie Control the way the real one does (tests only).

Modelled on behaviour seen on Studio Pro 8:
* Pan Overview: names on top, VOLUMES on the bottom row; knobs pan each track.
* Pressing Pan toggles to Pan Focus: knob 1 = selected track's "Pan L/R" with readout,
  strip 8 shows the selected track's name. Press Pan again to go back.
* The display redraws ~0.15 s after a change; one knob tick = 2% pan.
* Select is exclusive.
"""

from __future__ import annotations

import threading

from overlord.mcu import BUTTONS, FADER_MAX, MCUSurface


class FakeStudio:
    def __init__(self, tracks: list[str], lcd_delay: float = 0.15, last_bank_fills: bool = False,
                 automated: set[int] | None = None, multi_selected: set[int] | None = None):
        self.tracks = tracks
        self.last_bank_fills = last_bank_fills   # Studio Pro: the last bank shifts by fewer than 8
        self.automated = automated or set()      # tracks whose volume automation (Read) holds the fader
        self.offset = 0
        self.faders = {i: 0.76 for i in range(len(tracks))}
        self.pans = {i: 0 for i in range(len(tracks))}  # -100..100
        self.mutes = {i: False for i in range(len(tracks))}
        self.arms = {i: False for i in range(len(tracks))}
        self.selected: int | None = None
        self.multi = set(multi_selected or ())   # several tracks selected: their faders move together
        self.view = "overview"
        self.lcd_delay = lcd_delay
        self.surface = MCUSurface(self.receive)
        self.sent_back: list[list[int]] = []

    # host -> surface
    def push(self, msg):
        self.surface.handle(msg)

    def lcd(self, row: int, text: str):
        data = [ord(c) for c in text.ljust(56)[:56]]
        self.push([0xF0, 0x00, 0x00, 0x66, 0x14, 0x12, row * 56, *data, 0xF7])

    @staticmethod
    def pan_text(v):
        return "<C>" if v == 0 else (f"L{-v}" if v < 0 else f"R{v}")

    def _redraw(self):
        names, values = "", ""
        if self.view == "focus" and self.selected is not None:
            names = "Pan L/R".ljust(7) + " " * 42 + self.tracks[self.selected][:7].ljust(7)
            values = self.pan_text(self.pans[self.selected]).ljust(7) + " " * 42 + "Simple "
        else:
            for strip in range(8):
                t = self.offset + strip
                names += (self.tracks[t][:7] if t < len(self.tracks) else "").ljust(7)
                values += ("-1.0" if t < len(self.tracks) else "").ljust(7)
        self.lcd(0, names)
        self.lcd(1, values)

    def refresh(self, delayed: bool = False):
        if delayed and self.lcd_delay:
            threading.Timer(self.lcd_delay, self._redraw).start()
        else:
            self._redraw()
        if delayed:
            if self.view == "overview":   # a bank change: Studio Pro sends the new channels' faders too
                for strip in range(8):
                    t = self.offset + strip
                    v = round(self.faders.get(t, 0.0) * FADER_MAX)
                    self.push([0xE0 | strip, v & 0x7F, v >> 7])
                    self.push([0x90, 0x18 + strip, 0x7F if self._is_sel(t) else 0])
            return
        for strip in range(8):
            t = self.offset + strip
            v = round(self.faders.get(t, 0.0) * FADER_MAX)
            self.push([0xE0 | strip, v & 0x7F, v >> 7])
            self.push([0x90, 0x10 + strip, 0x7F if self.mutes.get(t) else 0])
            self.push([0x90, 0x18 + strip, 0x7F if self._is_sel(t) else 0])

    def _is_sel(self, t):
        return t == self.selected or t in self.multi

    # surface -> host
    def receive(self, msg):
        self.sent_back.append(msg)
        status = msg[0]
        if status == 0x90 and msg[2] == 0x7F:
            note = msg[1]
            if note == BUTTONS["bank_right"] and self.offset + 8 < len(self.tracks):
                self.offset += 8
                if self.last_bank_fills:
                    self.offset = min(self.offset, len(self.tracks) - 8)
                self.refresh(delayed=True)
            elif note == BUTTONS["bank_left"] and self.offset > 0:
                self.offset = max(0, self.offset - 8)
                self.refresh(delayed=True)
            elif note == BUTTONS["assign_pan"]:
                self.view = "focus" if self.view == "overview" else "overview"
                self.refresh(delayed=True)
            elif 0x10 <= note < 0x18:
                t = self.offset + note - 0x10
                self.mutes[t] = not self.mutes[t]
                self.push([0x90, note, 0x7F if self.mutes[t] else 0])
            elif 0x00 <= note < 0x08:
                t = self.offset + note
                self.arms[t] = not self.arms[t]
                self.push([0x90, note, 0x7F if self.arms[t] else 0])
            elif 0x18 <= note < 0x20:
                self.selected = self.offset + note - 0x18
                # Studio Pro: record arm follows selection
                for t in self.arms:
                    self.arms[t] = t == self.selected
                for strip in range(8):
                    self.push([0x90, strip, 0x7F if self.arms.get(self.offset + strip) else 0])
                for strip in range(8):
                    self.push([0x90, 0x18 + strip, 0x7F if self.offset + strip == self.selected else 0])
                if self.view == "focus":
                    self.refresh(delayed=True)
            elif 0x20 <= note < 0x28:  # v-pot push: reset pan
                t = self._knob_target(note - 0x20)
                if t is not None:
                    self.pans[t] = 0
                    self.refresh(delayed=True)
        elif status & 0xF0 == 0xE0 and (status & 0x0F) < 8:
            t = self.offset + (status & 0x0F)
            if t in self.automated:   # automation puts it straight back
                v = round(self.faders[t] * FADER_MAX)
                threading.Timer(0.05, lambda st=status, v=v: self.push([st, v & 0x7F, v >> 7])).start()
                return
            new = ((msg[2] << 7) | msg[1]) / FADER_MAX
            if t in self.multi and len(self.multi) > 1:   # Studio Pro: one selected fader moves them all
                d = new - self.faders[t]
                for o in self.multi:
                    self.faders[o] = min(1.0, max(0.0, self.faders[o] + d))
                return
            self.faders[t] = new
        elif status == 0xB0 and 0x10 <= msg[1] < 0x18:
            val = msg[2]
            ticks = -(val & 0x3F) if val & 0x40 else val
            t = self._knob_target(msg[1] - 0x10)
            if t is not None:
                self.pans[t] = max(-100, min(100, self.pans[t] + ticks * 2))
                self.refresh(delayed=True)

    def _knob_target(self, strip: int):
        if self.view == "focus":
            return self.selected if strip == 0 else None
        t = self.offset + strip
        return t if t < len(self.tracks) else None
