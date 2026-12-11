"""High-level mixer control on top of the Mackie Control surface.

Adds what the raw protocol lacks: finding tracks by name across banks,
faders in dB (via a calibration curve), and setting knob values to a target
by turning and reading Studio Pro's display back.
"""

from __future__ import annotations

import math
import re
import time

from . import config
from .mcu import KNOB_MODES, MASTER, MUTE, REC_ARM, SELECT, SOLO, STRIPS, MCUSurface, strip_button

# Position (0-1) -> dB. A starting estimate only: run the fader calibration once
# (see README) so dB values match what Studio Pro's mixer shows.
DEFAULT_FADER_CURVE: list[tuple[float, float]] = [
    (0.0, -144.0),
    (0.02, -80.0),
    (0.10, -50.0),
    (0.20, -36.0),
    (0.30, -26.0),
    (0.40, -18.0),
    (0.50, -12.0),
    (0.60, -7.0),
    (0.70, -3.0),
    (0.77, 0.0),
    (0.85, 3.0),
    (0.93, 6.5),
    (1.00, 10.0),
]


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def parse_number(text: str) -> float | None:
    """First number in a display cell, e.g. '-3.5dB' -> -3.5, '1.2k' -> 1200."""
    m = re.search(r"([-+]?\d+(?:\.\d+)?)\s*([kK])?", text or "")
    if not m:
        return None
    value = float(m.group(1))
    if m.group(2):
        value *= 1000
    return value


def parse_pan(text: str) -> float | None:
    """Pan text from the display -> -100 (hard left) .. +100 (hard right)."""
    t = (text or "").strip().upper().replace(" ", "")
    if not t:
        return None
    if t in {"C", "<C>", "CENTER", "CENTRE", "0", "<0>"}:
        return 0.0
    m = re.match(r"^<?([LR])(\d+)>?$", t) or re.match(r"^<?(\d+)([LR])>?$", t)
    if m:
        a, b = m.groups()
        side, amount = (a, b) if a in "LR" else (b, a)
        return -float(amount) if side == "L" else float(amount)
    num = parse_number(t)
    return num


