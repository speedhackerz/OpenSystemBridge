"""Camera, microphone, audio, live stream and short recording support.

External tools such as ffmpeg, v4l2-ctl, arecord or powershell are used when
they are installed. No third-party Python package is required.
"""

from __future__ import annotations

import glob
import os
import platform
import re
import struct
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterator

from .config import ROOT
from .util import clamp_items, first_command, has_command, run, run_cmd, to_int, unique

DATA_DIR = ROOT / "data"
PHOTO_PATH = DATA_DIR / "photo.jpg"
AUDIO_PATH = DATA_DIR / "audio.wav"


def ok(data: dict[str, Any]) -> dict[str, Any]:
    """Create a successful collector result."""
    return {"status": "ok", "data": data}


def unavailable(data: dict[str, Any], reason: str) -> dict[str, Any]:
    """Create a result for an unavailable feature."""
    data.setdefault("available", False)
    return {"status": "unavailable", "data": data, "error": reason}


def _timeout(cfg: dict[str, Any]) -> int:
    """Return the configured command timeout."""
    return max(5, int(cfg.get("general", {}).get("command_timeout", 5)))


def file_stamp(path: Path) -> int:
    """Return a file modification stamp for cache-safe URLs."""
    try:
        return int(path.stat().st_mtime)
    except OSError:
        return 0


def photo_url() -> str | None:
    """Return a cache-safe photo URL when a photo exists."""
    if not PHOTO_PATH.is_file() or PHOTO_PATH.stat().st_size == 0:
        return None
    return f"/photo.jpg?t={file_stamp(PHOTO_PATH)}"


def audio_url() -> str | None:
    """Return a cache-safe recording URL when a recording exists."""
    if not AUDIO_PATH.is_file() or AUDIO_PATH.stat().st_size <= 44:
        return None
    return f"/audio.wav?t={file_stamp(AUDIO_PATH)}"


def delete_audio() -> bool:
    """Delete the current recording from disk."""
    try:
        if AUDIO_PATH.exists():
            AUDIO_PATH.unlink()
            return True
    except OSError:
        return False
    return False


# ---------------------------------------------------------------------------
# Cameras and photos
# ---------------------------------------------------------------------------

def _linux_cameras() -> list[dict[str, Any]]:
    """List cameras on Linux with v4l2-ctl and /dev/video devices."""
    cameras: list[dict[str, Any]] = []
    output = run(["v4l2-ctl", "--list-devices"], timeout=_timeout({}))
    blocks = re.split(r"\n\s*\n", output)
    for block in blocks:
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        name = lines[0]
        devices = [line for line in lines[1:] if line.startswith("/dev/")]
        for device in devices or [None]:
            info = run(["v4l2-ctl", "-d", device, "--info"], timeout=_timeout({})) if device else ""
            card = re.search(r"Card type\s*:\s*(.+)", info)
            driver = re.search(r"Driver name\s*:\s*(.+)", info)
            formats = run(["v4l2-ctl", "-d", device, "--list-formats-ext"], timeout=_timeout({})) if device else ""
            resolutions = unique(re.findall(r"\b(\d+x\d+)\b", formats))[:12]
            cameras.append({
                "name": card.group(1).strip() if card else name,
                "device": device, "type": "USB or built-in video device",
                "driver": driver.group(1).strip() if driver else None,
                "resolutions": resolutions,
            })
    if not cameras:
        for device in sorted(glob.glob("/dev/video*")):
            cameras.append({"name": os.path.basename(device), "device": device,
                            "type": "video device", "driver": None, "resolutions": []})
    return cameras


def _windows_cameras() -> list[dict[str, Any]]:
    """List cameras on Windows with PowerShell."""
    output = run(["powershell", "-NoProfile", "-Command",
                  "Get-PnpDevice -Class Camera,Image -ErrorAction SilentlyContinue | "
                  "ForEach-Object { \"$($_.FriendlyName)|$($_.Status)|$($_.InstanceId)\" }"], timeout=10)
    cameras = []
    for line in output.splitlines():
        parts = line.split("|")
        if parts and parts[0]:
            cameras.append({"name": parts[0], "device": parts[2] if len(parts) > 2 else None,
                            "type": "Camera", "status": parts[1] if len(parts) > 1 else None,
                            "driver": None, "resolutions": []})
    return cameras


