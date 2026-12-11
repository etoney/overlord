"""Driving Studio Pro's menus and keyboard on macOS (System Events / AppleScript).

Needs Accessibility permission for the app that runs Overlord (the Claude
desktop app): System Settings > Privacy & Security > Accessibility.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time

APP_CANDIDATES = ["Studio Pro", "Fender Studio Pro", "Studio One"]

KEY_CODES = {
    "return": 36, "enter": 76, "escape": 53, "esc": 53, "tab": 48, "space": 49, "delete": 51,
    "left": 123, "right": 124, "down": 125, "up": 126, "home": 115, "end": 119,
    **{f"f{i}": c for i, c in zip(range(1, 13), [122, 120, 99, 118, 96, 97, 98, 100, 101, 109, 103, 111])},
}
MODIFIERS = {"cmd": "command down", "command": "command down", "shift": "shift down",
             "opt": "option down", "option": "option down", "alt": "option down",
             "ctrl": "control down", "control": "control down"}


class AutomationError(RuntimeError):
    pass


def _q(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def osascript(script: str, timeout: float = 20) -> str:
    if sys.platform != "darwin":
        raise AutomationError("menu and keyboard control is only available on macOS")
    try:
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise AutomationError("AppleScript timed out") from exc
    if r.returncode != 0:
        err = r.stderr.strip()
        if "-1719" in err or "-25211" in err or "assistive access" in err.lower():
            err += ("\nOverlord needs Accessibility permission: System Settings > Privacy & Security > "
                    "Accessibility, then turn on the Claude app.")
        raise AutomationError(err)
    return r.stdout.strip()


def process_name() -> str:
    if env := os.environ.get("OVERLORD_APP_PROCESS"):
        return env
    names = osascript('tell application "System Events" to get name of every process whose background only is false')
    ids = osascript('tell application "System Events" to get bundle identifier of every process whose background only is false')
    running = [n.strip() for n in names.split(", ")]
    bundles = [b.strip() for b in ids.split(", ")]
    for cand in APP_CANDIDATES:
        if cand in running:
            return cand
    for n in running:
        if "studio pro" in n.lower() or "studio one" in n.lower():
            return n
    if len(bundles) == len(running):
        for n, b in zip(running, bundles):
            bl = b.lower()
            if "presonus" in bl or "fender" in bl or "studiopro" in bl or "studioone" in bl:
                return n
    pairs = [f"{n} ({b})" for n, b in zip(running, bundles)] if len(bundles) == len(running) else running
    raise AutomationError(
        "Couldn't find Studio Pro among the running apps. Set OVERLORD_APP_PROCESS to its name. "
        f"Running apps: {pairs}"
    )


def activate() -> str:
    name = process_name()
    osascript(f'tell application "System Events" to tell process {_q(name)} to set frontmost to true')
    time.sleep(0.3)
    return name


def _norm_item(text: str) -> str:
    return re.sub(r"[.…\s]+$", "", text.strip()).lower()


def menu_items(menu_path: list[str]) -> list[str]:
    """Item names of a menu, e.g. ['Song'] or ['Song', 'Export']. Separators are skipped."""
    name = process_name()
    ref = _menu_ref(menu_path)
    out = osascript(
        f'tell application "System Events" to tell process {_q(name)} to get name of every menu item of {ref}'
    )
    return [i.strip() for i in out.split(", ") if i.strip() and i.strip() != "missing value"]


def menu_bar() -> list[str]:
    name = process_name()
    out = osascript(f'tell application "System Events" to tell process {_q(name)} to get name of every menu bar item of menu bar 1')
    return [i.strip() for i in out.split(", ") if i.strip()]


def _menu_ref(path: list[str]) -> str:
    ref = f"menu 1 of menu bar item {_q(path[0])} of menu bar 1"
    for item in path[1:]:
        ref = f"menu 1 of menu item {_q(item)} of {ref}"
    return ref


def resolve_menu_path(path: list[str]) -> list[str]:
    """Match each level loosely ('export mixdown' finds 'Export Mixdown…')."""
    bar = menu_bar()
    first = next((b for b in bar if _norm_item(b) == _norm_item(path[0])), None)
    if not first:
        raise AutomationError(f"no menu '{path[0]}'. Menus: {bar}")
    resolved = [first]
    for want in path[1:]:
        items = menu_items(resolved)
        w = _norm_item(want)
        hit = next((i for i in items if _norm_item(i) == w), None) or \
            next((i for i in items if _norm_item(i).startswith(w)), None)
        if not hit:
            raise AutomationError(f"no item '{want}' in {' > '.join(resolved)}. Items: {items}")
        resolved.append(hit)
    return resolved


def click_menu(path: list[str]) -> list[str]:
    path = resolve_menu_path(path)
    name = activate()
    item = path[-1]
    parent = _menu_ref(path[:-1])
    osascript(f'tell application "System Events" to tell process {_q(name)} to click menu item {_q(item)} of {parent}')
    return path


def key(combo: str) -> str:
    """'return', 'cmd+s', 'shift+cmd+e', 'space', 'f2' ..."""
    parts = [p.strip().lower() for p in combo.split("+") if p.strip()]
    if not parts:
        raise ValueError("empty key combo")
    mods = [MODIFIERS[p] for p in parts[:-1] if p in MODIFIERS]
    unknown = [p for p in parts[:-1] if p not in MODIFIERS]
    if unknown:
        raise ValueError(f"unknown modifier(s) {unknown}; use cmd, shift, opt, ctrl")
    k = parts[-1]
    using = f" using {{{', '.join(mods)}}}" if mods else ""
    name = activate()
    if k in KEY_CODES:
        action = f"key code {KEY_CODES[k]}{using}"
    elif len(k) == 1:
        action = f"keystroke {_q(k)}{using}"
    else:
        raise ValueError(f"unknown key '{k}'")
    osascript(f'tell application "System Events" to tell process {_q(name)} to {action}')
    return combo


def windows() -> list[str]:
    name = process_name()
    out = osascript(f'tell application "System Events" to tell process {_q(name)} to get name of every window')
    return [w.strip() for w in out.split(", ") if w.strip() and w.strip() != "missing value"]


_DIALOG_SCRIPT = '''
set out to ""
tell application "System Events" to tell process {proc}
    set wi to 0
    repeat with w in windows
        set wi to wi + 1
        set conts to {{w}}
        try
            set conts to conts & (sheets of w)
        end try
        set ci to 0
        repeat with c in conts
            set ci to ci + 1
            set txt to ""
            try
                repeat with t in (static texts of c)
                    set txt to txt & (value of t as text) & " "
                end repeat
            end try
            set btns to ""
            try
                repeat with b in (buttons of c)
                    set btns to btns & (name of b as text) & "|"
                end repeat
            end try
            set out to out & wi & tab & ci & tab & txt & tab & btns & linefeed
        end repeat
    end repeat
end tell
return out
'''


_INSPECT_SCRIPT = '''
set out to ""
tell application "System Events" to tell process {proc}
    set w to front window
    try
        set out to out & "WINDOW" & tab & (name of w as text) & tab & (value of attribute "AXDocument" of w as text) & linefeed
    on error
        set out to out & "WINDOW" & tab & (name of w as text) & tab & "" & linefeed
    end try
    set n to 0
    repeat with e in (entire contents of w)
        set n to n + 1
        if n > {limit} then exit repeat
        set r to ""
        set v to ""
        set d to ""
        set nm to ""
        try
            set r to role of e as text
        end try
        try
            set v to value of e as text
        end try
        try
            set d to description of e as text
        end try
        try
            set nm to name of e as text
        end try
        set out to out & r & tab & nm & tab & d & tab & v & linefeed
    end repeat
end tell
return out
'''


def inspect_front_window(limit: int = 400) -> dict:
    """Everything macOS can see in Studio Pro's front window: each element's role, name, description and
    value, plus the window's document path when it has one. For finding what Overlord can read."""
    name = process_name()
    out = osascript(_INSPECT_SCRIPT.format(proc=_q(name), limit=int(limit)), timeout=60)
    window, elements = {}, []
    for line in out.splitlines():
        parts = line.split("\t")
        if parts and parts[0] == "WINDOW":
            window = {"title": parts[1] if len(parts) > 1 else "", "document": (parts[2] if len(parts) > 2 else "") or None}
            continue
        if len(parts) < 4:
            continue
        clean = [("" if x == "missing value" else x) for x in parts[:4]]
        if any(clean[1:]):
            elements.append({"role": clean[0], "name": clean[1], "description": clean[2], "value": clean[3]})
    return {"window": window, "elements": elements}


