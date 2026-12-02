"""Locates HEF files under the Hailo models directory."""
from __future__ import annotations

import os
from pathlib import Path

SUBDIRS = ("cv", "genai", "audio", "embed")


def models_dir() -> Path:
    raw = os.environ.get("HAILO_MODELS_DIR", "").strip()
    return Path(raw).expanduser() if raw else Path.home() / "hailo-models" / "current"


def hef(name: str) -> Path:
    root = models_dir()
    for sub in SUBDIRS:
        path = root / sub / name
        if path.is_file():
            return path
    raise FileNotFoundError(f"HEF not found: expected {root / 'cv' / name}")
