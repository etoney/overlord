"""Mackie Control Universal (MCU) protocol, from the surface's side.

Overlord pretends to be a Mackie Control surface. Studio Pro talks to it the
same way it would talk to real hardware: it sends track names to the "LCD",
fader positions, and button LEDs; Overlord sends fader moves, knob turns and
button presses back.

This module has no MIDI dependency. `MCUSurface` is given a `send` callable
(raw MIDI bytes out) and is fed incoming raw messages via `handle()`, which
keeps the tests runnable on any machine.
"""

from __future__ import annotations

import collections
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

STRIPS = 8
MASTER = 8  # pitch-bend channel 9 is the master fader
LCD_WIDTH = 56  # characters per LCD row (7 per strip)
SYSEX_HEADER = (0x00, 0x00, 0x66)
DEVICE_MCU = 0x14
DEVICE_MCU_XT = 0x15

# --- Note numbers for buttons (surface -> host presses, host -> surface LEDs)
REC_ARM = 0x00
SOLO = 0x08
MUTE = 0x10
SELECT = 0x18
VPOT_PUSH = 0x20
FADER_TOUCH = 0x68  # 0x68-0x6F strips, 0x70 master

BUTTONS: dict[str, int] = {
    # knob (v-pot) assignment
    "assign_track": 0x28,
    "assign_send": 0x29,
    "assign_pan": 0x2A,
    "assign_plugin": 0x2B,
    "assign_eq": 0x2C,
    "assign_instrument": 0x2D,
    # banking
    "bank_left": 0x2E,
    "bank_right": 0x2F,
    "channel_left": 0x30,
    "channel_right": 0x31,
    "flip": 0x32,
    "global_view": 0x33,
    "name_value": 0x34,
    "smpte_beats": 0x35,
    # function keys
    **{f"f{i + 1}": 0x36 + i for i in range(8)},
    # global view / modifiers
    "midi_tracks": 0x3E,
    "inputs": 0x3F,
    "audio_tracks": 0x40,
    "audio_instruments": 0x41,
    "aux": 0x42,
    "busses": 0x43,
    "outputs": 0x44,
    "user": 0x45,
    "shift": 0x46,
    "option": 0x47,
    "control": 0x48,
    "alt": 0x49,
    # automation
    "read": 0x4A,
    "write": 0x4B,
    "trim": 0x4C,
    "touch": 0x4D,
    "latch": 0x4E,
    "group": 0x4F,
    # utilities
    "save": 0x50,
    "undo": 0x51,
    "cancel": 0x52,
    "enter": 0x53,
    # transport
    "marker": 0x54,
    "nudge": 0x55,
    "cycle": 0x56,
    "drop": 0x57,
    "replace": 0x58,
    "click": 0x59,
    "solo_global": 0x5A,
    "rewind": 0x5B,
    "fast_forward": 0x5C,
    "stop": 0x5D,
    "play": 0x5E,
    "record": 0x5F,
    # navigation
    "up": 0x60,
    "down": 0x61,
    "left": 0x62,
    "right": 0x63,
    "zoom": 0x64,
    "scrub": 0x65,
}

KNOB_MODES = {
    "track": "assign_track",
    "send": "assign_send",
    "pan": "assign_pan",
    "plugin": "assign_plugin",
    "eq": "assign_eq",
    "instrument": "assign_instrument",
}

FADER_MAX = 0x3FFF


def strip_button(kind: int, strip: int) -> int:
    if not 0 <= strip < STRIPS:
        raise ValueError(f"strip must be 0-{STRIPS - 1}, got {strip}")
    return kind + strip


@dataclass
class Strip:
    index: int
    fader: float = 0.0  # 0.0-1.0 as last reported by the host
    fader_known: bool = False
    rec: bool = False
    solo: bool = False
    mute: bool = False
    select: bool = False
    ring: int = 0  # raw v-pot LED ring value
    meter: int = 0  # 0-13, last meter level the host sent
    meter_time: float = 0.0
    overload: bool = False

    def ring_position(self) -> int:
        return self.ring & 0x0F

    def ring_mode(self) -> int:
        return (self.ring >> 4) & 0x03


@dataclass
class SurfaceState:
    strips: list[Strip] = field(default_factory=lambda: [Strip(i) for i in range(STRIPS)])
    master_fader: float = 0.0
    master_known: bool = False
    lcd: list[str] = field(default_factory=lambda: [" " * LCD_WIDTH, " " * LCD_WIDTH])
    leds: dict[int, bool] = field(default_factory=dict)
    timecode: list[str] = field(default_factory=lambda: [" "] * 10)
    host_seen: float = 0.0  # time of last message from the host
    lcd_changed: float = 0.0
    messages_in: int = 0