def _macos_cameras() -> list[dict[str, Any]]:
    """List cameras on macOS with system_profiler."""
    output = run(["system_profiler", "SPCameraDataType"], timeout=10)
    cameras = []
    for line in output.splitlines():
        match = re.match(r"\s{4}([A-Za-z0-9].+):\s*$", line)
        if match and "Camera" not in line:
            cameras.append({"name": match.group(1).strip(), "device": None,
                            "type": "Built-in or USB camera", "driver": None, "resolutions": []})
        match = re.search(r"Model ID:\s*(.+)", line)
        if match and cameras:
            cameras[-1]["type"] = match.group(1).strip()
    return cameras


def _android_cameras() -> list[dict[str, Any]]:
    """List cameras on Android with dumpsys."""
    output = run(["dumpsys", "media.camera"], timeout=10)
    cameras = []
    for camera_id in unique(re.findall(r"Camera ID\s*[:=]\s*(\d+)", output)):
        cameras.append({"name": f"Camera {camera_id}", "device": camera_id,
                        "type": "Android camera", "driver": None, "resolutions": []})
    if not cameras and output:
        cameras.append({"name": "Android camera", "device": None,
                        "type": "Android camera", "driver": None, "resolutions": []})
    return cameras


def list_cameras(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """List available cameras for the current platform."""
    system = platform.system()
    if system == "Windows":
        cameras = _windows_cameras()
    elif system == "Darwin":
        cameras = _macos_cameras()
    elif system == "Android" or os.path.exists("/system/build.prop"):
        cameras = _android_cameras()
    else:
        cameras = _linux_cameras()
    return clamp_items(cameras)


def capture_photo(cfg: dict[str, Any]) -> dict[str, Any]:
    """Capture one photo when a camera and capture tool are available."""
    settings = cfg.get("camera_capture", {})
    cameras = list_cameras(cfg)
    if not cameras:
        return {"ok": False, "error": "no camera available"}

    width = int(settings.get("width", 640))
    height = int(settings.get("height", 480))
    quality = int(settings.get("quality", 85))
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    temporary = PHOTO_PATH.with_suffix(".tmp.jpg")
    if temporary.exists():
        temporary.unlink()

    camera = cameras[0]
    commands: list[list[str]] = []
    last_error = "no photo capture tool found"
    if platform.system() == "Linux":
        if has_command("fswebcam"):
            commands.append(["fswebcam", "--no-banner", "-r", f"{width}x{height}",
                             "--jpeg", str(quality), "-o", str(temporary)])
        if has_command("ffmpeg") and camera.get("device"):
            commands.append(["ffmpeg", "-y", "-loglevel", "error", "-f", "v4l2",
                             "-video_size", f"{width}x{height}", "-i", camera["device"],
                             "-frames:v", "1", "-q:v", str(max(2, min(31, 35 - quality // 3))), str(temporary)])
    elif platform.system() == "Windows" and has_command("ffmpeg"):
        commands.append(["ffmpeg", "-y", "-loglevel", "error", "-f", "dshow",
                         "-i", f"video={camera['name']}", "-frames:v", "1", str(temporary)])
    elif platform.system() == "Darwin":
        if has_command("imagesnap"):
            commands.append(["imagesnap", "-w", "1", str(temporary)])
        if has_command("ffmpeg"):
            commands.append(["ffmpeg", "-y", "-loglevel", "error", "-f", "avfoundation",
                             "-i", "0", "-frames:v", "1", str(temporary)])

    for command in commands:
        out, err, code = run_cmd(command, timeout=_timeout(cfg))
        if code == 0 and temporary.is_file() and temporary.stat().st_size > 0:
            os.replace(temporary, PHOTO_PATH)
            return {"ok": True, "path": str(PHOTO_PATH)}
        last_error = (err or out or f"exit code {code}").strip()[:300]
    if temporary.exists():
        temporary.unlink()
    return {"ok": False, "error": last_error}


def collect_camera(cfg: dict[str, Any]) -> dict[str, Any]:
    """Collect camera inventory and photo settings."""
    cameras = list_cameras(cfg)
    data = {
        "available": bool(cameras), "cameras": cameras,
        "photo_available": photo_url() is not None,
        "photo_interval": int(cfg.get("camera_capture", {}).get("interval", 25)),
        "photo_enabled": bool(cfg.get("camera_capture", {}).get("enabled", False)),
        "video_enabled": bool(cfg.get("video_stream", {}).get("enabled", False)),
    }
    return ok(data) if cameras else unavailable(data, "No camera found")


# ---------------------------------------------------------------------------
# Microphones and audio devices
# ---------------------------------------------------------------------------

def _linux_microphones() -> list[dict[str, Any]]:
    """List microphones on Linux with arecord or pactl."""
    microphones: list[dict[str, Any]] = []
    output = run(["arecord", "-l"], timeout=_timeout({}))
    for line in output.splitlines():
        match = re.match(r"\s*card\s+(\d+):\s*([^\[]+)\[(.+?)\],\s*device\s+(\d+):\s*([^\[]+)\[(.+?)\]", line)
        if match:
            card, card_name, driver, device, name, subname = match.groups()
            microphones.append({"name": f"{name.strip()} ({subname.strip()})", "device": f"hw:{card},{device}",
                                "type": "ALSA", "driver": driver.strip(), "vendor": card_name.strip()})
    if not microphones:
        output = run(["pactl", "list", "short", "sources"])
        for line in output.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and not parts[1].endswith(".monitor"):
                microphones.append({"name": parts[1], "device": parts[1], "type": "PulseAudio/PipeWire"})
    return microphones


def _windows_microphones() -> list[dict[str, Any]]:
    """List microphones on Windows with ffmpeg dshow."""
    if not has_command("ffmpeg"):
        return []
    _, err, _ = run_cmd(["ffmpeg", "-list_devices", "true", "-f", "dshow", "-i", "dummy"], timeout=8)
    microphones = []
    for name in re.findall(r'"([^"\n]+)"\s+\(audio\)', err):
        microphones.append({"name": name, "device": name, "type": "DirectShow"})
    return unique(microphones)


def _macos_microphones() -> list[dict[str, Any]]:
    """List microphones on macOS with system_profiler."""
    output = run(["system_profiler", "SPAudioDataType"], timeout=10)
    microphones = []
    for line in output.splitlines():
        if re.search(r"Input|Microphone", line, re.I) and ":" not in line:
            name = line.strip()
            if name:
                microphones.append({"name": name, "device": name, "type": "CoreAudio"})
    return microphones


def _android_microphones() -> list[dict[str, Any]]:
    """List microphones on Android with dumpsys."""
    output = run(["dumpsys", "media.audio_flinger"], timeout=10)
    names = unique(re.findall(r"(?:Input|input thread)[^\n]*?name[:=]\s*([^\s]+)", output))
    return [{"name": name, "device": name, "type": "Android audio"} for name in names]


def list_microphones(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """List available microphones for the current platform."""
    system = platform.system()
    if system == "Windows":
        microphones = _windows_microphones()
    elif system == "Darwin":
        microphones = _macos_microphones()
    elif system == "Android" or os.path.exists("/system/build.prop"):
        microphones = _android_microphones()
    else:
        microphones = _linux_microphones()
    return clamp_items(microphones)


def _playing_linux() -> list[dict[str, Any]]:
    """List currently playing audio through PulseAudio/PipeWire."""
    if not has_command("pactl"):
        return []
    output = run(["pactl", "list", "sink-inputs"], timeout=_timeout({}))
    playing = []
    for block in re.split(r"\nSink Input #\d+", output)[1:]:
        application = re.search(r'application\.name\s*=\s*"([^"]+)"', block)
        media = re.search(r'media\.name\s*=\s*"([^"]+)"', block)
        sink = re.search(r"Sink:\s*(\d+)", block)
        mute = re.search(r"Mute:\s*(\w+)", block)
        playing.append({
            "application": application.group(1) if application else "unknown",
            "title": media.group(1) if media else None,
            "sink": sink.group(1) if sink else None,
            "muted": mute.group(1) == "yes" if mute else None,
        })
    return playing


def _audio_devices(cfg: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (devices, currently playing items)."""
    devices: list[dict[str, Any]] = []
    playing: list[dict[str, Any]] = []
    system = platform.system()

    if has_command("pactl"):
        for kind, command in (("output", ["pactl", "list", "short", "sinks"]),
                              ("input", ["pactl", "list", "short", "sources"])):
            for line in run(command).splitlines():
                parts = line.split("\t")
                if len(parts) >= 2:
                    devices.append({"name": parts[1], "kind": kind,
                                    "driver": parts[2] if len(parts) > 2 else None,
                                    "state": parts[3] if len(parts) > 3 else None})
        playing = _playing_linux()
    elif system == "Windows" and has_command("powershell"):
        output = run(["powershell", "-NoProfile", "-Command",
                      "Get-CimInstance Win32_SoundDevice | ForEach-Object { \"$($_.Name)|$($_.Status)|$($_.Manufacturer)\" }"], timeout=10)
        for line in output.splitlines():
            parts = line.split("|")
            if parts and parts[0]:
                devices.append({"name": parts[0], "kind": "audio device",
                                "state": parts[1] if len(parts) > 1 else None,
                                "vendor": parts[2] if len(parts) > 2 else None})
    elif system == "Darwin":
        output = run(["system_profiler", "SPAudioDataType"], timeout=10)
        for line in output.splitlines():
            if re.match(r"^\s{4}[A-Za-z0-9].*:\s*$", line):
                name = line.strip().rstrip(":")
                if name:
                    devices.append({"name": name, "kind": "CoreAudio device"})
    elif has_command("dumpsys"):
        output = run(["dumpsys", "media.audio_flinger"], timeout=10)
        for name in unique(re.findall(r"Output thread\s+0x[0-9a-f]+\s+name\s+([^\s]+)", output)):
            devices.append({"name": name, "kind": "Android output"})
    if not devices and has_command("aplay"):
        output = run(["aplay", "-l"])
        for line in output.splitlines():
            if "card" in line and "device" in line:
                devices.append({"name": line.strip(), "kind": "ALSA playback device"})
    return clamp_items(devices), clamp_items(playing)


def collect_audio(cfg: dict[str, Any]) -> dict[str, Any]:
    """Collect audio devices and current playback information."""
    devices, playing = _audio_devices(cfg)
    data = {"available": bool(devices), "devices": devices, "playing": playing}
    return ok(data) if devices else unavailable(data, "No audio device information source found")


def collect_microphone(cfg: dict[str, Any], recorder: "RecordingManager",
                       live: "LiveAudioStreamer") -> dict[str, Any]:
    """Collect microphone inventory, live state and recording state."""
    microphones = list_microphones(cfg)
    data = {
        "available": bool(microphones) or recorder.supported(),
        "microphones": microphones,
        "recording": recorder.is_recording(),
        "stream_enabled": bool(cfg.get("audio_stream", {}).get("enabled", False)),
        "live_enabled": live.supported(),
        "live_active": live.active_count() > 0,
        "audio_available": audio_url() is not None,
        "audio_url": audio_url(),
    }
    return ok(data) if data["available"] else unavailable(data, "No microphone found")


# ---------------------------------------------------------------------------
# Shared stream process helpers
# ---------------------------------------------------------------------------

def wav_header(sample_rate: int, channels: int, bits: int = 16,
               data_size: int = 0x7FFFFFFF) -> bytes:
    """Build a WAV header suitable for progressive streaming."""
    byte_rate = sample_rate * channels * bits // 8
    block_align = channels * bits // 8
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + data_size, b"WAVE", b"fmt ", 16,
        1, channels, sample_rate, byte_rate, block_align, bits, b"data", data_size,
    )


def iter_jpeg_frames(stream: Any, limit: int = 4_000_000) -> Iterator[bytes]:
    """Yield complete JPEG frames from an MJPEG byte stream."""
    buffer = bytearray()
    while True:
        chunk = stream.read(8192)
        if not chunk:
            return
        buffer.extend(chunk)
        while True:
            start = buffer.find(b"\xff\xd8")
            if start < 0:
                if len(buffer) > 1:
                    del buffer[:-1]
                break
            if start:
                del buffer[:start]
            end = buffer.find(b"\xff\xd9", 2)
            if end < 0:
                if len(buffer) > limit:
                    buffer.clear()
                break
            end += 2
            frame = bytes(buffer[:end])
            del buffer[:end]
            if len(frame) > 2:
                yield frame


class _ProcessManager:
    """Base class tracking one subprocess per browser client."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._processes: dict[str, subprocess.Popen[bytes]] = {}

    def active_count(self) -> int:
        """Return the number of active processes."""
        with self._lock:
            return sum(1 for process in self._processes.values() if process.poll() is None)

    def get(self, client_id: str) -> subprocess.Popen[bytes] | None:
        """Return the process for a client, if it is still running."""
        with self._lock:
            return self._processes.get(client_id)

    def add(self, client_id: str, command: list[str]) -> bool:
        """Start and register a subprocess."""
        with self._lock:
            self.stop(client_id)
            try:
                process = subprocess.Popen(
                    command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
                )
            except OSError:
                return False
            self._processes[client_id] = process
            return True

    def stop(self, client_id: str) -> bool:
        """Stop and remove one client process."""
        with self._lock:
            process = self._processes.pop(client_id, None)
            if process is None:
                return False
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=2)
            return True

    def close_all(self) -> None:
        """Stop every active process during shutdown."""
        with self._lock:
            for client_id in list(self._processes):
                self.stop(client_id)


# ---------------------------------------------------------------------------
# Live audio stream
# ---------------------------------------------------------------------------

class LiveAudioStreamer(_ProcessManager):
    """Streams microphone PCM directly to the browser as a WAV response."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        super().__init__()
        self.cfg = cfg

    def supported(self) -> bool:
        """Return True when a microphone streamer is available."""
        return bool(self.cfg.get("audio_stream", {}).get("enabled", False)) and first_command("ffmpeg", "arecord") is not None

    def _command(self) -> list[str]:
        """Build the raw PCM capture command."""
        settings = self.cfg.get("audio_stream", {})
        rate = int(settings.get("sample_rate", 16000))
        channels = int(settings.get("channels", 1))
        microphones = list_microphones(self.cfg)
        system = platform.system()

        if system == "Linux" and has_command("arecord"):
            device = microphones[0].get("device", "default") if microphones else "default"
            return ["arecord", "-q", "-t", "raw", "-f", "S16_LE", "-r", str(rate),
                    "-c", str(channels), "-D", device, "-"]
        if system == "Windows" and has_command("ffmpeg"):
            name = microphones[0].get("name", "default") if microphones else "default"
            return ["ffmpeg", "-loglevel", "error", "-f", "dshow", "-i", f"audio={name}",
                    "-f", "s16le", "-ar", str(rate), "-ac", str(channels), "pipe:1"]
        if system == "Darwin" and has_command("ffmpeg"):
            return ["ffmpeg", "-loglevel", "error", "-f", "avfoundation", "-i", ":0",
                    "-f", "s16le", "-ar", str(rate), "-ac", str(channels), "pipe:1"]
        if has_command("ffmpeg"):
            device = microphones[0].get("device", "default") if microphones else "default"
            return ["ffmpeg", "-loglevel", "error", "-f", "alsa", "-i", device,
                    "-f", "s16le", "-ar", str(rate), "-ac", str(channels), "pipe:1"]
        return []

    def open(self, client_id: str) -> dict[str, Any]:
        """Start a live stream for one client."""
        if not self.cfg.get("audio_stream", {}).get("enabled", False):
            return {"ok": False, "error": "audio_stream.enabled is false"}
        command = self._command()
        if not command:
            return {"ok": False, "error": "no audio capture tool found"}
        if not self.add(client_id, command):
            return {"ok": False, "error": "unable to start audio stream"}
        return {"ok": True, "client_id": client_id}

    def pcm(self, client_id: str) -> Iterator[bytes]:
        """Yield raw PCM chunks for one client and clean up afterwards."""
        process = self.get(client_id)
        if process is None or process.stdout is None:
            return
        try:
            while True:
                chunk = process.stdout.read(4096)
                if not chunk:
                    break
                yield chunk
        finally:
            self.stop(client_id)


# ---------------------------------------------------------------------------
# Short recording with automatic cleanup
# ---------------------------------------------------------------------------

class RecordingManager(_ProcessManager):
    """Records short clips on demand and removes them after a short delay."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        super().__init__()
        self.cfg = cfg
        self._temporary = DATA_DIR / "audio.tmp.wav"

    def supported(self) -> bool:
        """Return True when a recording tool is available."""
        return bool(self.cfg.get("audio_stream", {}).get("enabled", False)) and first_command("ffmpeg", "arecord") is not None

    def is_recording(self) -> bool:
        """Return True while a recording is active."""
        return self.active_count() > 0

    def status(self) -> dict[str, Any]:
        """Return the current recording state."""
        return {
            "recording": self.is_recording(),
            "audio_available": audio_url() is not None,
            "audio_url": audio_url(),
            "retention_seconds": int(self.cfg.get("audio_stream", {}).get("retention_seconds", 60)),
        }

    def record(self) -> dict[str, Any]:
        """Start a new short recording."""
        if not self.cfg.get("audio_stream", {}).get("enabled", False):
            return {"ok": False, "error": "audio_stream.enabled is false"}
        if self.is_recording():
            return {"ok": True, "message": "already recording"}
        if not self.supported():
            return {"ok": False, "error": "no recording tool found"}
        settings = self.cfg.get("audio_stream", {})
        rate = int(settings.get("sample_rate", 16000))
        channels = int(settings.get("channels", 1))
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        if self._temporary.exists():
            self._temporary.unlink()

        command = self._command(rate, channels)
        if not command:
            return {"ok": False, "error": "microphone capture unavailable on this platform"}
        if not self.add("__recording__", command):
            return {"ok": False, "error": "unable to start recording"}
        return {"ok": True, "message": "recording started"}

    def _command(self, rate: int, channels: int) -> list[str]:
        """Build the platform-specific recording command."""
        system = platform.system()
        microphones = list_microphones(self.cfg)
        if system == "Linux" and has_command("arecord"):
            device = microphones[0].get("device", "default") if microphones else "default"
            return ["arecord", "-q", "-f", "S16_LE", "-r", str(rate), "-c", str(channels),
                    "-D", device, "-t", "wav", str(self._temporary)]
        if system == "Windows" and has_command("ffmpeg"):
            name = microphones[0].get("name", "default") if microphones else "default"
            return ["ffmpeg", "-y", "-loglevel", "error", "-f", "dshow", "-i", f"audio={name}",
                    "-ar", str(rate), "-ac", str(channels), str(self._temporary)]
        if system == "Darwin" and has_command("ffmpeg"):
            return ["ffmpeg", "-y", "-loglevel", "error", "-f", "avfoundation", "-i", ":0",
                    "-ac", str(channels), str(self._temporary)]
        if has_command("ffmpeg"):
            device = microphones[0].get("device", "default") if microphones else "default"
            return ["ffmpeg", "-y", "-loglevel", "error", "-f", "alsa", "-i", device,
                    "-ar", str(rate), "-ac", str(channels), str(self._temporary)]
        return []

    def stop_record(self) -> dict[str, Any]:
        """Stop the recording and publish it only for a short time."""
        process = self.get("__recording__")
        if process is None:
            return {"ok": False, "error": "no active recording"}
        self.stop("__recording__")
        if self._temporary.is_file() and self._temporary.stat().st_size > 44:
            os.replace(self._temporary, AUDIO_PATH)
            return {"ok": True, "message": "recording saved", "path": str(AUDIO_PATH)}
        if self._temporary.exists():
            self._temporary.unlink()
        return {"ok": False, "error": "no audio data captured"}

    def cleanup(self) -> None:
        """Delete recordings that exceeded the configured retention time."""
        retention = int(self.cfg.get("audio_stream", {}).get("retention_seconds", 60))
        if retention <= 0:
            return
        now = time.time()
        for path in (AUDIO_PATH, self._temporary):
            try:
                if path.is_file() and now - path.stat().st_mtime > retention:
                    path.unlink()
            except OSError:
                pass

    def close(self) -> None:
        """Stop recording and remove temporary data on shutdown."""
        self.close_all()
        if self._temporary.exists():
            self._temporary.unlink()
        delete_audio()


# ---------------------------------------------------------------------------
# Live video stream
# ---------------------------------------------------------------------------

class VideoStreamer(_ProcessManager):
    """Streams MJPEG frames directly to the browser without storing files."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        super().__init__()
        self.cfg = cfg

    def supported(self) -> bool:
        """Return True when live video is enabled and a camera exists."""
        return bool(self.cfg.get("video_stream", {}).get("enabled", False)) and bool(list_cameras(self.cfg))

    def _command(self) -> list[str]:
        """Build the MJPEG capture command."""
        settings = self.cfg.get("video_stream", {})
        width = int(settings.get("width", 640))
        height = int(settings.get("height", 480))
        fps = max(1, int(settings.get("fps", 5)))
        quality = max(2, min(31, int(settings.get("quality", 8))))
        camera = list_cameras(self.cfg)
        if not camera:
            return []
        source = camera[0]
        size = f"{width}x{height}"
        frame_filter = f"fps={fps},scale={width}:{height}"

        if platform.system() == "Windows":
            return ["ffmpeg", "-loglevel", "error", "-f", "dshow", "-i", f"video={source['name']}",
                    "-vf", frame_filter, "-q:v", str(quality), "-f", "mjpeg", "pipe:1"]
        if platform.system() == "Darwin":
            return ["ffmpeg", "-loglevel", "error", "-f", "avfoundation", "-i", "0",
                    "-vf", frame_filter, "-q:v", str(quality), "-f", "mjpeg", "pipe:1"]
        if has_command("ffmpeg") and source.get("device"):
            return ["ffmpeg", "-loglevel", "error", "-f", "v4l2", "-video_size", size,
                    "-i", source["device"], "-vf", frame_filter, "-q:v", str(quality),
                    "-f", "mjpeg", "pipe:1"]
        return []

    def open(self, client_id: str) -> dict[str, Any]:
        """Start one MJPEG stream for a client."""
        if not self.cfg.get("video_stream", {}).get("enabled", False):
            return {"ok": False, "error": "video_stream.enabled is false"}
        command = self._command()
        if not command:
            return {"ok": False, "error": "no video capture tool found"}
        if not self.add(client_id, command):
            return {"ok": False, "error": "unable to start video stream"}
        return {"ok": True, "client_id": client_id}

    def frames(self, client_id: str) -> Iterator[bytes]:
        """Yield JPEG frames for one client and clean up afterwards."""
        process = self.get(client_id)
        if process is None or process.stdout is None:
            return
        try:
            yield from iter_jpeg_frames(process.stdout)
        finally:
            self.stop(client_id)
