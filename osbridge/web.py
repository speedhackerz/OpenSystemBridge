"""HTTP server for the dashboard, live streams and short recordings."""

from __future__ import annotations

import json
import re
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .media import (
    AUDIO_PATH, PHOTO_PATH, LiveAudioStreamer, RecordingManager, VideoStreamer,
    audio_url, capture_photo, delete_audio, photo_url, wav_header,
)
from .render import render_css, render_fragments, render_page
from .store import Store


class Handler(BaseHTTPRequestHandler):
    """Request handler for dashboard, assets and media controls."""

    protocol_version = "HTTP/1.1"
    server_version = "OpenSystemBridge/1.0"

    bridge_config: dict[str, Any] = {}
    bridge_store: Store | None = None
    bridge_recorder: RecordingManager | None = None
    bridge_live: LiveAudioStreamer | None = None
    bridge_video: VideoStreamer | None = None

    def log_message(self, fmt: str, *args: Any) -> None:
        """Keep normal request logging disabled."""
        return

    def _send(self, body: bytes | str, content_type: str, status: int = 200,
              headers: dict[str, str] | None = None) -> None:
        """Send one HTTP response."""
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
        """Send a JSON response."""
        self._send(json.dumps(payload), "application/json; charset=utf-8", status)

    def _send_error(self, message: str, status: int = 404) -> None:
        """Send a small plain-text error response."""
        self._send(message + "\n", "text/plain; charset=utf-8", status)

    def _serve_file(self, path: Path, content_type: str, remove_after: bool = False) -> None:
        """Serve a local file with optional byte-range support."""
        if not path.is_file():
            self._send_error("Not found", 404)
            return
        data = path.read_bytes()
        extra: dict[str, str] = {}
        status = 200
        range_match = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        if range_match:
            start = int(range_match.group(1))
            end = int(range_match.group(2)) if range_match.group(2) else len(data) - 1
            if 0 <= start <= end < len(data):
                data = data[start:end + 1]
                status = 206
                extra["Content-Range"] = f"bytes {start}-{end}/{end + 1}"
        self._send(data, content_type, status, extra)
        if remove_after:
            delete_audio()

    def _start_chunked(self, content_type: str) -> None:
        """Start an HTTP/1.1 chunked response."""
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

    def _chunk(self, data: bytes) -> bool:
        """Write one chunk and return False when the client disconnected."""
        if not data:
            return True
        try:
            self.wfile.write(f"{len(data):X}\r\n".encode("ascii") + data + b"\r\n")
            self.wfile.flush()
            return True
        except OSError:
            return False

    def _end_chunks(self) -> None:
        """Close a chunked response."""
        try:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except OSError:
            pass

    def _client_id(self, query: dict[str, list[str]]) -> str:
        """Return a client stream identifier."""
        value = query.get("client", [""])[0]
        return value if re.fullmatch(r"[A-Za-z0-9_-]{8,64}", value or "") else uuid.uuid4().hex

    def do_HEAD(self) -> None:
        """Handle HEAD like GET without a body."""
        self.do_GET()

    def do_GET(self) -> None:
        """Handle dashboard, assets, JSON state and media streams."""
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path == "/":
            snapshot = self.bridge_store.snapshot() if self.bridge_store else {}
            page = render_page(snapshot, self.bridge_config, self._media_state())
            self._send(page, "text/html; charset=utf-8")
        elif path == "/style.css":
            self._send(render_css(self.bridge_config), "text/css; charset=utf-8")
        elif path == "/data.json":
            snapshot = self.bridge_store.snapshot() if self.bridge_store else {}
            self._send(json.dumps(snapshot, indent=2, default=str), "application/json; charset=utf-8")
        elif path == "/fragments":
            snapshot = self.bridge_store.snapshot() if self.bridge_store else {}
            fragments = render_fragments(snapshot, self.bridge_config, self._media_state())
            self._send(json.dumps(fragments), "application/json; charset=utf-8")
        elif path == "/photo.jpg":
            self._serve_file(PHOTO_PATH, "image/jpeg")
        elif path == "/audio.wav":
            self._serve_file(AUDIO_PATH, "audio/wav")
        elif path == "/download/audio":
            self._serve_file(AUDIO_PATH, "audio/wav", remove_after=True)
        elif path == "/audio.stream":
            self._audio_stream(self._client_id(query))
        elif path == "/video.stream":
            self._video_stream(self._client_id(query))
        else:
            self._send_error("Not found", 404)

    def _media_state(self) -> dict[str, Any]:
        """Collect current stream and recording state for rendering."""
        recorder = self.bridge_recorder.status() if self.bridge_recorder else {}
        live = self.bridge_live.active_count() if self.bridge_live else 0
        video = self.bridge_video.active_count() if self.bridge_video else 0
        return {
            "recording": bool(recorder.get("recording", False)),
            "audio_available": audio_url() is not None,
            "audio_url": audio_url(),
            "retention_seconds": recorder.get("retention_seconds", 0),
            "live_active": live > 0,
            "video_active": video > 0,
            "photo_available": photo_url() is not None,
            "photo_url": photo_url(),
        }

    def _audio_stream(self, client_id: str) -> None:
        """Stream microphone audio directly to the browser."""
        live = self.bridge_live
        if live is None:
            self._send_error("Audio stream unavailable", 503)
            return
        result = live.open(client_id)
        if not result.get("ok"):
            self._send_json(result, 400)
            return
        settings = self.bridge_config.get("audio_stream", {})
        rate = int(settings.get("sample_rate", 16000))
        channels = int(settings.get("channels", 1))
        self._start_chunked("audio/wav")
        if not self._chunk(wav_header(rate, channels)):
            live.stop(client_id)
            return
        for chunk in live.pcm(client_id):
            if not self._chunk(chunk):
                live.stop(client_id)
                return
        self._end_chunks()

    def _video_stream(self, client_id: str) -> None:
        """Stream camera frames directly to the browser as MJPEG."""
        video = self.bridge_video
        if video is None:
            self._send_error("Video stream unavailable", 503)
            return
        result = video.open(client_id)
        if not result.get("ok"):
            self._send_json(result, 400)
            return
        self._start_chunked("multipart/x-mixed-replace; boundary=frame")
        for frame in video.frames(client_id):
            payload = (b"\r\n--frame\r\nContent-Type: image/jpeg\r\n"
                       + f"Content-Length: {len(frame)}\r\n\r\n".encode("ascii") + frame)
            if not self._chunk(payload):
                video.stop(client_id)
                return
        self._end_chunks()

    def do_POST(self) -> None:
        """Handle camera, video and microphone control actions."""
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        length = int(self.headers.get("Content-Length", "0") or 0)
        body = self.rfile.read(min(length, 8192)).decode("utf-8", "replace")
        fields = parse_qs(body, keep_blank_values=True)
        action = fields.get("action", query.get("action", [""]))[0]
        client_id = self._client_id(fields or query)

        if path == "/api/microphone":
            if action == "play":
                live = self.bridge_live
                result = live.open(client_id) if live else {"ok": False, "error": "unavailable"}
                if result.get("ok"):
                    result["client_id"] = client_id
                self._send_json(result, 200 if result.get("ok") else 400)
            elif action == "stop":
                live = self.bridge_live
                stopped = live.stop(client_id) if live else False
                self._send_json({"ok": True, "stopped": stopped})
            elif action == "record":
                recorder = self.bridge_recorder
                result = recorder.record() if recorder else {"ok": False, "error": "unavailable"}
                self._send_json(result, 200 if result.get("ok") else 400)
            elif action == "stop_record":
                recorder = self.bridge_recorder
                result = recorder.stop_record() if recorder else {"ok": False, "error": "unavailable"}
                self._send_json(result, 200 if result.get("ok") else 400)
            else:
                self._send_error("Unknown microphone action", 400)
            return

        if path == "/api/video":
            video = self.bridge_video
            if action == "play":
                result = video.open(client_id) if video else {"ok": False, "error": "unavailable"}
                if result.get("ok"):
                    result["client_id"] = client_id
                self._send_json(result, 200 if result.get("ok") else 400)
            elif action == "stop":
                stopped = video.stop(client_id) if video else False
                self._send_json({"ok": True, "stopped": stopped})
            else:
                self._send_error("Unknown video action", 400)
            return

        if path == "/api/camera/photo":
            result = capture_photo(self.bridge_config)
            self._send_json(result, 200 if result.get("ok") else 400)
            return

        self._send_error("Not found", 404)


def create_server(cfg: dict[str, Any], store: Store, recorder: RecordingManager,
                  live: LiveAudioStreamer, video: VideoStreamer) -> ThreadingHTTPServer:
    """Create a threaded HTTP server with injected dependencies."""
    handler = type("BridgeHandler", (Handler,), {
        "bridge_config": cfg,
        "bridge_store": store,
        "bridge_recorder": recorder,
        "bridge_live": live,
        "bridge_video": video,
    })
    server = ThreadingHTTPServer((cfg["server"]["host"], int(cfg["server"]["port"])), handler)
    server.daemon_threads = True
    return server
