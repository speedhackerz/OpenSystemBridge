"""Configuration loading and validation.

"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any

from .util import configure

ROOT = Path(__file__).resolve().parent.parent

DEFAULT: dict[str, Any] = {
    "server": {"host": "0.0.0.0", "port": 8080, "title": "OpenSystemBridge", "refresh_seconds": 10},
    "colors": {
        "background": "#000000",
        "panel": "#1b1b1b",
        "text": "#ffffff",
        "accent": "#c8c8c8",
        "available": "#2ecc71",
        "unavailable": "#e74c3c",
        "border": "#343434",
    },
    "general": {
        "command_timeout": 5,
        "oui_lookup": True,
        "oui_timeout": 2,
        "distance_exponent": 2.0,
        "tx_power_dbm": -59.0,
        "max_items": 200,
    },
    "checks": {},
    "camera_capture": {"interval": 25, "enabled": True, "width": 640, "height": 480, "quality": 85},
    "video_stream": {"interval": 1, "enabled": True, "width": 640, "height": 480, "fps": 5, "quality": 8},
    "audio_stream": {"interval": 1, "enabled": True, "sample_rate": 16000, "channels": 1,
                     "retention_seconds": 60},
}

CHECK_NAMES = (
    "hostname", "wifi", "bluetooth", "system", "memory", "disk", "cpu", "gpu",
    "battery", "usb", "pci", "load", "camera", "microphone", "audio", "users",
)


def default_checks() -> dict[str, dict[str, Any]]:
    """Build default interval/enabled pairs for every supported check."""
    return {name: {"interval": 30, "enabled": True} for name in CHECK_NAMES}


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge override into base without mutating the input."""
    result = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def _validate(cfg: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize the most important settings."""
    server = cfg["server"]
    server["port"] = int(server["port"])
    if not 1 <= server["port"] <= 65535:
        raise ValueError("server.port must be between 1 and 65535")
    server["refresh_seconds"] = max(1, int(server["refresh_seconds"]))

    for key, value in cfg["colors"].items():
        if not isinstance(value, str) or not value.startswith("#") or len(value) != 7:
            raise ValueError(f"colors.{key} must be a hex color such as #000000")
        int(value[1:], 16)

    for name, check in cfg["checks"].items():
        check["interval"] = max(1, int(check["interval"]))
        check["enabled"] = bool(check["enabled"])

    for name in ("camera_capture", "video_stream", "audio_stream"):
        cfg[name]["interval"] = max(1, int(cfg[name]["interval"]))
        cfg[name]["enabled"] = bool(cfg[name]["enabled"])

    cfg["audio_stream"]["retention_seconds"] = max(0, int(cfg["audio_stream"]["retention_seconds"]))
    cfg["general"]["command_timeout"] = max(1, int(cfg["general"]["command_timeout"]))
    cfg["general"]["max_items"] = max(1, int(cfg["general"]["max_items"]))
    configure(cfg["general"])
    return cfg


def load_config(path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Load config.toml, merge defaults, and return a validated dictionary."""
    file_path = Path(path or os.environ.get("OSBRIDGE_CONFIG") or ROOT / "config.toml")
    if not file_path.is_file():
        raise FileNotFoundError(f"Configuration file not found: {file_path}")
    with file_path.open("rb") as handle:
        user = tomllib.load(handle)
    base = dict(DEFAULT)
    base["checks"] = default_checks()
    merged = deep_merge(base, user)
    return _validate(merged)
