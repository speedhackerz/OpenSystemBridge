"""System, network, hardware and user collectors.

Every public collect_* function returns a result dictionary with a status of
"ok" or "unavailable". Exceptions are handled by the Collector class.

"""

from __future__ import annotations

import getpass
import glob
import json
import os
import platform
import re
import socket
import sys
import time
import uuid
from typing import Any

from .util import (
    clamp_items, estimate_distance, first_command, has_command, human_bytes,
    normalize_mac, oui_vendor, percent, run, run_cmd, to_float, to_int, unique,
)

if os.name == "posix":
    import grp
    import pwd

_CPU_PREV_LINUX: dict[str, list[int]] | None = None
_CPU_PREV_WIN: tuple[int, int, int] | None = None


def ok(data: dict[str, Any]) -> dict[str, Any]:
    """Create a successful collector result."""
    return {"status": "ok", "data": data}


def unavailable(data: dict[str, Any], reason: str) -> dict[str, Any]:
    """Create a result for an unavailable feature."""
    data.setdefault("available", False)
    return {"status": "unavailable", "data": data, "error": reason}


# ---------------------------------------------------------------------------
# Host, addresses and operating system
# ---------------------------------------------------------------------------

def _ip_from_command(family: int) -> list[dict[str, str]]:
    """Read interface addresses with OS tools, falling back to the socket API."""
    found: list[dict[str, str]] = []
    system = platform.system()
    keyword = "inet" if family == 4 else "inet6"

    if system == "Linux":
        out = run(["ip", "-o", f"-{family}", "addr", "show"])
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < 4:
                continue
            interface = parts[1].rstrip(":")
            for index, token in enumerate(parts[:-1]):
                if token == keyword:
                    found.append({"interface": interface, "address": parts[index + 1].split("/")[0]})
    elif system == "Darwin":
        out = run(["ifconfig", "-a"])
        pattern = re.compile(r"inet6?\s+([0-9a-fA-F:.%]+)") if family == 6 else re.compile(r"inet\s+([0-9.]+)")
        interface = "unknown"
        for line in out.splitlines():
            if line and not line[0].isspace():
                interface = line.split(":")[0]
            match = pattern.search(line)
            if match:
                found.append({"interface": interface, "address": match.group(1).split("%")[0]})
    elif system == "Windows":
        out = run(["ipconfig"])
        interface = "unknown"
        for line in out.splitlines():
            if line.strip() and not line.startswith(" ") and line.rstrip().endswith(":"):
                interface = line.strip().rstrip(":")
            match = re.search(r"IPv6 Address[^\n]*:\s*([0-9a-fA-F:.%]+)" if family == 6
                              else r"IPv4 Address[^\n]*:\s*([0-9.]+)", line)
            if match:
                found.append({"interface": interface, "address": match.group(1).split("%")[0]})

    if not found:
        try:
            family_const = socket.AF_INET if family == 4 else socket.AF_INET6
            for info in socket.getaddrinfo(socket.gethostname(), None, family_const):
                found.append({"interface": "system", "address": info[4][0]})
        except OSError:
            pass
    return unique(found)


def _mac_from_command() -> list[dict[str, str]]:
    """Read MAC addresses with OS tools, falling back to uuid.getnode()."""
    found: list[tuple[str, str]] = []
    system = platform.system()

    if system == "Linux":
        out = run(["ip", "-o", "link", "show"])
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue
            interface = parts[1].rstrip(":")
            match = re.search(r"link/(?:ether|loopback)\s+([0-9a-fA-F:]{17})", line)
            if match:
                found.append((interface, normalize_mac(match.group(1))))
        if not found:
            for path in glob.glob("/sys/class/net/*/address"):
                try:
                    with open(path, "r", encoding="utf-8") as handle:
                        found.append((os.path.basename(os.path.dirname(path)), normalize_mac(handle.read())))
                except OSError:
                    pass
    elif system == "Darwin":
        out = run(["ifconfig", "-a"])
        interface = "unknown"
        for line in out.splitlines():
            if line and not line[0].isspace():
                interface = line.split(":")[0]
            match = re.search(r"ether\s+([0-9a-fA-F:]{17})", line)
            if match:
                found.append((interface, normalize_mac(match.group(1))))
    elif system == "Windows":
        out, _, _ = run_cmd(["getmac", "/fo", "csv", "/nh"])
        for line in out.splitlines():
            parts = [part.strip(' "') for part in line.split(",")]
            if parts and re.fullmatch(r"[0-9A-Fa-f:-]{17,}", parts[0]):
                found.append(("adapter", normalize_mac(parts[0])))

    if not found:
        node = uuid.getnode()
        found.append(("primary", ":".join(f"{(node >> shift) & 0xFF:02X}" for shift in (40, 32, 24, 16, 8, 0))))

    result: list[dict[str, str]] = []
    for interface, address in unique(found):
        if address == "00:00:00:00:00:00":
            continue
        result.append({"interface": interface, "address": address,
                       "vendor": oui_vendor(address) or "unknown"})
    return clamp_items(result)


def collect_hostname(cfg: dict[str, Any]) -> dict[str, Any]:
    """Collect hostname, IPv4/IPv6 addresses and MAC addresses."""
    return ok({
        "hostname": socket.gethostname(),
        "fqdn": socket.getfqdn(),
        "ipv4": _ip_from_command(4),
        "ipv6": _ip_from_command(6),
        "mac_addresses": _mac_from_command(),
    })