class Mixer:
    def __init__(self, surface: MCUSurface):
        self.s = surface
        self.knob_mode: str | None = None

    # ------------------------------------------------------------ calibration
    def fader_curve(self) -> list[tuple[float, float]]:
        pts = config.load_settings().get("fader_curve")
        if pts:
            return sorted((float(p), float(d)) for p, d in pts)
        return DEFAULT_FADER_CURVE

    def is_calibrated(self) -> bool:
        return bool(config.load_settings().get("fader_curve"))

    def save_fader_curve(self, points: list[tuple[float, float]]) -> None:
        if len(points) < 3:
            raise ValueError("need at least 3 (position, dB) points")
        settings = config.load_settings()
        pts = sorted((float(p), float(d)) for p, d in points)
        if not any(p == 0.0 for p, _ in pts):
            pts.insert(0, (0.0, -144.0))
        settings["fader_curve"] = pts
        config.save_settings(settings)

    def pos_to_db(self, pos: float) -> float:
        curve = self.fader_curve()
        if pos <= curve[0][0]:
            return curve[0][1]
        for (p0, d0), (p1, d1) in zip(curve, curve[1:]):
            if pos <= p1:
                return d0 + (d1 - d0) * (pos - p0) / (p1 - p0)
        return curve[-1][1]

    def db_to_pos(self, db: float) -> float:
        curve = self.fader_curve()
        if db <= curve[0][1]:
            return curve[0][0]
        for (p0, d0), (p1, d1) in zip(curve, curve[1:]):
            if db <= d1:
                return p0 + (p1 - p0) * (db - d0) / (d1 - d0)
        return curve[-1][0]

    # -------------------------------------------------------------- tracks
    def set_knob_mode(self, mode: str) -> None:
        mode = mode.lower()
        if mode not in KNOB_MODES:
            raise ValueError(f"knob mode must be one of {sorted(KNOB_MODES)}")
        self.s.press_named(KNOB_MODES[mode])
        self.knob_mode = mode
        self.s.wait_quiet()

    def names(self) -> list[str]:
        return self.s.lcd_cells(0)

    def _bank(self, direction: str) -> bool:
        """Press bank left/right; True if the display changed."""
        before = self.s.state.lcd[0]
        self.s.press_named(f"bank_{direction}")
        self.s.wait_quiet(0.2, 2.0)
        return self.s.state.lcd[0] != before

    @staticmethod
    def _score(cell: str, wanted: str) -> int:
        """3 exact, 2 truncated/prefix, 1 abbreviation (letters in order), 0 no match."""
        if not cell:
            return 0
        if cell == wanted:
            return 3
        if wanted.startswith(cell) or cell.startswith(wanted):
            return 2
        if cell[0] == wanted[0]:
            it = iter(wanted)
            if all(ch in it for ch in cell):
                return 1
        return 0

    def _match(self, wanted: str) -> int | None:
        w = _norm(wanted)
        names = self.names()
        scores = [self._score(_norm(c), w) for c in names]
        best = max(scores)
        if best == 0:
            return None
        hits = [i for i, sc in enumerate(scores) if sc == best]
        if len(hits) > 1:
            shown = ", ".join(f"strip {i + 1} '{names[i]}'" for i in hits)
            raise LookupError(
                f"'{wanted}' is ambiguous on the display ({shown}); names are shortened to ~6 letters. "
                "Use the strip number instead, or rename the tracks so they differ in the first letters."
            )
        return hits[0]

    def find_track(self, wanted: str, max_banks: int = 32) -> int:
        """Bank the surface until `wanted` is on a strip; returns strip 0-7."""
        if self.knob_mode not in ("pan", None):
            self.set_knob_mode("pan")  # top row shows track names in pan mode
        hit = self._match(wanted)
        if hit is not None:
            return hit
        for _ in range(max_banks):  # go to the first bank
            if not self._bank("left"):
                break
        hit = self._match(wanted)
        if hit is not None:
            return hit
        for _ in range(max_banks):
            if not self._bank("right"):
                break
            hit = self._match(wanted)
            if hit is not None:
                return hit
        raise LookupError(
            f"no track matching '{wanted}'. Visible names: {self.names()}. "
            "Check the track is in the Remote Bank (Mixer > Banks pane)."
        )

    def resolve(self, track: str | int) -> int:
        """'3' or 3 -> strip index 2 (strips are 1-8 for people), name -> search."""
        if isinstance(track, int) or (isinstance(track, str) and track.strip().isdigit()):
            n = int(track)
            if not 1 <= n <= STRIPS:
                raise ValueError("strip numbers are 1-8 (the 8 channels currently on the surface)")
            return n - 1
        if str(track).strip().lower() in ("master", "main", "main out"):
            return MASTER
        return self.find_track(str(track))

    # -------------------------------------------------------------- faders
    def fader_position(self, strip: int) -> float | None:
        st = self.s.state
        if strip == MASTER:
            return st.master_fader if st.master_known else None
        s = st.strips[strip]
        return s.fader if s.fader_known else None

    def set_fader_db(self, strip: int, db: float) -> dict:
        pos = self.db_to_pos(db)
        self.s.set_fader(strip, pos)
        self.s.wait_quiet()
        return self.fader_info(strip)

    def nudge_fader_db(self, strip: int, delta_db: float) -> dict:
        pos = self.fader_position(strip)
        if pos is None:
            raise RuntimeError("current fader position unknown; set it absolutely first (or bank away and back to refresh)")
        return self.set_fader_db(strip, self.pos_to_db(pos) + delta_db)

    def fader_info(self, strip: int) -> dict:
        pos = self.fader_position(strip)
        return {
            "strip": "master" if strip == MASTER else strip + 1,
            "name": "Main" if strip == MASTER else self.names()[strip],
            "position": None if pos is None else round(pos, 4),
            "db": None if pos is None else round(self.pos_to_db(pos), 2),
            "db_is_estimate": not self.is_calibrated(),
        }

    # -------------------------------------------------------------- buttons
    def set_button(self, kind: str, strip: int, on: bool | None) -> bool:
        """kind: mute/solo/rec/select. on=None toggles. Returns the new state."""
        base = {"mute": MUTE, "solo": SOLO, "rec": REC_ARM, "select": SELECT}[kind]
        current = getattr(self.s.state.strips[strip], kind)
        if on is None or bool(on) != current:
            self.s.press(strip_button(base, strip))
            deadline = time.time() + 1.0
            target = (not current) if on is None else bool(on)
            while time.time() < deadline and getattr(self.s.state.strips[strip], kind) != target:
                time.sleep(0.03)
        return getattr(self.s.state.strips[strip], kind)

    # ---------------------------------------------------------------- knobs
    def read_value(self, strip: int) -> str:
        return self.s.lcd_cells(1)[strip]

    def set_knob_to(self, strip: int, target: float, parser=parse_number, tolerance: float = 0.5,
                    max_rounds: int = 25) -> dict:
        """Turn a knob until the display shows `target` (closed loop on the readout)."""
        history = []
        current = parser(self.read_value(strip))
        if current is None:
            raise RuntimeError(f"can't read a number from the display ('{self.read_value(strip)}')")
        per_tick = None
        ticks = 1 if target > current else -1
        for _ in range(max_rounds):
            if abs(target - current) <= tolerance:
                break
            if per_tick:
                ticks = round((target - current) / per_tick)
                ticks = max(-64, min(64, ticks)) or (1 if target > current else -1)
            self.s.turn_knob(strip, ticks)
            self.s.wait_quiet(0.12, 1.0)
            new = parser(self.read_value(strip))
            history.append((ticks, new))
            if new is None:
                break
            if new != current:
                measured = (new - current) / ticks
                if measured > 0:
                    per_tick = measured if per_tick is None else (per_tick + measured) / 2
            else:
                ticks *= 2  # no visible change: take a bigger step
            if per_tick is None and abs(target - new) > abs(target - current):
                ticks = -ticks
            current = new
        return {"strip": strip + 1, "target": target, "reached": current, "display": self.read_value(strip),
                "within_tolerance": current is not None and abs(target - current) <= tolerance}

    def set_pan(self, strip: int, pan: float) -> dict:
        """pan: -100 (left) .. 0 (center) .. +100 (right)."""
        if self.knob_mode != "pan":
            self.set_knob_mode("pan")
        if parse_pan(self.read_value(strip)) is None:
            raise RuntimeError(f"can't read the pan display ('{self.read_value(strip)}')")
        return self.set_knob_to(strip, max(-100, min(100, pan)), parser=parse_pan, tolerance=1)

    def refresh(self) -> None:
        """Make Studio Pro resend names/faders by banking away and back."""
        if self._bank("right"):
            self._bank("left")
        elif self._bank("left"):
            self._bank("right")


def db_to_linear(db: float) -> float:
    return 10 ** (db / 20) if db > -144 else 0.0


def linear_to_db(x: float) -> float:
    return 20 * math.log10(x) if x > 0 else -math.inf
