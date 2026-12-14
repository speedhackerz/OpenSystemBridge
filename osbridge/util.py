"""Small helper functions shared by all collectors.

Only the Python standard library is used.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import time
import urllib.parse
import urllib.request
from typing import Any, Iterable

_SETTINGS: dict[str, Any] = {
    "command_timeout": 5,
    "oui_lookup": True,
    "oui_timeout": 2,
    "distance_exponent": 2.0,
    "tx_power_dbm": -59.0,
    "max_items": 200,
}
_OUI_CACHE: dict[str, str | None] = {}

# A small local OUI table. Online lookup is optional and only used for unknown prefixes.
_OUI_LOCAL = {
    "000C29": "VMware",
    "00155D": "Microsoft",
    "001A11": "Google",
    "0026BB": "Samsung",
    "003067": "Samsung",
    "005056": "VMware",
    "04EAF6": "Cisco",
    "082E5F": "Apple",
    "0C8BFD": "Intel",
    "10A6D4": "Dell",
    "14CFEC": "Huawei",
    "18B169": "Intel",
    "1C4B5C": "Cisco",
    "2432A4": "Sony",
    "28C68E": "Dell",
    "34E61E": "Samsung",
    "3C22FB": "Apple",
    "3C71BF": "Realtek",
    "4CD60F": "Apple",
    "54B636": "Apple",
    "5CF370": "Xiaomi",
    "647E6B": "Apple",
    "7CD5E3": "Apple",
    "84A9B2": "Apple",
    "8C1A6B": "Cisco",
    "A4D18A": "Apple",
    "A81D46": "Intel",
    "AC1EF4": "Murata",
    "B827EB": "Raspberry Pi",
    "BC14A5": "Apple",
    "C84B7A": "Intel",
    "D08BD5": "Dell",
    "D4F50F": "Apple",
    "DC2B61": "Apple",
    "E0D9E0": "Cisco",
    "E4CE46": "Broadcom",
    "F0D1F5": "Apple",
    "F4F5D6": "Apple",
    "F81F0F": "Intel",
}


def configure(general: dict[str, Any]) -> None:
    """Apply [general] settings from config.toml."""
    for key in _SETTINGS:
        if key in general:
            _SETTINGS[key] = general[key]


def run_cmd(cmd: Iterable[str] | str, timeout: float | None = None,
            use_shell: bool = False) -> tuple[str, str, int]:
    """Run a command and return (stdout, stderr, returncode).

    A timeout kills the process but keeps the partial output. This is useful for
    scanners such as bluetoothctl that only stop on an external signal.
    """
    if timeout is None:
        timeout = float(_SETTINGS["command_timeout"])
    argv = cmd if use_shell else list(cmd)
    try:
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            shell=use_shell,
        )
    except (OSError, ValueError):
        return "", "", 127
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate()
    return out or "", err or "", proc.returncode if proc.returncode is not None else 124


def run(cmd: Iterable[str] | str, timeout: float | None = None,
        use_shell: bool = False) -> str:
    """Return stdout of a command, or an empty string if it is unavailable."""
    out, _, _ = run_cmd(cmd, timeout=timeout, use_shell=use_shell)
    return out.strip()


def has_command(name: str) -> bool:
    """Return True when an external command is installed."""
    return shutil.which(name) is not None


def first_command(*names: str) -> str | None:
    """Return the first installed command from the given names."""
    for name in names:
        if has_command(name):
            return name
    return None


def normalize_mac(value: str) -> str:
    """Normalize a MAC address to upper-case colon-separated form."""
    raw = re.sub(r"[^0-9A-Fa-f]", "", value or "")
    if len(raw) != 12:
        return value.strip().upper()
    return ":".join(raw[i:i + 2].upper() for i in range(0, 12, 2))


def oui_vendor(mac: str | None) -> str | None:
    """Look up a hardware vendor from a MAC/BSSID address."""
    if not mac:
        return None
    normalized = normalize_mac(mac)
    prefix = normalized.replace(":", "").upper()
    if len(prefix) < 6:
        return None
    prefix = prefix[:6]
    if prefix in _OUI_CACHE:
        return _OUI_CACHE[prefix]
    vendor = _OUI_LOCAL.get(prefix)
    if vendor is None and _SETTINGS["oui_lookup"]:
        url = "https://api.maclookup.app/v2/macs/" + urllib.parse.quote(normalized)
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "OpenSystemBridge/1.0"})
            with urllib.request.urlopen(request, timeout=float(_SETTINGS["oui_timeout"])) as response:
                payload = json.loads(response.read().decode("utf-8", "replace"))
            if payload.get("found") is False:
                vendor = None
            else:
                vendor = payload.get("company") or payload.get("vendor") or payload.get("block")
        except Exception:
            vendor = None
    _OUI_CACHE[prefix] = vendor
    return vendor


def estimate_distance(rssi: int | float | None) -> float | None:
    """Estimate distance in meters from an RSSI value in dBm."""
    if rssi is None:
        return None
    try:
        tx = float(_SETTINGS["tx_power_dbm"])
        exponent = float(_SETTINGS["distance_exponent"])
        distance = 10 ** ((tx - float(rssi)) / (10 * exponent))
        return round(max(0.1, distance), 1)
    except (TypeError, ValueError, OverflowError):
        return None


def percent(part: float | None, total: float | None) -> float | None:
    """Return a rounded percentage, or None when the input is invalid."""
    if part is None or not total:
        return None
    return round(max(0.0, min(100.0, float(part) / float(total) * 100)), 1)


def human_bytes(value: float | None) -> str:
    """Format a byte count as a short human-readable string."""
    if value is None:
        return "unknown"
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if abs(size) < 1024 or unit == "PiB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return "unknown"


def clamp_items(items: list[Any]) -> list[Any]:
    """Limit long hardware lists to keep the page fast."""
    limit = int(_SETTINGS["max_items"])
    return items[:limit]


def unique(items: Iterable[Any]) -> list[Any]:
    """Return items in original order without duplicates."""
    result: list[Any] = []
    for item in items:
        if item not in result:
            result.append(item)
    return result


def to_int(value: Any) -> int | None:
    """Convert a value to int, returning None on failure."""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def to_float(value: Any) -> float | None:
    """Convert a value to float, returning None on failure."""
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def timestamp() -> str:
    """Return the current local time as an ISO-like string."""
    return time.strftime("%Y-%m-%d %H:%M:%S")
