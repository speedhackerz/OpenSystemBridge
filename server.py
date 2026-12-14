#!/usr/bin/env python3
"""Entry point for collectors, media streams and the HTTP server."""

from __future__ import annotations

import signal
import sys
import threading
import time
from functools import partial

from osbridge.collectors import (
    collect_battery, collect_bluetooth, collect_cpu, collect_disk, collect_gpu,
    collect_hostname, collect_load, collect_memory, collect_pci, collect_system,
    collect_usb, collect_users, collect_wifi,
)
from osbridge.config import CHECK_NAMES, load_config
from osbridge.media import (
    LiveAudioStreamer, RecordingManager, VideoStreamer, capture_photo,
    collect_audio, collect_camera, collect_microphone,
)
from osbridge.store import Collector, Store
from osbridge.web import create_server


def log(message: str) -> None:
    """Write a rare status message to stderr."""
    sys.stderr.write(f"[{time.strftime('%H:%M:%S')}] {message}\n")
    sys.stderr.flush()


def start_collectors(cfg: dict, store: Store, recorder: RecordingManager,
                     live: LiveAudioStreamer) -> list[Collector]:
    """Start one daemon thread per enabled check."""
    plain = {
        "hostname": collect_hostname,
        "wifi": collect_wifi,
        "bluetooth": collect_bluetooth,
        "system": collect_system,
        "memory": collect_memory,
        "disk": collect_disk,
        "cpu": collect_cpu,
        "gpu": collect_gpu,
        "battery": collect_battery,
        "usb": collect_usb,
        "pci": collect_pci,
        "camera": collect_camera,
        "audio": collect_audio,
        "users": collect_users,
    }
    started: list[Collector] = []
    for name in CHECK_NAMES:
        check = cfg["checks"].get(name, {"enabled": False, "interval": 30})
        if not check.get("enabled", False):
            store.set(name, {"status": "disabled", "data": {}})
            continue
        if name == "load":
            function = partial(collect_load, cfg, store)
        elif name == "microphone":
            function = partial(collect_microphone, cfg, recorder, live)
        else:
            function = partial(plain[name], cfg)
        collector = Collector(name, int(check["interval"]), function, store)
        collector.start()
        started.append(collector)
    return started


def start_photo_timer(cfg: dict, stop: threading.Event) -> threading.Thread | None:
    """Start the optional automatic photo timer."""
    settings = cfg.get("camera_capture", {})
    if not settings.get("enabled", False):
        return None
    interval = max(1, int(settings["interval"]))

    def worker() -> None:
        while not stop.is_set():
            try:
                capture_photo(cfg)
            except Exception:
                pass
            stop.wait(interval)

    thread = threading.Thread(target=worker, name="camera-capture", daemon=True)
    thread.start()
    return thread


def start_cleanup_timer(recorder: RecordingManager, stop: threading.Event) -> threading.Thread:
    """Remove expired short recordings in the background."""
    def worker() -> None:
        while not stop.is_set():
            try:
                recorder.cleanup()
            except Exception:
                pass
            stop.wait(5)

    thread = threading.Thread(target=worker, name="media-cleanup", daemon=True)
    thread.start()
    return thread


def main(argv: list[str] | None = None) -> int:
    """Load configuration and run the server until interrupted."""
    argv = argv if argv is not None else sys.argv[1:]
    try:
        cfg = load_config(argv[0] if argv else None)
    except (OSError, ValueError, KeyError) as exc:
        log(f"configuration error: {exc}")
        return 2

    store = Store()
    recorder = RecordingManager(cfg)
    live = LiveAudioStreamer(cfg)
    video = VideoStreamer(cfg)
    stop = threading.Event()
    collectors = start_collectors(cfg, store, recorder, live)
    start_photo_timer(cfg, stop)
    start_cleanup_timer(recorder, stop)
    server = create_server(cfg, store, recorder, live, video)

    def shutdown(signum: int, frame: object) -> None:
        """Request shutdown without blocking the signal handler."""
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    host = cfg["server"]["host"]
    port = cfg["server"]["port"]
    shown_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    log(f"ready on http://{shown_host}:{port}")

    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        for collector in collectors:
            collector.stop()
        live.close_all()
        video.close_all()
        recorder.close()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