def song_path():
    """The open song's file (its window tells macOS where the .song is), or None.
    e.g. /Volumes/Drive/Studio One/Songs/My Song/My Song.song"""
    from pathlib import Path
    from urllib.parse import unquote, urlparse
    name = process_name()
    out = osascript(
        f'tell application "System Events" to tell process {_q(name)}\n'
        '  repeat with w in windows\n'
        '    try\n'
        '      set d to value of attribute "AXDocument" of w\n'
        '      if d is not missing value and d is not "" then return d as text\n'
        '    end try\n'
        '  end repeat\n'
        'end tell\n'
        'return ""')
    url = out.strip()
    if not url.startswith("file://"):
        return None
    return Path(unquote(urlparse(url).path))


def dialogs() -> list[dict]:
    """Every window and sheet of Studio Pro with its text and button names."""
    name = process_name()
    out = osascript(_DIALOG_SCRIPT.format(proc=_q(name)))
    found = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        found.append({"window": int(parts[0]), "container": int(parts[1]), "text": parts[2].strip(),
                      "buttons": [b for b in parts[3].split("|") if b and b != "missing value"]})
    return found


def click_button(window: int, container: int, button: str) -> None:
    name = process_name()
    target = f"window {window}" if container == 1 else f"sheet {container - 1} of window {window}"
    osascript(f'tell application "System Events" to tell process {_q(name)} to click button {_q(button)} of {target}')


# Studio Pro warns after rendering: "The following issues occurred during export: <file>: Clipping
# has occurred. Do you want to delete the exported file?" [Yes] [No]. Overlord only ever answers
# that one question, and always so the file is KEPT: "No" to deleting it. When the question is
# worded the other way round ("export anyway?"), the go-on button. Never "Yes" to anything that
# mentions deleting.
CLIP_WORDS = ("clip",)
GO_ON_BUTTONS = ("Export", "Export Anyway", "Keep", "Continue", "Proceed", "OK")


def answer_clipping_warning() -> str | None:
    for d in dialogs():
        text = d["text"].lower()
        if not any(w in text for w in CLIP_WORDS):
            continue
        if "delete" in text or "remove" in text or "discard" in text:
            for b in ("No", "Keep", "Don't Delete"):
                if b in d["buttons"]:
                    click_button(d["window"], d["container"], b)
                    return f"Studio Pro said the mix clipped and asked to delete the bounce: answered '{b}' (kept it)"
            continue
        for b in GO_ON_BUTTONS:
            if b in d["buttons"]:
                click_button(d["window"], d["container"], b)
                return f"answered Studio Pro's clipping warning with '{b}'"
    return None
