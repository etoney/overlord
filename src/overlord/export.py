"""Bouncing from Studio Pro: open the export dialog, confirm it, wait for the file.

Studio Pro remembers the export dialog's last settings, so set it up once
(location = the Overlord bounce folder, WAV, 24-bit) and Overlord can then
re-export with one call. A new song may export to its own Mixdown folder instead:
Overlord then finds the new file in Documents, Music or Desktop and moves it into
the bounce folder. It also answers Studio Pro's "the mix clipped" question with
"export anyway", so a raw first pass never stalls.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

from . import config, studio_app
from .audio_io import AUDIO_EXTENSIONS

# Studio Pro 8 calls the menu "Session"; Studio One called it "Song".
DEFAULT_MENUS = {
    "mixdown": [["Session", "Export Mixdown"], ["Song", "Export Mixdown"]],
    "stems": [["Session", "Export Stems"], ["Song", "Export Stems"]],
}


def _audio_files(folder: Path) -> dict[Path, tuple[float, int]]:
    out = {}
    for p in folder.rglob("*"):
        if p.is_file() and p.suffix.lower() in AUDIO_EXTENSIONS and not p.name.startswith("."):
            st = p.stat()
            out[p] = (st.st_mtime, st.st_size)
    return out


def list_bounces(limit: int = 20) -> list[dict]:
    files = _audio_files(config.bounce_dir())
    newest = sorted(files.items(), key=lambda kv: -kv[1][0])[:limit]
    return [{"path": str(p), "modified": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(m)),
             "mb": round(s / 1e6, 1)} for p, (m, s) in newest]


def latest_bounce() -> Path | None:
    files = _audio_files(config.bounce_dir())
    if not files:
        return None
    return max(files.items(), key=lambda kv: kv[1][0])[0]


def _session_name() -> str | None:
    """'Legal Homicide' from the window title 'Studio Pro - Legal Homicide'."""
    try:
        for title in studio_app.windows():
            if " - " in title:
                return title.split(" - ", 1)[1].strip().rstrip("*").strip() or None
    except studio_app.AutomationError:
        pass
    return None


def _search_roots() -> list[Path]:
    home = Path.home()
    return [p for p in (home / "Documents", home / "Music", home / "Desktop") if p.is_dir()]


def _find_elsewhere(started: float, folder: Path, session: str | None) -> list[Path]:
    """A bounce Studio Pro saved somewhere else (a new song exports to its own Mixdown folder):
    audio files made since the export started, outside the bounce and reference folders."""
    skip = (folder.resolve(), config.bounce_dir().parent.resolve() / "References")
    hits: set[Path] = set()
    age = int(time.time() - started) + 5
    try:
        r = subprocess.run(["mdfind", "-onlyin", str(Path.home()),
                            f"kMDItemFSCreationDate >= $time.now(-{age})"],
                           capture_output=True, text=True, timeout=15)
        hits.update(Path(line) for line in r.stdout.splitlines() if line.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    for root in _search_roots():  # Spotlight can lag or be off: a shallow walk too
        base = len(root.parts)
        for dirpath, dirnames, filenames in os.walk(root):
            if len(Path(dirpath).parts) - base >= 6:
                dirnames[:] = []
            dirnames[:] = [d for d in dirnames if not d.startswith(".") and not d.endswith((".app", ".photoslibrary", ".musiclibrary"))]
            for f in filenames:
                hits.add(Path(dirpath) / f)
    out = []
    for p in hits:
        try:
            if p.suffix.lower() not in AUDIO_EXTENSIONS or p.name.startswith(".") or not p.is_file():
                continue
            rp = p.resolve()
            if any(rp.is_relative_to(s) for s in skip):
                continue
            # only an export: in a Mixdown folder, or named after the song. Never touch a song's own
            # recordings, freezes or cache files, which can also be written while it renders.
            named = session and session.lower() in p.stem.lower()
            if not (named or p.parent.name.lower() == "mixdown"):
                continue
            st = p.stat()
            if max(st.st_mtime, getattr(st, "st_birthtime", st.st_mtime)) >= started - 1:
                out.append(p)
        except OSError:
            continue
    return sorted(out)


def _bring_in(found: list[Path], folder: Path) -> list[Path]:
    """Move bounces found elsewhere into the bounce folder (never over an existing file)."""
    moved = []
    for p in found:
        target = folder / p.name
        n = 2
        while target.exists():
            target = folder / f"{p.stem} ({n}){p.suffix}"
            n += 1
        shutil.move(str(p), str(target))
        moved.append(target)
    return moved


def protect_previous(folder: Path, session: str | None) -> list[str]:
    """Studio Pro may export over '<session>.wav'. Rename an existing one to carry its date and
    time first, so no earlier bounce is ever overwritten. Nothing is deleted."""
    kept = []
    if not session:
        return kept
    for ext in sorted(AUDIO_EXTENSIONS):
        p = folder / f"{session}{ext}"
        if not p.exists():
            continue
        stamp = time.strftime("%Y-%m-%d %H.%M.%S", time.localtime(p.stat().st_mtime))
        target = folder / f"{session} {stamp}{ext}"
        n = 2
        while target.exists():
            target = folder / f"{session} {stamp} {n}{ext}"
            n += 1
        p.rename(target)
        kept.append(str(target))
    return kept


def export(kind: str = "mixdown", timeout: float = 900, press_return: bool = True,
           settle: float = 2.5) -> dict:
    if kind not in DEFAULT_MENUS:
        raise ValueError("kind must be 'mixdown' or 'stems'")
    folder = config.bounce_dir()
    session = _session_name()
    kept = protect_previous(folder, session) if kind == "mixdown" else []
    custom = config.load_settings().get(f"export_{kind}_menu")
    candidates = [custom] if custom else DEFAULT_MENUS[kind]
    before = _audio_files(folder)
    started = time.time()

    path, last_error = None, None
    for menu in candidates:
        try:
            path = studio_app.click_menu(menu)
            break
        except studio_app.AutomationError as exc:
            last_error = exc
    if path is None:
        raise last_error
    if press_return:
        time.sleep(2.0)  # let the dialog open
        studio_app.key("return")

    deadline = started + timeout
    seen: dict[Path, tuple[float, int]] = {}
    last_change = None
    notes: list[str] = []
    elsewhere: dict[Path, tuple[float, int]] = {}
    elsewhere_change = None
    next_dialog = next_search = time.time() + 3.0
    while time.time() < deadline:
        time.sleep(0.5)
        now_files = _audio_files(folder)
        fresh = {p: v for p, v in now_files.items() if p not in before or v != before[p]}
        if fresh != seen:
            seen = fresh
            last_change = time.time()
        elif seen and last_change and time.time() - last_change >= settle:
            break
        if seen:
            continue
        if time.time() >= next_dialog:  # Studio Pro's "the mix clipped, export anyway?" question
            next_dialog = time.time() + 2.0
            try:
                said = studio_app.answer_clipping_warning()
                if said:
                    notes.append(said)
            except studio_app.AutomationError:
                pass
        if time.time() >= next_search:  # the dialog saved it somewhere else
            next_search = time.time() + 5.0
            found = {p: (p.stat().st_mtime, p.stat().st_size) for p in _find_elsewhere(started, folder, session) if p.exists()}
            if found != elsewhere:
                elsewhere, elsewhere_change = found, time.time()
            elif found and elsewhere_change and time.time() - elsewhere_change >= max(settle, 5.0):
                moved = _bring_in(sorted(found), folder)
                notes.append("Studio Pro saved the bounce in " + ", ".join(sorted({str(p.parent) for p in found}))
                             + "; moved it into the bounce folder")
                seen = {p: (p.stat().st_mtime, p.stat().st_size) for p in moved}
                break
    if not seen:
        raise TimeoutError(
            f"no new audio appeared in {folder} (or anywhere in Documents, Music or Desktop) within "
            f"{int(timeout)} s. The export dialog may still be open waiting for OK."
        )
    files = sorted(seen)
    overwritten = [str(p) for p in files if p in before]
    return {
        "kept_previous_bounce_as": kept,
        "overwrote": overwritten,
        "menu": " > ".join(path),
        "folder": str(folder),
        "files": [str(p) for p in files],
        "seconds": round(time.time() - started, 1),
        "notes": notes,
    }
