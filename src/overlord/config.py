"""Paths and settings. Everything can be overridden with environment variables."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def data_dir() -> Path:
    if env := os.environ.get("OVERLORD_DATA_DIR"):
        p = Path(env).expanduser()
    elif sys.platform == "darwin":
        p = Path.home() / "Library" / "Application Support" / "Overlord"
    elif os.name == "nt":
        p = Path(os.environ.get("APPDATA", Path.home())) / "Overlord"
    else:
        p = Path.home() / ".overlord"
    p.mkdir(parents=True, exist_ok=True)
    return p


def bounce_dir() -> Path:
    """Folder Studio Pro exports into, and Overlord watches for new bounces."""
    env = os.environ.get("OVERLORD_BOUNCE_DIR")
    p = Path(env).expanduser() if env else Path.home() / "Music" / "Overlord" / "Bounces"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _settings_path() -> Path:
    return data_dir() / "settings.json"


def load_settings() -> dict:
    try:
        return json.loads(_settings_path().read_text())
    except (OSError, ValueError):
        return {}


def save_settings(settings: dict) -> None:
    _settings_path().write_text(json.dumps(settings, indent=2))