def _boot_time() -> float | None:
    """Return the boot timestamp when the platform exposes it."""
    try:
        if sys.platform.startswith("linux"):
            with open("/proc/stat", "r", encoding="utf-8") as handle:
                for line in handle:
                    if line.startswith("btime "):
                        return float(line.split()[1])
        if sys.platform == "win32":
            return time.time() - ctypes_get_tick_count() / 1000
        if sys.platform == "darwin":
            output = run(["sysctl", "-n", "kern.boottime"])
            match = re.search(r"sec\s*=\s*(\d+)", output)
            if match:
                return float(match.group(1))
    except (OSError, ValueError):
        return None
    return None


def ctypes_get_tick_count() -> int:
    """Return Windows uptime in milliseconds, or zero on other platforms."""
    if sys.platform == "win32":
        import ctypes
        return int(ctypes.windll.kernel32.GetTickCount64())
    return 0


def _distro_name() -> str | None:
    """Read a human-readable Linux distribution name."""
    if os.path.isfile("/etc/os-release"):
        try:
            with open("/etc/os-release", "r", encoding="utf-8") as handle:
                for line in handle:
                    match = re.match(r'^PRETTY_NAME="?([^"\n]+)"?', line)
                    if match:
                        return match.group(1).strip()
        except OSError:
            pass
    return None


def collect_system(cfg: dict[str, Any]) -> dict[str, Any]:
    """Collect operating system and architecture information."""
    system = platform.system() or "unknown"
    release = platform.release()
    if os.path.exists("/system/build.prop") or has_command("getprop"):
        system = "Android"
        release = run(["getprop", "ro.build.version.release"]) or release
    boot = _boot_time()
    return ok({
        "operating_system": system,
        "distribution": _distro_name(),
        "release": release,
        "version": platform.version(),
        "architecture": platform.architecture()[0],
        "machine": platform.machine(),
        "python": platform.python_version(),
        "boot_time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(boot)) if boot else "unknown",
        "uptime_hours": round((time.time() - boot) / 3600, 2) if boot else None,
    })


# ---------------------------------------------------------------------------
# Memory, disk, CPU and load
# ---------------------------------------------------------------------------

def _memory_speed() -> str | None:
    """Try to read RAM speed from firmware or OS tools."""
    if has_command("dmidecode"):
        output = run(["dmidecode", "-t", "memory"], timeout=max(5, int(cfg_timeout())))
        values = unique([f"{value} {unit}" for value, unit in
                         re.findall(r"Speed:\s*(\d+)\s*(MT/s|MHz)", output)])
        if values:
            return ", ".join(values)
    if sys.platform == "win32" and has_command("powershell"):
        output = run(["powershell", "-NoProfile", "-Command",
                      "(Get-CimInstance Win32_PhysicalMemory | Select-Object -ExpandProperty Speed) -join ','"])
        if output:
            return output + " MHz"
    if sys.platform == "darwin":
        output = run(["system_profiler", "SPHardwareDataType"])
        match = re.search(r"Memory:\s*(.+)", output)
        if match:
            return match.group(1).strip()
    return None


def cfg_timeout() -> int:
    """Return the configured command timeout (kept small for helper functions)."""
    from .util import _SETTINGS
    return int(_SETTINGS["command_timeout"])


