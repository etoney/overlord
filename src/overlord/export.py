"""Bouncing from Studio Pro: open the export dialog, confirm it, wait for the file.

Studio Pro remembers the export dialog's last settings, so set it up once
(location = the Overlord bounce folder, WAV, 24-bit) and Overlord can then
re-export with one call.
"""

from __future__ import annotations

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
    kept = protect_previous(folder, _session_name()) if kind == "mixdown" else []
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
    while time.time() < deadline:
        time.sleep(0.5)
        now_files = _audio_files(folder)
        fresh = {p: v for p, v in now_files.items() if p not in before or v != before[p]}
        if fresh != seen:
            seen = fresh
            last_change = time.time()
        elif seen and last_change and time.time() - last_change >= settle:
            break
    if not seen:
        raise TimeoutError(
            f"no new audio appeared in {folder} within {int(timeout)} s. Check the export dialog's "
            "location is set to this folder (or the dialog may still be open waiting for OK)."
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
    }