def _clean_char(code: int) -> str:
    if 0x20 <= code < 0x7F:
        return chr(code)
    return " "


class MCUSurface:
    """A software Mackie Control surface."""

    def __init__(self, send: Callable[[list[int]], None], device_id: int = DEVICE_MCU):
        self._send = send
        self.device_id = device_id
        self.state = SurfaceState()
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self.serial = [0x4F, 0x56, 0x45, 0x52, 0x4C, 0x52, 0x44]  # "OVERLRD"
        self.log_in: collections.deque = collections.deque(maxlen=400)
        self.log_out: collections.deque = collections.deque(maxlen=200)

    # ------------------------------------------------------------------ out
    def send(self, msg: list[int]) -> None:
        self.log_out.append((time.time(), list(msg)))
        self._send(list(msg))

    def press(self, note: int, hold: float = 0.03) -> None:
        """Press and release a button."""
        self.send([0x90, note, 0x7F])
        time.sleep(hold)
        self.send([0x90, note, 0x00])

    def press_named(self, name: str) -> None:
        if name not in BUTTONS:
            raise KeyError(f"unknown button '{name}'")
        self.press(BUTTONS[name])

    def set_fader(self, strip: int, position: float) -> None:
        """Move a fader. strip 0-7, or MASTER (8). position 0.0-1.0."""
        if not (0 <= strip <= MASTER):
            raise ValueError("strip must be 0-8")
        position = min(1.0, max(0.0, float(position)))
        value = round(position * FADER_MAX)
        touch = FADER_TOUCH + strip
        self.send([0x90, touch, 0x7F])  # touch the fader first, like a hand would
        time.sleep(0.01)
        self.send([0xE0 | strip, value & 0x7F, (value >> 7) & 0x7F])
        time.sleep(0.03)
        self.send([0x90, touch, 0x00])
        with self.lock:
            if strip == MASTER:
                self.state.master_fader = position
                self.state.master_known = True
            else:
                s = self.state.strips[strip]
                s.fader = position
                s.fader_known = True

    def turn_knob(self, strip: int, ticks: int, max_step: int = 8) -> None:
        """Turn a v-pot by relative ticks (+ clockwise, - counter-clockwise)."""
        if not 0 <= strip < STRIPS:
            raise ValueError("strip must be 0-7")
        cc = 0x10 + strip
        remaining = int(ticks)
        while remaining:
            step = max(-max_step, min(max_step, remaining))
            value = step if step > 0 else 0x40 | (-step)
            self.send([0xB0, cc, value])
            remaining -= step
            time.sleep(0.01)

    def enable_meters(self) -> None:
        """Ask the host to send level meters for all strips (signal + LCD meter mode)."""
        for strip in range(STRIPS):
            self.send([0xF0, *SYSEX_HEADER, self.device_id, 0x20, strip, 0x07, 0xF7])

    # ------------------------------------------------------------------- in
    def handle(self, msg: list[int]) -> None:
        if not msg:
            return
        status = msg[0]
        self.log_in.append((time.time(), list(msg)))
        with self.lock:
            self.state.host_seen = time.time()
            self.state.messages_in += 1
            kind = status & 0xF0
            if status == 0xF0:
                self._handle_sysex(msg)
            elif kind == 0x90 and len(msg) >= 3:
                self._handle_led(msg[1], msg[2])
            elif kind == 0xE0 and len(msg) >= 3:
                ch = status & 0x0F
                pos = ((msg[2] << 7) | msg[1]) / FADER_MAX
                if ch == MASTER:
                    self.state.master_fader = pos
                    self.state.master_known = True
                elif ch < STRIPS:
                    self.state.strips[ch].fader = pos
                    self.state.strips[ch].fader_known = True
            elif kind == 0xB0 and len(msg) >= 3:
                cc, val = msg[1], msg[2]
                if 0x30 <= cc <= 0x37:
                    self.state.strips[cc - 0x30].ring = val
                elif 0x40 <= cc <= 0x49:
                    # timecode digits, right to left
                    self.state.timecode[9 - (cc - 0x40)] = _clean_char((val & 0x3F) + (0x40 if (val & 0x3F) < 0x20 else 0))
            elif kind == 0xD0 and len(msg) >= 2:
                strip = (msg[1] >> 4) & 0x0F
                level = msg[1] & 0x0F
                if strip < STRIPS:
                    s = self.state.strips[strip]
                    if level == 0x0E:
                        s.overload = True
                    elif level == 0x0F:
                        s.overload = False
                    else:
                        s.meter = level
                        s.meter_time = time.time()
            self.changed.notify_all()

    def _handle_led(self, note: int, velocity: int) -> None:
        on = velocity > 0
        self.state.leds[note] = on
        if note < 0x20:
            group, strip = divmod(note, 8)
            s = self.state.strips[strip]
            if group == 0:
                s.rec = on
            elif group == 1:
                s.solo = on
            elif group == 2:
                s.mute = on
            elif group == 3:
                s.select = on

    def _handle_sysex(self, msg: list[int]) -> None:
        if len(msg) < 7 or tuple(msg[1:4]) != SYSEX_HEADER:
            return
        device, command = msg[4], msg[5]
        if device not in (DEVICE_MCU, DEVICE_MCU_XT):
            return
        body = msg[6:-1] if msg[-1] == 0xF7 else msg[6:]
        if command == 0x12 and body:  # LCD text
            offset = body[0]
            text = "".join(_clean_char(c) for c in body[1:])
            self._write_lcd(offset, text)
        elif command == 0x00:  # device query -> host connection query
            self.send([0xF0, *SYSEX_HEADER, self.device_id, 0x01, *self.serial, 0x00, 0x00, 0x00, 0x00, 0xF7])
        elif command == 0x02:  # host connection reply -> confirm
            self.send([0xF0, *SYSEX_HEADER, self.device_id, 0x03, *self.serial, 0xF7])
        elif command == 0x1A:  # serial number request
            self.send([0xF0, *SYSEX_HEADER, self.device_id, 0x1B, *self.serial, 0xF7])

    def _write_lcd(self, offset: int, text: str) -> None:
        full = self.state.lcd[0] + self.state.lcd[1]
        full = list(full)
        for i, ch in enumerate(text):
            pos = offset + i
            if pos < len(full):
                full[pos] = ch
        joined = "".join(full)
        self.state.lcd = [joined[:LCD_WIDTH], joined[LCD_WIDTH:]]
        self.state.lcd_changed = time.time()

    # ---------------------------------------------------------------- reads
    def lcd_cells(self, row: int) -> list[str]:
        with self.lock:
            line = self.state.lcd[row]
        return [line[i * 7:(i + 1) * 7].strip() for i in range(STRIPS)]

    def wait_quiet(self, quiet: float = 0.15, timeout: float = 1.5) -> None:
        """Wait until the host has stopped sending for `quiet` seconds."""
        end = time.time() + timeout
        while time.time() < end:
            with self.lock:
                last = self.state.host_seen
            if time.time() - last >= quiet:
                return
            time.sleep(0.03)

    def wait_display(self, since: float, timeout: float = 1.0, settle: float = 0.12) -> bool:
        """Wait for an LCD update after `since` (Studio Pro redraws a moment late).
        Returns True if the display changed."""
        end = time.time() + timeout
        while time.time() < end:
            with self.lock:
                changed = self.state.lcd_changed
            if changed > since:
                # let the rest of the redraw arrive
                while time.time() < end:
                    with self.lock:
                        last = self.state.lcd_changed
                    if time.time() - last >= settle:
                        return True
                    time.sleep(0.02)
                return True
            time.sleep(0.02)
        return False

    def push_knob(self, strip: int) -> None:
        """Press a v-pot. In Studio Pro this resets the parameter to its default."""
        self.press(strip_button(VPOT_PUSH, strip))

    def snapshot(self) -> dict:
        with self.lock:
            names = self.lcd_cells(0)
            values = self.lcd_cells(1)
            now = time.time()
            strips = []
            for s in self.state.strips:
                strips.append({
                    "strip": s.index + 1,
                    "name": names[s.index],
                    "display": values[s.index],
                    "fader": round(s.fader, 4) if s.fader_known else None,
                    "mute": s.mute,
                    "solo": s.solo,
                    "rec_arm": s.rec,
                    "selected": s.select,
                    "knob_ring": s.ring_position(),
                    "meter": s.meter if now - s.meter_time < 1.0 else 0,
                    "clipped": s.overload,
                })
            return {
                "strips": strips,
                "master_fader": round(self.state.master_fader, 4) if self.state.master_known else None,
                "lcd": list(self.state.lcd),
                "host_seen_seconds_ago": round(now - self.state.host_seen, 1) if self.state.host_seen else None,
            }