def _memory_status() -> tuple[float | None, ...]:
    """Return (total, available, swap_total, swap_free) in bytes."""
    if sys.platform == "win32":
        import ctypes

        class MemoryStatus(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = MemoryStatus()
        status.dwLength = ctypes.sizeof(MemoryStatus)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
        return (float(status.ullTotalPhys), float(status.ullAvailPhys),
                float(status.ullTotalPageFile), float(status.ullAvailPageFile))

    if os.path.isfile("/proc/meminfo"):
        values: dict[str, float] = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as handle:
            for line in handle:
                match = re.match(r"(\w+):\s+(\d+)", line)
                if match:
                    values[match.group(1)] = float(match.group(2)) * 1024
        available = values.get("MemAvailable")
        if available is None:
            available = values.get("MemFree", 0) + values.get("Cached", 0) + values.get("Buffers", 0)
        return (values.get("MemTotal"), available,
                values.get("SwapTotal", 0), values.get("SwapFree", 0))

    if sys.platform == "darwin":
        total = to_float(run(["sysctl", "-n", "hw.memsize"]))
        stat = run(["vm_stat"])
        page = to_float(run(["getconf", "PAGESIZE"])) or 4096
        free = to_int(re.search(r"Pages free:\s+(\d+)", stat).group(1)) if re.search(r"Pages free:\s+(\d+)", stat) else 0
        inactive = to_int(re.search(r"Pages inactive:\s+(\d+)", stat).group(1)) if re.search(r"Pages inactive:\s+(\d+)", stat) else 0
        available = (free + inactive) * page
        return (total, available, None, None)
    return (None, None, None, None)


def collect_memory(cfg: dict[str, Any]) -> dict[str, Any]:
    """Collect RAM size, usage, swap and RAM speed."""
    total, available, swap_total, swap_free = _memory_status()
    used = total - available if total is not None and available is not None else None
    return ok({
        "total_bytes": total,
        "available_bytes": available,
        "used_bytes": used,
        "used_percent": percent(used, total),
        "swap_total_bytes": swap_total,
        "swap_free_bytes": swap_free,
        "speed": _memory_speed(),
    })


def _disk_targets() -> list[tuple[str, str, str]]:
    """Return (device, mountpoint, filesystem) tuples for real filesystems."""
    targets: list[tuple[str, str, str]] = []
    skip_fs = {
        "proc", "sysfs", "devtmpfs", "devpts", "tmpfs", "cgroup", "cgroup2",
        "securityfs", "pstore", "bpf", "tracefs", "debugfs", "hugetlbfs",
        "fusectl", "mqueue", "nsfs", "ramfs", "autofs", "squashfs",
    }
    if sys.platform.startswith("linux") and os.path.isfile("/proc/mounts"):
        with open("/proc/mounts", "r", encoding="utf-8") as handle:
            for line in handle:
                parts = line.split()
                if len(parts) < 3:
                    continue
                device, mount, fstype = parts[0], parts[1], parts[2]
                if fstype in skip_fs or mount.startswith(("/proc", "/sys", "/dev")):
                    continue
                if not (device.startswith("/dev/") or device == "overlay" or fstype in ("ext4", "xfs", "btrfs", "apfs", "ntfs")):
                    continue
                if mount == "/" or mount.startswith("/media") or mount.startswith("/mnt") or mount.startswith("/home"):
                    targets.append((device, mount, fstype))
    elif sys.platform == "win32":
        for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            root = letter + ":\\"
            if os.path.exists(root):
                targets.append((root, root, "NTFS"))
    elif sys.platform == "darwin":
        output = run(["df", "-k"])
        for line in output.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 6 and parts[0].startswith("/dev/"):
                targets.append((parts[0], " ".join(parts[5:]), parts[-1]))
    if not targets:
        targets.append(("root", "/", "unknown"))
    return targets


def collect_disk(cfg: dict[str, Any]) -> dict[str, Any]:
    """Collect free and used space for mounted filesystems."""
    disks: list[dict[str, Any]] = []
    seen: set[str] = set()
    for device, mount, fstype in _disk_targets():
        if mount in seen:
            continue
        seen.add(mount)
        try:
            usage = os.statvfs(mount) if hasattr(os, "statvfs") else None
            if sys.platform == "win32":
                import shutil
                info = shutil.disk_usage(mount)
                total, used, free = info.total, info.used, info.free
            elif usage:
                total = usage.f_frsize * usage.f_blocks
                free = usage.f_frsize * usage.f_bavail
                used = total - free
            else:
                import shutil
                info = shutil.disk_usage(mount)
                total, used, free = info.total, info.used, info.free
            disks.append({
                "device": device, "mount": mount, "filesystem": fstype,
                "total_bytes": total, "used_bytes": used, "free_bytes": free,
                "used_percent": percent(used, total),
            })
        except OSError:
            continue
    return ok({"disks": clamp_items(disks)})


def _linux_cpu_sample() -> dict[str, list[int]]:
    """Read Linux CPU counters from /proc/stat."""
    sample: dict[str, list[int]] = {}
    with open("/proc/stat", "r", encoding="utf-8") as handle:
        for line in handle:
            if not re.match(r"^cpu(\d+)?\s", line):
                continue
            parts = line.split()
            sample[parts[0]] = [int(value) for value in parts[1:]]
    return sample


def _cpu_usage_from_samples(previous: dict[str, list[int]],
                            current: dict[str, list[int]]) -> tuple[float | None, list[dict[str, Any]]]:
    """Compute total and per-core CPU usage from two counter samples."""
    total_usage: float | None = None
    cores: list[dict[str, Any]] = []
    for name, now in current.items():
        before = previous.get(name)
        if not before or len(now) < 4:
            continue
        idle_now = now[3] + (now[4] if len(now) > 4 else 0)
        idle_before = before[3] + (before[4] if len(before) > 4 else 0)
        total_now, total_before = sum(now), sum(before)
        idle_delta, total_delta = idle_now - idle_before, total_now - total_before
        usage = round((1 - idle_delta / total_delta) * 100, 1) if total_delta > 0 else None
        if name == "cpu":
            total_usage = usage
        elif usage is not None:
            cores.append({"core": name[3:], "usage_percent": usage})
    return total_usage, cores


def _cpu_model() -> str:
    """Return a human-readable CPU model name."""
    if sys.platform.startswith("linux") and os.path.isfile("/proc/cpuinfo"):
        with open("/proc/cpuinfo", "r", encoding="utf-8") as handle:
            for line in handle:
                if line.lower().startswith("model name") or (platform.machine().startswith("arm") and line.lower().startswith("hardware")):
                    return line.split(":", 1)[1].strip()
    if sys.platform == "darwin":
        return run(["sysctl", "-n", "machdep.cpu.brand_string"]) or platform.processor() or "unknown"
    if sys.platform == "win32" and has_command("powershell"):
        return run(["powershell", "-NoProfile", "-Command",
                    "(Get-CimInstance Win32_Processor | Select-Object -First 1 -ExpandProperty Name)"])
    return platform.processor() or "unknown"


def _windows_cpu_usage() -> float | None:
    """Compute total CPU usage through the Windows system times API."""
    global _CPU_PREV_WIN
    if sys.platform != "win32":
        return None
    import ctypes

    class FileTime(ctypes.Structure):
        _fields_ = [("dwLowDateTime", ctypes.c_ulong), ("dwHighDateTime", ctypes.c_ulong)]

    def value(item: FileTime) -> int:
        return (item.dwHighDateTime << 32) | item.dwLowDateTime

    idle, kernel, user = FileTime(), FileTime(), FileTime()
    ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user))
    current = (value(idle), value(kernel) + value(user), value(kernel))
    previous = _CPU_PREV_WIN
    _CPU_PREV_WIN = current
    if previous is None:
        return None
    idle_delta = current[0] - previous[0]
    total_delta = current[1] - previous[1]
    return round((1 - idle_delta / total_delta) * 100, 1) if total_delta > 0 else None


