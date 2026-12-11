"""A pretend Studio Pro that speaks Mackie Control, for tests."""

from __future__ import annotations

from overlord.mcu import BUTTONS, FADER_MAX, MCUSurface


class FakeStudio:
    def __init__(self, tracks: list[str]):
        self.tracks = tracks
        self.offset = 0
        self.faders = {i: 0.5 for i in range(len(tracks))}
        self.pans = {i: 0 for i in range(len(tracks))}  # -100..100
        self.mutes = {i: False for i in range(len(tracks))}
        self.mode = "pan"
        self.surface = MCUSurface(self.receive)
        self.sent_back: list[list[int]] = []

    # host -> surface
    def push(self, msg):
        self.surface.handle(msg)

    def lcd(self, row: int, text: str):
        data = [ord(c) for c in text.ljust(56)[:56]]
        self.push([0xF0, 0x00, 0x00, 0x66, 0x14, 0x12, row * 56, *data, 0xF7])

    def pan_text(self, v):
        return "<C>" if v == 0 else (f"L{-v}" if v < 0 else f"R{v}")

    def refresh(self):
        names, values = "", ""
        for strip in range(8):
            t = self.offset + strip
            names += (self.tracks[t][:6] if t < len(self.tracks) else "").ljust(7)
            values += (self.pan_text(self.pans[t]) if t < len(self.tracks) else "").ljust(7)
        self.lcd(0, names)
        self.lcd(1, values)
        for strip in range(8):
            t = self.offset + strip
            pos = self.faders.get(t, 0.0)
            v = round(pos * FADER_MAX)
            self.push([0xE0 | strip, v & 0x7F, v >> 7])
            self.push([0x90, 0x10 + strip, 0x7F if self.mutes.get(t) else 0])

    # surface -> host
    def receive(self, msg):
        self.sent_back.append(msg)
        status = msg[0]
        if status == 0x90 and msg[2] == 0x7F:
            note = msg[1]
            if note == BUTTONS["bank_right"] and self.offset + 8 < len(self.tracks):
                self.offset += 8
                self.refresh()
            elif note == BUTTONS["bank_left"] and self.offset > 0:
                self.offset = max(0, self.offset - 8)
                self.refresh()
            elif note == BUTTONS["assign_pan"]:
                self.mode = "pan"
                self.refresh()
            elif 0x10 <= note < 0x18:
                t = self.offset + note - 0x10
                self.mutes[t] = not self.mutes[t]
                self.push([0x90, note, 0x7F if self.mutes[t] else 0])
        elif status & 0xF0 == 0xE0 and (status & 0x0F) < 8:
            t = self.offset + (status & 0x0F)
            self.faders[t] = ((msg[2] << 7) | msg[1]) / FADER_MAX
        elif status == 0xB0 and 0x10 <= msg[1] < 0x18:
            strip = msg[1] - 0x10
            val = msg[2]
            ticks = -(val & 0x3F) if val & 0x40 else val
            t = self.offset + strip
            self.pans[t] = max(-100, min(100, self.pans[t] + ticks * 2))  # 2% per tick
            self.refresh()
