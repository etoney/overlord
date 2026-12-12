"""Bouncing from Studio Pro: open the export dialog, confirm it, wait for the file.

Studio Pro remembers the export dialog's last settings, so set it up once
(location = the Overlord bounce folder, WAV, 24-bit) and Overlord can then
re-export with one call. Wherever the dialog saves instead (a new song's
Mixdown folder, the folder set in Studio Pro's export settings), Overlord finds the
new file in Documents, Music or Desktop, uses it where it is and remembers that
folder for next time. It also answers Studio Pro's "the mix clipped" question with
"export anyway", so a raw first pass never stalls.
"""

from __future__ import annotations

import os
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
    known = studio_export_dir()
    if known and known.resolve() != config.bounce_dir().resolve():
        files.update(_audio_files(known))
    newest = sorted(files.items(), key=lambda kv: -kv[1][0])[:limit]
    return [{"path": str(p), "modified": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(m)),
             "mb": round(s / 1e6, 1)} for p, (m, s) in newest]


def latest_bounce() -> Path | None:
    files = _audio_files(config.bounce_dir())
    sd = song_dir()
    if sd is not None and (sd / "Mixdown").is_dir():
        files.update(_audio_files(sd / "Mixdown"))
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


def song_dir() -> Path | None:
    """The open song's own folder (wherever it is: an external drive, a network share), from the song
    file's path that Studio Pro's window gives macOS. Its Mixdown folder is where exports land by default."""
    try:
        p = studio_app.song_path()
    except studio_app.AutomationError:
        return None
    return p.parent if p is not None and p.parent.is_dir() else None


def song_audio_seconds(song: Path | None) -> float | None:
    """How long the song's recorded audio runs: the longest WAV in its Media folder (None if unknown).
    A bounce much shorter than this was most likely a loop or selection, not the whole song."""
    if song is None or not (song / "Media").is_dir():
        return None
    longest = None
    for dirpath, dirnames, filenames in os.walk(song / "Media"):
        if len(Path(dirpath).relative_to(song / "Media").parts) >= 2:
            dirnames[:] = []
        for f in filenames:
            if f.lower().endswith(".wav") and not f.startswith("."):
                secs = wav_seconds(Path(dirpath) / f)
                if secs is not None and (longest is None or secs > longest):
                    longest = secs
    return longest


def short_bounce_warning(bounce_seconds: float | None, song_seconds: float | None) -> str | None:
    """A warning when the bounce looks like only part of the song (Export set to a loop or selection)."""
    if not bounce_seconds or not song_seconds:
        return None
    if bounce_seconds < 0.6 * song_seconds and song_seconds - bounce_seconds > 15:
        return (f"the bounce is {bounce_seconds:.0f} s but the song's audio runs {song_seconds:.0f} s: Studio Pro probably "
                "exported a loop or a selection. In Export Mixdown set the range to the whole song (Session content), "
                "then run it again")
    return None


def _search_roots() -> list[Path]:
    home = Path.home()
    return [p for p in (home / "Documents", home / "Music", home / "Desktop") if p.is_dir()]


def studio_export_dir() -> Path | None:
    """The folder Studio Pro's export dialog saves to, as Overlord last saw it (or as set)."""
    d = config.load_settings().get("studio_export_dir")
    return Path(d) if d and Path(d).is_dir() else None


def set_studio_export_dir(path: str | Path | None) -> None:
    settings = config.load_settings()
    if path is None:
        settings.pop("studio_export_dir", None)
    else:
        settings["studio_export_dir"] = str(Path(path).expanduser())
    config.save_settings(settings)


def wav_seconds(path: Path) -> float | None:
    """Length of a WAV from its header only (no audio read). None if it isn't a readable WAV."""
    try:
        with open(path, "rb") as f:
            head = f.read(12)
            if head[:4] not in (b"RIFF", b"RF64") or head[8:12] != b"WAVE":
                return None
            byte_rate = None
            while True:
                ch = f.read(8)
                if len(ch) < 8:
                    return None
                cid, size = ch[:4], int.from_bytes(ch[4:], "little")
                if cid == b"fmt ":
                    fmt = f.read(size)
                    byte_rate = int.from_bytes(fmt[8:12], "little")
                    if size % 2:
                        f.seek(1, 1)
                elif cid == b"data":
                    if not byte_rate:
                        return None
                    if size == 0xFFFFFFFF:  # RF64 / still being written: use the file size
                        size = path.stat().st_size - f.tell()
                    return size / byte_rate
                else:
                    f.seek(size + (size % 2), 1)
    except OSError:
        return None