def _fallback_cpu_usage() -> float | None:
    """Compute a coarse CPU usage value with os.times()."""
    before = os.times()
    time.sleep(0.15)
    after = os.times()
    delta = (after.user - before.user) + (after.system - before.system)
    elapsed = time.time()
    return round(min(100.0, delta / 0.15 * 100), 1) if elapsed else None


def collect_cpu(cfg: dict[str, Any]) -> dict[str, Any]:
    """Collect CPU model, core count and usage."""
    global _CPU_PREV_LINUX
    usage: float | None = None
    cores: list[dict[str, Any]] = []

    if sys.platform.startswith("linux"):
        current = _linux_cpu_sample()
        if _CPU_PREV_LINUX is None:
            time.sleep(0.15)
            later = _linux_cpu_sample()
            usage, cores = _cpu_usage_from_samples(current, later)
            _CPU_PREV_LINUX = later
        else:
            usage, cores = _cpu_usage_from_samples(_CPU_PREV_LINUX, current)
            _CPU_PREV_LINUX = current
    elif sys.platform == "win32":
        usage = _windows_cpu_usage()
    elif sys.platform == "darwin":
        output = run(["top", "-l", "2", "-s", "0.2", "-n", "0"], timeout=max(5, cfg_timeout()))
        matches = re.findall(r"CPU usage:\s*([\d.]+)% user,\s*([\d.]+)% sys,\s*([\d.]+)% idle", output)
        if matches:
            usage = round(100 - float(matches[-1][2]), 1)
    if usage is None:
        usage = _fallback_cpu_usage()

    return ok({
        "model": _cpu_model(),
        "physical_cores": os.cpu_count(),
        "logical_cores": os.cpu_count(),
        "usage_percent": usage,
        "per_core": clamp_items(cores),
    })


def collect_load(cfg: dict[str, Any], store: Any) -> dict[str, Any]:
    """Collect load averages and a combined overall usage percentage."""
    load = os.getloadavg() if hasattr(os, "getloadavg") else None
    cpu = store.get("cpu").get("data", {}).get("usage_percent")
    memory = store.get("memory").get("data", {}).get("used_percent")
    disks = store.get("disk").get("data", {}).get("disks", [])
    disk_usage = [item.get("used_percent") for item in disks if item.get("used_percent") is not None]
    disk = max(disk_usage) if disk_usage else None
    values = [float(item) for item in (cpu, memory, disk) if item is not None]
    overall = round(sum(values) / len(values), 1) if values else None
    return ok({
        "load1": round(load[0], 2) if load else None,
        "load5": round(load[1], 2) if load else None,
        "load15": round(load[2], 2) if load else None,
        "overall_percent": overall,
        "cpu_percent": cpu,
        "memory_percent": memory,
        "disk_percent": disk,
    })


# ---------------------------------------------------------------------------
# GPU, battery, USB and PCI
# ---------------------------------------------------------------------------

def collect_gpu(cfg: dict[str, Any]) -> dict[str, Any]:
    """Collect GPU names and when possible their utilization."""
    gpus: list[dict[str, Any]] = []

    if has_command("nvidia-smi"):
        output = run(["nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total,driver_version",
                      "--format=csv,noheader,nounits"], timeout=max(5, cfg_timeout()))
        for line in output.splitlines():
            parts = [part.strip() for part in line.split(",")]
            if len(parts) >= 4:
                gpus.append({"name": parts[0], "vendor": "NVIDIA", "usage_percent": to_float(parts[1]),
                             "memory_used_mib": to_float(parts[2]), "memory_total_mib": to_float(parts[3]),
                             "driver": parts[4] if len(parts) > 4 else None})

    if not gpus and sys.platform.startswith("linux"):
        output = run(["lspci"])
        for line in output.splitlines():
            if re.search(r"VGA|3D controller|Display controller", line, re.I):
                name = line.split(": ", 1)[-1].strip()
                gpus.append({"name": name, "vendor": name.split()[0] if name else None,
                             "usage_percent": None, "driver": None})
    if not gpus and sys.platform == "win32" and has_command("powershell"):
        output = run(["powershell", "-NoProfile", "-Command",
                      "Get-CimInstance Win32_VideoController | ForEach-Object { \"$($_.Name)|$($_.AdapterCompatibility)|$($_.AdapterRAM)\" }"])
        for line in output.splitlines():
            parts = line.split("|")
            if parts and parts[0]:
                gpus.append({"name": parts[0], "vendor": parts[1] if len(parts) > 1 else None,
                             "usage_percent": None, "memory_bytes": to_float(parts[2]) if len(parts) > 2 else None})
    if not gpus and sys.platform == "darwin":
        output = run(["system_profiler", "SPDisplaysDataType"])
        for line in output.splitlines():
            match = re.search(r"(?:Chipset|Device Name):\s*(.+)", line)
            if match:
                gpus.append({"name": match.group(1).strip(), "vendor": None, "usage_percent": None})
        vram = re.search(r"VRAM:\s*(.+)", output)
        if vram and gpus:
            gpus[0]["memory"] = vram.group(1).strip()

    data = {"available": bool(gpus), "gpus": clamp_items(gpus)}
    return ok(data) if gpus else unavailable(data, "No GPU information source found")


def collect_battery(cfg: dict[str, Any]) -> dict[str, Any]:
    """Collect battery type, charge and health information."""
    batteries: list[dict[str, Any]] = []

    if sys.platform.startswith("linux"):
        for path in sorted(glob.glob("/sys/class/power_supply/BAT*")):
            def read(name: str) -> str:
                try:
                    with open(os.path.join(path, name), "r", encoding="utf-8") as handle:
                        return handle.read().strip()
                except OSError:
                    return ""

            charge_full = to_float(read("energy_full") or read("charge_full"))
            charge_now = to_float(read("energy_now") or read("charge_now"))
            unit = "Wh" if read("energy_full") else "Ah"
            if charge_full and charge_full > 1000:
                charge_full /= 1_000_000
                if charge_now:
                    charge_now /= 1_000_000
            capacity = to_float(read("capacity"))
            if capacity is None:
                capacity = percent(charge_now, charge_full)
            batteries.append({
                "name": os.path.basename(path), "type": read("type") or "Battery",
                "technology": read("technology") or None, "status": read("status") or None,
                "manufacturer": read("manufacturer") or None, "model": read("model_name") or None,
                "charge_percent": capacity, "charge_full": charge_full, "charge_now": charge_now,
                "charge_unit": unit,
            })
    elif sys.platform == "win32" and has_command("powershell"):
        output = run(["powershell", "-NoProfile", "-Command",
                      "Get-CimInstance Win32_Battery | ForEach-Object { \"$($_.Name)|$($_.Chemistry)|$($_.EstimatedChargeRemaining)|$($_.FullChargeCapacity)|$($_.BatteryStatus)\" }"])
        for line in output.splitlines():
            parts = line.split("|")
            if len(parts) >= 3:
                batteries.append({"name": parts[0] or "Battery", "type": parts[1] or None,
                                  "charge_percent": to_float(parts[2]),
                                  "charge_full": to_float(parts[3]) if len(parts) > 3 else None,
                                  "charge_unit": "mWh", "status": parts[4] if len(parts) > 4 else None})
    elif sys.platform == "darwin":
        output = run(["pmset", "-g", "batt"])
        match = re.search(r"(\d+)%", output)
        source = re.search(r"drawing from '([^']+)'", output)
        if match:
            batteries.append({"name": "Internal battery", "type": source.group(1) if source else "Battery",
                              "charge_percent": to_float(match.group(1))})
    elif os.path.isfile("/system/build.prop") or has_command("dumpsys"):
        output = run(["dumpsys", "battery"])
        level, scale = to_float(re.search(r"level:\s*(\d+)", output).group(1)) if re.search(r"level:\s*(\d+)", output) else None, 100
        scale_match = re.search(r"scale:\s*(\d+)", output)
        scale = to_float(scale_match.group(1)) if scale_match else 100
        if level is not None:
            batteries.append({"name": "Android battery", "type": "Li-ion",
                              "charge_percent": percent(level, scale), "status": "charging" if "plugged: USB_AC" in output else "discharging"})

    data = {"available": bool(batteries), "batteries": clamp_items(batteries)}
    return ok(data) if batteries else unavailable(data, "No battery found")


def _usb_lines() -> list[str]:
    """Collect USB device description lines."""
    if has_command("lsusb"):
        return [line for line in run(["lsusb"]).splitlines() if line.strip()]
    if sys.platform == "win32" and has_command("powershell"):
        output = run(["powershell", "-NoProfile", "-Command",
                      "Get-PnpDevice -Class USB -PresentOnly | Select-Object -ExpandProperty FriendlyName"])
        return [line for line in output.splitlines() if line.strip()]
    if sys.platform == "darwin":
        output = run(["system_profiler", "SPUSBDataType"])
        return [line.strip() for line in output.splitlines()
                if line.strip() and not line.strip().endswith(":") and ":" not in line][:200]
    if has_command("dumpsys"):
        output = run(["dumpsys", "usb"])
        return [line.strip() for line in output.splitlines() if line.strip()][:200]
    return []


def collect_usb(cfg: dict[str, Any]) -> dict[str, Any]:
    """Collect attached USB devices."""
    devices = clamp_items(_usb_lines())
    data = {"available": bool(devices), "devices": devices}
    return ok(data) if devices else unavailable(data, "No USB device information source found")


def _pci_lines() -> list[str]:
    """Collect PCI device description lines."""
    if has_command("lspci"):
        return [line for line in run(["lspci", "-nn"]).splitlines() if line.strip()]
    if sys.platform == "win32" and has_command("powershell"):
        output = run(["powershell", "-NoProfile", "-Command",
                      "Get-PnpDevice -PresentOnly | Where-Object { $_.Class -match 'Display|Net|Storage|System|Media' } | Select-Object -ExpandProperty FriendlyName"])
        return [line for line in output.splitlines() if line.strip()]
    if sys.platform == "darwin":
        output = run(["system_profiler", "SPPCIDataType"])
        return [line.strip() for line in output.splitlines()
                if line.strip() and not line.strip().endswith(":") and ":" not in line][:200]
    if os.path.isfile("/proc/bus/pci/devices"):
        with open("/proc/bus/pci/devices", "r", encoding="utf-8") as handle:
            return [line.split("\t")[-1] for line in handle if line.strip()]
    return []