_SKIP_PARTS = {"media", "cache", "caches", "freeze", "bounces", "references", "library"}


def _find_elsewhere(started: float, folder: Path, session: str | None, song: Path | None = None) -> list[Path]:
    """A bounce Studio Pro saved somewhere other than the bounce folder: an audio file made
    since the export started. It counts when it's in Studio Pro's export folder (as Overlord last
    saw it), in a Mixdown folder, named after the song, or a WAV at least 20 s long outside a
    song's Media/Cache folders. Found files are used where they are: nothing is moved."""
    skip = (folder.resolve(), (config.bounce_dir().parent / "References").resolve())
    known = studio_export_dir()
    hits: set[Path] = set()
    if known:
        hits.update(p for p in known.iterdir() if p.is_file())
    in_song: set[Path] = set()
    if song is not None:   # the open song's own folder (any drive or share): anything new outside its audio pool
        for dirpath, dirnames, filenames in os.walk(song):
            dirnames[:] = [d for d in dirnames if not d.startswith(".") and d.lower() not in _SKIP_PARTS
                           and len(Path(dirpath, d).relative_to(song).parts) <= 3]
            for f in filenames:
                in_song.add(Path(dirpath) / f)
        hits.update(in_song)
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
            dirnames[:] = [d for d in dirnames if not d.startswith(".")
                           and not d.endswith((".app", ".photoslibrary", ".musiclibrary"))]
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
            st = p.stat()
            if max(st.st_mtime, getattr(st, "st_birthtime", st.st_mtime)) < started - 1:
                continue
            in_known = (known is not None and rp.parent == known.resolve()) or p in in_song
            named = bool(session) and session.lower() in p.stem.lower()
            mixdown = p.parent.name.lower() == "mixdown"
            inside_song = any(part.lower() in _SKIP_PARTS for part in rp.parts[:-1])
            secs = None if (in_known or named or mixdown) else wav_seconds(p)
            long_wav = secs is not None and secs >= 20 and not inside_song
            if in_known or named or mixdown or long_wav:
                out.append(p)
        except OSError:
            continue
    return sorted(out)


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
    song = song_dir()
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
            found = {p: (p.stat().st_mtime, p.stat().st_size) for p in _find_elsewhere(started, folder, session, song) if p.exists()}
            if found != elsewhere:
                elsewhere, elsewhere_change = found, time.time()
            elif found and elsewhere_change and time.time() - elsewhere_change >= max(settle, 5.0):
                where = sorted({str(p.parent) for p in found})
                inside_song = song is not None and all(p.resolve().is_relative_to(song.resolve()) for p in found)
                if len(where) == 1 and not inside_song:
                    set_studio_export_dir(where[0])  # a fixed export folder: watch it straight away next time
                notes.append("Studio Pro exported to " + ", ".join(where) + "; used the file there")
                seen = dict(found)
                break
    if not seen:
        raise TimeoutError(
            f"no new audio appeared in {folder}" + (f", the song's folder {song}" if song else "") + " (or anywhere in Documents, Music or Desktop) within "
            f"{int(timeout)} s. The export dialog may still be open waiting for OK."
        )
    files = sorted(seen)
    overwritten = [str(p) for p in files if p in before]
    bounce_secs = wav_seconds(files[-1]) if files else None
    song_secs = song_audio_seconds(song) if kind == "mixdown" else None
    warning = short_bounce_warning(bounce_secs, song_secs) if kind == "mixdown" else None
    return {
        "kept_previous_bounce_as": kept,
        "overwrote": overwritten,
        "menu": " > ".join(path),
        "folder": str(folder),
        "files": [str(p) for p in files],
        "seconds": round(time.time() - started, 1),
        "bounce_seconds": round(bounce_secs, 1) if bounce_secs else None,
        "song_audio_seconds": round(song_secs, 1) if song_secs else None,
        "short_bounce": warning,
        "notes": notes + ([warning] if warning else []),
    }