def collect_pci(cfg: dict[str, Any]) -> dict[str, Any]:
    """Collect PCI devices."""
    devices = clamp_items(_pci_lines())
    data = {"available": bool(devices), "devices": devices}
    return ok(data) if devices else unavailable(data, "No PCI device information source found")


# ---------------------------------------------------------------------------
# Wi-Fi and Bluetooth
# ---------------------------------------------------------------------------

def _make_network(mac: str, ssid: str | None, rssi: Any, channel: Any = None,
                  connected: bool = False) -> dict[str, Any]:
    """Build one Wi-Fi network entry with vendor and estimated distance."""
    return {
        "ssid": ssid or "hidden", "bssid": normalize_mac(mac) if mac else None,
        "vendor": oui_vendor(mac), "rssi_dbm": to_float(rssi),
        "estimated_distance_m": estimate_distance(to_float(rssi)),
        "channel": channel, "connected": connected,
    }


def _signal_to_rssi(value: Any) -> float | None:
    """Convert a Wi-Fi signal percentage to an approximate dBm value."""
    signal = to_float(value)
    return round(-100 + signal / 2, 1) if signal is not None else None


def _wifi_linux() -> tuple[bool, dict[str, Any] | None, list[dict[str, Any]]]:
    """Read Wi-Fi state on Linux with nmcli or iwlist."""
    wireless = glob.glob("/sys/class/net/*/wireless")
    nearby: list[dict[str, Any]] = []
    connected = None

    output = run(["nmcli", "-t", "-f", "IN-USE,SSID,BSSID,SIGNAL,CHAN", "device", "wifi", "list"],
                 timeout=max(8, cfg_timeout()))
    for line in output.splitlines():
        # nmcli -t escapes colons inside fields, so only split on real separators.
        parts = re.split(r"(?<!\\):", line, maxsplit=4)
        if len(parts) < 5:
            continue
        used, ssid, bssid, signal, channel = [part.replace("\\:", ":") for part in parts]
        entry = _make_network(bssid, ssid, _signal_to_rssi(signal), channel, used.strip() == "*")
        nearby.append(entry)
        if entry["connected"]:
            connected = entry

    if not output and has_command("iwlist"):
        interfaces = [os.path.basename(os.path.dirname(path)) for path in wireless]
        for interface in interfaces:
            scan = run(["iwlist", interface, "scan"], timeout=max(8, cfg_timeout()))
            current: dict[str, Any] = {}
            for line in scan.splitlines():
                stripped = line.strip()
                if stripped.startswith("Cell "):
                    current = {}
                match = re.search(r"Address:\s*([0-9A-Fa-f:]{17})", stripped)
                if match:
                    current["mac"] = match.group(1)
                match = re.search(r'ESSID:"([^"]*)"', stripped)
                if match:
                    current["ssid"] = match.group(1)
                match = re.search(r"Signal level=(-?\d+)\s*dBm", stripped)
                if match:
                    current["rssi"] = to_float(match.group(1))
                    if current.get("mac"):
                        nearby.append(_make_network(current["mac"], current.get("ssid"), current["rssi"]))
            config = run(["iwconfig", interface])
            match = re.search(r'ESSID:"([^"]+)"', config)
            if match:
                connected = {"ssid": match.group(1), "bssid": None, "rssi_dbm": None,
                             "estimated_distance_m": None, "connected": True}

    return bool(output or wireless or nearby), connected, clamp_items(nearby)


def _wifi_windows() -> tuple[bool, dict[str, Any] | None, list[dict[str, Any]]]:
    """Read Wi-Fi state on Windows with netsh."""
    output = run(["netsh", "wlan", "show", "interfaces"])
    connected = None
    fields: dict[str, str] = {}
    for line in output.splitlines():
        match = re.match(r"\s*(SSID|BSSID|Signal)\s*:\s*(.+)", line)
        if match:
            fields[match.group(1).lower()] = match.group(2).strip()
    if fields.get("ssid") and fields["ssid"].lower() != "disconnected":
        connected = _make_network(fields.get("bssid", ""), fields["ssid"],
                                  _signal_to_rssi(fields.get("signal", "").replace("%", "").strip()),
                                  connected=True)

    scan = run(["netsh", "wlan", "show", "networks", "mode=bssid"], timeout=max(8, cfg_timeout()))
    nearby: list[dict[str, Any]] = []
    ssid, mac, rssi = None, None, None

    def add() -> None:
        if ssid and mac:
            nearby.append(_make_network(mac, ssid, rssi))

    for line in scan.splitlines():
        match = re.match(r"\s*SSID\s+\d+\s*:\s*(.*)", line)
        if match:
            add()
            ssid, mac, rssi = match.group(1).strip() or "hidden", None, None
            continue
        match = re.match(r"\s*BSSID\s+\d+\s*:\s*([0-9A-Fa-f:]{17})", line)
        if match:
            add()
            mac, rssi = match.group(1), None
            continue
        match = re.match(r"\s*Signal\s*:\s*(\d+)%", line)
        if match and mac:
            rssi = _signal_to_rssi(match.group(1))
    add()
    return bool(output or scan), connected, clamp_items(nearby)


def _wifi_macos() -> tuple[bool, dict[str, Any] | None, list[dict[str, Any]]]:
    """Read Wi-Fi state on macOS with airport or networksetup."""
    airport = "/System/Library/PrivateFrameworks/Apple80211.framework/Versions/Current/Resources/airport"
    tool = airport if os.path.isfile(airport) else first_command("airport", "networksetup")
    if not tool:
        return False, None, []
    info = run([tool, "-I"]) if tool == airport else ""
    connected = None
    if info:
        ssid = re.search(r"SSID:\s*(.+)", info)
        bssid = re.search(r"BSSID:\s*([0-9a-fA-F:]{17})", info)
        rssi = re.search(r"agrCtlRSSI:\s*(-?\d+)", info)
        if ssid:
            connected = _make_network(bssid.group(1) if bssid else "", ssid.group(1),
                                      rssi.group(1) if rssi else None, connected=True)
    nearby: list[dict[str, Any]] = []
    if tool == airport:
        scan = run([tool, "-s"], timeout=max(8, cfg_timeout()))
        for line in scan.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 3 and re.fullmatch(r"[0-9a-fA-F:]{17}", parts[1]):
                nearby.append(_make_network(parts[1], parts[0], parts[2], parts[3] if len(parts) > 3 else None))
    return bool(info or nearby), connected, clamp_items(nearby)


def _wifi_android() -> tuple[bool, dict[str, Any] | None, list[dict[str, Any]]]:
    """Read Wi-Fi state on Android with dumpsys."""
    output = run(["dumpsys", "wifi"], timeout=max(8, cfg_timeout()))
    if not output:
        return False, None, []
    ssid = re.search(r'SSID:\s*"?([^"\n]+)"?', output)
    bssid = re.search(r"BSSID:\s*([0-9a-fA-F:]{17})", output)
    rssi = re.search(r"RSSI:\s*(-?\d+)", output)
    connected = _make_network(bssid.group(1) if bssid else "", ssid.group(1) if ssid else None,
                              rssi.group(1) if rssi else None, connected=True) if ssid else None
    nearby = []
    for mac, strength in re.findall(r"([0-9a-fA-F]{2}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2})\s+(-?\d+)", output):
        nearby.append(_make_network(mac, None, strength))
    return True, connected, clamp_items(nearby)


def collect_wifi(cfg: dict[str, Any]) -> dict[str, Any]:
    """Collect connected Wi-Fi SSID and nearby networks."""
    system = platform.system()
    if system == "Android" or os.path.exists("/system/build.prop"):
        available, connected, nearby = _wifi_android()
    elif system == "Windows":
        available, connected, nearby = _wifi_windows()
    elif system == "Darwin":
        available, connected, nearby = _wifi_macos()
    else:
        available, connected, nearby = _wifi_linux()
    data = {"available": available, "connected": connected, "nearby": nearby}
    return ok(data) if available else unavailable(data, "No Wi-Fi interface found")


def _bt_entry(mac: str, name: str | None, rssi: Any = None,
              connected: bool = False, extra: str | None = None) -> dict[str, Any]:
    """Build one Bluetooth device entry."""
    entry = {
        "name": name or "unknown", "mac": normalize_mac(mac),
        "vendor": oui_vendor(mac) or (extra if extra and not name else None),
        "connected": connected, "rssi_dbm": to_float(rssi),
        "estimated_distance_m": estimate_distance(to_float(rssi)),
    }
    return entry


def _bluetooth_linux() -> tuple[bool, list[dict[str, Any]], list[dict[str, Any]]]:
    """Read Bluetooth devices on Linux with bluetoothctl."""
    if not has_command("bluetoothctl"):
        return bool(glob.glob("/sys/class/bluetooth")), [], []
    devices: dict[str, dict[str, Any]] = {}
    output = run(["bluetoothctl", "devices"], timeout=max(5, cfg_timeout()))
    for mac, name in re.findall(r"Device\s+([0-9A-Fa-f:]{17})\s+(.*)", output):
        info = run(["bluetoothctl", "info", mac], timeout=cfg_timeout())
        connected = "Connected: yes" in info
        rssi_match = re.search(r"RSSI:\s*(-?\d+)", info)
        manufacturer = re.search(r"Manufacturer:\s*(.+)", info)
        entry = _bt_entry(mac, name.strip() or None, rssi_match.group(1) if rssi_match else None,
                          connected, manufacturer.group(1).strip() if manufacturer else None)
        devices[entry["mac"]] = entry

    scan = run(["bluetoothctl", "scan", "on"], timeout=min(15, max(5, cfg_timeout() * 3)))
    for line in scan.splitlines():
        match = re.search(r"Device\s+([0-9A-Fa-f:]{17})\s+(.*)", line)
        if not match:
            continue
        mac, tail = match.group(1), match.group(2)
        rssi_match = re.search(r"RSSI:\s*(-?\d+)", tail)
        name = re.split(r"\s{2,}|RSSI:", tail)[0].strip() or None
        entry = _bt_entry(mac, name, rssi_match.group(1) if rssi_match else None)
        if entry["mac"] in devices:
            if entry["rssi_dbm"] is not None:
                devices[entry["mac"]]["rssi_dbm"] = entry["rssi_dbm"]
                devices[entry["mac"]]["estimated_distance_m"] = entry["estimated_distance_m"]
        else:
            devices[entry["mac"]] = entry

    values = list(devices.values())
    connected = [entry for entry in values if entry["connected"]]
    nearby = [entry for entry in values if not entry["connected"]]
    return True, clamp_items(connected), clamp_items(nearby)


def _bluetooth_macos() -> tuple[bool, list[dict[str, Any]], list[dict[str, Any]]]:
    """Read Bluetooth devices on macOS with system_profiler."""
    output = run(["system_profiler", "SPBluetoothDataType", "-json"], timeout=max(10, cfg_timeout()))
    if not output:
        return False, [], []
    try:
        payload = json.loads(output)
    except ValueError:
        return False, [], []
    connected: list[dict[str, Any]] = []
    nearby: list[dict[str, Any]] = []
    raw = payload.get("SPBluetoothDataType", [])
    for section in raw if isinstance(raw, list) else [raw]:
        for key, entries in section.items():
            if not isinstance(entries, list):
                continue
            for item in entries:
                if not isinstance(item, dict):
                    continue
                name = next(iter(item))
                details = item.get(name) or {}
                mac = details.get("device_address", "")
                rssi = details.get("device_RSSI") if isinstance(details, dict) else None
                entry = _bt_entry(mac, name, rssi, "Connected" in key)
                (connected if entry["connected"] else nearby).append(entry)
    return True, clamp_items(connected), clamp_items(nearby)


def _bluetooth_windows() -> tuple[bool, list[dict[str, Any]], list[dict[str, Any]]]:
    """Read Bluetooth devices on Windows with PowerShell."""
    output = run(["powershell", "-NoProfile", "-Command",
                  "Get-PnpDevice -Class Bluetooth | ForEach-Object { \"$($_.FriendlyName)|$($_.InstanceId)|$($_.Status)\" }"],
                 timeout=max(10, cfg_timeout()))
    connected: list[dict[str, Any]] = []
    nearby: list[dict[str, Any]] = []
    for line in output.splitlines():
        parts = line.split("|")
        if len(parts) < 2:
            continue
        hex_mac = re.search(r"([0-9A-Fa-f]{12})", parts[1].replace("_", "").replace("-", ""))
        mac = ""
        if hex_mac:
            raw = hex_mac.group(1).upper()
            mac = ":".join(raw[i:i + 2] for i in range(0, 12, 2))
        entry = _bt_entry(mac or "00:00:00:00:00:00", parts[0],
                          None, len(parts) > 2 and parts[2].strip() == "OK")
        (connected if entry["connected"] else nearby).append(entry)
    return bool(output), clamp_items(connected), clamp_items(nearby)


def _bluetooth_android() -> tuple[bool, list[dict[str, Any]], list[dict[str, Any]]]:
    """Read Bluetooth devices on Android with dumpsys."""
    output = run(["dumpsys", "bluetooth_manager"], timeout=max(8, cfg_timeout()))
    if not output:
        return False, [], []
    nearby = []
    for mac, name in re.findall(r"([0-9A-Fa-f:]{17})\s+(.+)", output):
        nearby.append(_bt_entry(mac, name.strip() or None))
    return True, [], clamp_items(nearby)


def collect_bluetooth(cfg: dict[str, Any]) -> dict[str, Any]:
    """Collect connected and nearby Bluetooth devices."""
    system = platform.system()
    if system == "Android" or os.path.exists("/system/build.prop"):
        available, connected, nearby = _bluetooth_android()
    elif system == "Windows":
        available, connected, nearby = _bluetooth_windows()
    elif system == "Darwin":
        available, connected, nearby = _bluetooth_macos()
    else:
        available, connected, nearby = _bluetooth_linux()
    data = {"available": available, "connected": connected, "nearby": nearby}
    return ok(data) if available else unavailable(data, "No Bluetooth adapter found")


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------

def _groups() -> list[str]:
    """Return the current user's group names."""
    if os.name == "posix":
        try:
            return [grp.getgrgid(gid).gr_name for gid in os.getgroups()]
        except OSError:
            return []
    output = run(["whoami", "/groups"])
    return [part.strip() for part in output.splitlines() if part.strip()]


def _shell() -> str | None:
    """Return the preferred shell when the platform exposes it."""
    if os.name == "posix":
        try:
            return pwd.getpwuid(os.getuid()).pw_shell
        except (KeyError, OSError):
            return os.environ.get("SHELL")
    return os.environ.get("ComSpec") or os.environ.get("PSModulePath", "").split(";")[0] or None


def _logged_in_users() -> list[dict[str, str]]:
    """Return other logged-in users and their login times."""
    users: list[dict[str, str]] = []
    output = run(["who"]) or run(["users"])
    if output:
        for line in output.splitlines()[:200]:
            parts = line.split()
            if not parts:
                continue
            entry = {"user": parts[0], "terminal": parts[1] if len(parts) > 1 else None,
                     "login": " ".join(parts[2:5]) if len(parts) >= 5 else None}
            if entry not in users:
                users.append(entry)
    elif sys.platform == "win32":
        output = run(["quser"])
        for line in output.splitlines()[1:]:
            parts = line.split()
            if parts:
                users.append({"user": parts[0].replace(">", ""), "terminal": parts[1] if len(parts) > 1 else None,
                              "login": " ".join(parts[-3:]) if len(parts) > 3 else None})
    return clamp_items(users)


def _own_login_history() -> list[str]:
    """Return the current user's recent login times."""
    username = getpass.getuser()
    output = run(["last", "-n", "10", username]) or run(["lastlog", "-u", username])
    return [line.strip() for line in output.splitlines() if line.strip()][:10]


def collect_users(cfg: dict[str, Any]) -> dict[str, Any]:
    """Collect user name, groups, shell and login information."""
    return ok({
        "username": getpass.getuser(),
        "groups": _groups(),
        "shell": _shell(),
        "logged_in": _logged_in_users(),
        "own_login_times": _own_login_history(),
    })
