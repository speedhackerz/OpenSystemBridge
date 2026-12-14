"""HTML rendering with in-place updates, collapse controls and media state."""

from __future__ import annotations

import hashlib
import html
import json
import time
from pathlib import Path
from typing import Any

from .config import ROOT
from .util import human_bytes

CSS_TEMPLATE = ROOT / "static" / "style.css"

SECTIONS = (
    ("host", "Host and network", "hostname"),
    ("wifi", "Wi-Fi", "wifi"),
    ("bluetooth", "Bluetooth", "bluetooth"),
    ("system", "Operating system", "system"),
    ("memory", "Memory", "memory"),
    ("disks", "Disks", "disk"),
    ("cpu", "CPU", "cpu"),
    ("gpu", "GPU", "gpu"),
    ("battery", "Battery", "battery"),
    ("usb", "USB devices", "usb"),
    ("pci", "PCI devices", "pci"),
    ("load", "Overall load", "load"),
    ("camera", "Camera", "camera"),
    ("microphone", "Microphone", "microphone"),
    ("audio", "Audio devices", "audio"),
    ("users", "Users", "users"),
)

STATUS_LABELS = {
    "ok": "AVAILABLE",
    "unavailable": "UNAVAILABLE",
    "error": "ERROR",
    "pending": "PENDING",
    "disabled": "DISABLED",
}

AUTO_REFRESH_JS = r"""
(function () {
  var interval = Number("__REFRESH__") || 10000;
  var hashes = __INITIAL_HASHES__;
  var timer = null;
  var busy = false;
  var clientIds = {audio: null, video: null};
  var collapsed = {};
  try { collapsed = JSON.parse(localStorage.getItem("osb-collapsed") || "{}"); } catch (e) { collapsed = {}; }

  function setConnection(online) {
    var badge = document.getElementById("connection");
    if (!badge) { return; }
    badge.textContent = online ? "LIVE" : "OFFLINE";
    badge.className = online ? "badge good" : "badge bad";
  }

  function newClient() {
    return "c" + Date.now().toString(36) + Math.random().toString(36).slice(2, 10);
  }

  function post(path, action, client) {
    var body = "action=" + encodeURIComponent(action);
    if (client) { body += "&client=" + encodeURIComponent(client); }
    return fetch(path, {
      method: "POST",
      headers: {"Content-Type": "application/x-www-form-urlencoded"},
      body: body
    }).then(function (response) {
      if (!response.ok) { throw new Error("request failed"); }
      setConnection(true);
      return response.json();
    });
  }

  function setText(id, text) {
    var node = document.getElementById(id);
    if (node && node.textContent !== text) { node.textContent = text; }
  }

  function applyCollapse(section) {
    var key = section.id;
    var button = section.querySelector(".collapse-button");
    var isCollapsed = !!collapsed[key];
    if (isCollapsed) { section.classList.add("collapsed"); }
    else { section.classList.remove("collapsed"); }
    if (button) { button.textContent = isCollapsed ? "Expand" : "Minimize"; }
  }

  document.querySelectorAll(".panel").forEach(function (section) {
    applyCollapse(section);
    var button = section.querySelector(".collapse-button");
    if (!button) { return; }
    button.addEventListener("click", function () {
      collapsed[section.id] = !collapsed[section.id];
      try { localStorage.setItem("osb-collapsed", JSON.stringify(collapsed)); } catch (e) {}
      applyCollapse(section);
    });
  });

  document.addEventListener("submit", function (event) {
    var form = event.target;
    var action = form.getAttribute && form.getAttribute("data-media-action");
    if (!action) { return; }
    event.preventDefault();
    var liveAudio = document.getElementById("live-audio");
    var videoImage = document.getElementById("video-image");
    var videoPlaceholder = document.getElementById("video-placeholder");

    if (action === "live-play") {
      clientIds.audio = newClient();
      if (liveAudio) {
        liveAudio.src = "/audio.stream?client=" + clientIds.audio;
        var played = liveAudio.play();
        if (played && played.catch) { played.catch(function () { setConnection(false); }); }
      }
      setText("live-state", "streaming");
    } else if (action === "live-stop") {
      var audioClient = clientIds.audio;
      clientIds.audio = null;
      if (liveAudio) { liveAudio.pause(); liveAudio.removeAttribute("src"); liveAudio.load(); }
      setText("live-state", "idle");
      if (audioClient) { post("/api/microphone", "stop", audioClient).catch(function () {}); }
    } else if (action === "record") {
      setText("recorder-state", "recording");
      post("/api/microphone", "record").then(poll).catch(function () {});
    } else if (action === "stop-record") {
      setText("recorder-state", "idle");
      post("/api/microphone", "stop_record").then(poll).catch(function () {});
    } else if (action === "video-play") {
      clientIds.video = newClient();
      if (videoImage) {
        videoImage.src = "/video.stream?client=" + clientIds.video;
        videoImage.hidden = false;
      }
      if (videoPlaceholder) { videoPlaceholder.hidden = true; }
      setText("video-state", "streaming");
    } else if (action === "video-stop") {
      var videoClient = clientIds.video;
      clientIds.video = null;
      if (videoImage) { videoImage.removeAttribute("src"); videoImage.hidden = true; }
      if (videoPlaceholder) { videoPlaceholder.hidden = false; }
      setText("video-state", "idle");
      if (videoClient) { post("/api/video", "stop", videoClient).catch(function () {}); }
    } else if (action === "photo") {
      post("/api/camera/photo", "photo").then(poll).catch(function () {});
    }
  });

  function apply(fragments) {
    var cards = document.getElementById("cards");
    var hash = fragments.hash || {};

    if (cards && hash.cards && hash.cards !== hashes.cards) {
      cards.innerHTML = fragments.cards;
      hashes.cards = hash.cards;
    }

    Object.keys(fragments.facts || {}).forEach(function (key) {
      var target = document.getElementById("facts-" + key);
      var newHash = (hash.facts || {})[key];
      if (target && newHash && newHash !== (hashes.facts || {})[key]) {
        target.innerHTML = fragments.facts[key];
        hashes.facts[key] = newHash;
      }
    });

    Object.keys(fragments.badges || {}).forEach(function (key) {
      var target = document.getElementById("badge-" + key);
      var newHash = (hash.badges || {})[key];
      if (target && newHash && newHash !== (hashes.badges || {})[key]) {
        target.outerHTML = fragments.badges[key];
        hashes.badges[key] = newHash;
      }
    });

    var audio = fragments.audio || {};
    var camera = fragments.camera || {};
    setText("live-state", audio.live_active ? "streaming" : "idle");
    setText("recorder-state", audio.recording ? "recording" : "idle");
    setText("video-state", camera.video_active ? "streaming" : "idle");

    var photoImage = document.getElementById("photo-image");
    var photoPlaceholder = document.getElementById("photo-placeholder");
    if (photoImage && photoPlaceholder) {
      if (camera.photo_url) {
        if (photoImage.getAttribute("src") !== camera.photo_url) { photoImage.src = camera.photo_url; }
        photoImage.hidden = false;
        photoPlaceholder.hidden = true;
      } else {
        photoImage.hidden = true;
        photoPlaceholder.hidden = false;
      }
    }

    var recorded = document.getElementById("record-audio");
    var download = document.getElementById("download-link");
    if (recorded && download) {
      if (audio.audio_url) {
        if (recorded.getAttribute("data-url") !== audio.audio_url) {
          recorded.src = audio.audio_url;
          recorded.setAttribute("data-url", audio.audio_url);
        }
        recorded.hidden = false;
        download.hidden = false;
      } else {
        recorded.pause();
        recorded.removeAttribute("src");
        recorded.setAttribute("data-url", "");
        recorded.hidden = true;
        download.hidden = true;
      }
    }
    setConnection(true);
  }

  function schedule() {
    if (timer) { clearTimeout(timer); }
    timer = setTimeout(poll, interval);
  }

  function poll() {
    if (busy || document.hidden) { schedule(); return; }
    busy = true;
    fetch("/fragments", {cache: "no-store"})
      .then(function (response) {
        if (!response.ok) { throw new Error("request failed"); }
        return response.json();
      })
      .then(apply)
      .catch(function () { setConnection(false); })
      .then(function () { busy = false; schedule(); });
  }

  schedule();
})();
"""


def esc(value: Any) -> str:
    """Escape text for HTML output."""
    return html.escape("" if value is None else str(value), quote=True)


def humanize(key: str) -> str:
    """Turn a dictionary key into a readable label."""
    return str(key).replace("_", " ").replace("-", " ").strip().capitalize()


def digest(value: str) -> str:
    """Return a short hash used by the client to detect real changes."""
    return hashlib.sha1(value.encode("utf-8")).hexdigest()[:12]


def _percent_html(value: Any) -> str:
    """Render a percentage with a slim usage bar."""
    number = float(value)
    width = max(0.0, min(100.0, number))
    return (f'<div class="metric"><span class="usage-bar"><span style="width:{width:g}%"></span></span>'
            f'<span class="metric-value">{esc(value)} %</span></div>')


def _scalar(key: str, value: Any) -> str:
    """Format one scalar value with a suitable unit."""
    if value is None:
        return '<span class="muted">unknown</span>'
    if isinstance(value, bool):
        return '<span class="good">yes</span>' if value else '<span class="bad">no</span>'
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, (int, float)):
        if str(key).endswith("_bytes") or str(key) == "total_bytes":
            return esc(human_bytes(value))
        if str(key).endswith("_percent"):
            return _percent_html(value)
        if str(key).endswith("_mib"):
            return f"{esc(value)} MiB"
        if str(key).endswith("_dbm"):
            return f"{esc(value)} dBm"
        if str(key).endswith("_hours"):
            return f"{esc(value)} h"
        if str(key).endswith("_m"):
            return f"{esc(value)} m"
    return esc(value)


def value_html(key: str, value: Any) -> str:
    """Format any value as a small HTML fragment."""
    if isinstance(value, dict):
        if not value:
            return '<span class="muted">none</span>'
        rows = "".join(f"<tr><th>{esc(humanize(item_key))}</th><td>{value_html(str(item_key), item)}</td></tr>"
                        for item_key, item in value.items())
        return f'<table class="nested"><tbody>{rows}</tbody></table>'
    if isinstance(value, list):
        if not value:
            return '<span class="muted">none</span>'
        if all(isinstance(item, dict) for item in value):
            keys: list[str] = []
            for item in value:
                for item_key in item:
                    if str(item_key) not in keys:
                        keys.append(str(item_key))
            header = "".join(f"<th>{esc(humanize(item_key))}</th>" for item_key in keys)
            rows = "".join("<tr>" + "".join(f"<td>{value_html(item_key, item.get(item_key))}</td>"
                                            for item_key in keys) + "</tr>" for item in value)
            return f'<table class="nested"><thead><tr>{header}</tr></thead><tbody>{rows}</tbody></table>'
        return "<ul>" + "".join(f"<li>{value_html(key, item)}</li>" for item in value) + "</ul>"
    return _scalar(key, value)


def _badge(status: str, badge_id: str | None = None) -> str:
    """Return a colored status badge."""
    level = "good" if status == "ok" else "bad" if status in ("unavailable", "error") else "neutral"
    identifier = f' id="{esc(badge_id)}"' if badge_id else ""
    return (f'<span class="badge {level}"{identifier}>'
            f'{esc(STATUS_LABELS.get(status, status.upper()))}</span>')


def _results(snapshot: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Map check names to their latest result."""
    return {name: snapshot.get(name, {"status": "pending", "data": {}})
            for _, _, name in SECTIONS}


def _last_updated(snapshot: dict[str, dict[str, Any]]) -> str:
    """Return the newest collector timestamp as local time."""
    latest = [item.get("ts", 0) for item in snapshot.values() if item.get("ts")]
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(max(latest))) if latest else "never"


def _status(result: dict[str, Any], cfg: dict[str, Any], name: str) -> str:
    """Return the effective status of one check."""
    enabled = bool(cfg.get("checks", {}).get(name, {}).get("enabled", True))
    return "disabled" if not enabled else str(result.get("status", "pending"))


def _facts_html(result: dict[str, Any], cfg: dict[str, Any], name: str) -> str:
    """Render only the data part of a section."""
    if not bool(cfg.get("checks", {}).get(name, {}).get("enabled", True)):
        return '<p class="muted">This check is disabled in config.toml.</p>'
    data = result.get("data", {}) or {}
    rows = "".join(f"<tr><th>{esc(humanize(str(key)))}</th><td>{value_html(str(key), item)}</td></tr>"
                   for key, item in data.items())
    body = f'<table class="facts"><tbody>{rows}</tbody></table>' if rows else '<p class="muted">No data.</p>'
    if result.get("error"):
        body += f'<p class="error">Detail: {esc(result["error"])}</p>'
    return body


def _cards_html(results: dict[str, dict[str, Any]], updated: str) -> str:
    """Render the summary cards."""
    overall = results["load"].get("data", {}).get("overall_percent")
    host = results["hostname"].get("data", {}).get("hostname", "unknown")
    operating_system = results["system"].get("data", {}).get("operating_system", "unknown")
    return (
        '<div class="cards" id="cards">'
        f'<div class="card"><span>Host</span><strong>{esc(host)}</strong></div>'
        f'<div class="card"><span>Operating system</span><strong>{esc(operating_system)}</strong></div>'
        f'<div class="card"><span>Overall usage</span><strong>{_scalar("overall_percent", overall)}</strong></div>'
        f'<div class="card"><span>Last update</span><strong>{esc(updated)}</strong></div>'
        '</div>'
    )


def _form(action: str, label: str) -> str:
    """Build one small media control form."""
    return (f'<form class="control-form" data-media-action="{action}">'
            f'<button type="submit">{esc(label)}</button></form>')


def _camera_extra(data: dict[str, Any], media: dict[str, Any]) -> str:
    """Render the photo and video boxes with controls."""
    photo_url = media.get("photo_url")
    photo = (f'<img id="photo-image" src="{esc(photo_url)}" alt="Latest camera capture"'
             + ('' if photo_url else ' hidden') + '>') if photo_url else '<img id="photo-image" alt="Latest camera capture" hidden>'
    placeholder = ('<span class="muted" id="photo-placeholder"'
                   + ('' if not photo_url else ' hidden')
                   + '>No photo captured yet.</span>')
    video_enabled = bool(data.get("video_enabled"))
    video_controls = ""
    if video_enabled:
        video_controls = ('<p>Live video: <strong id="video-state">idle</strong></p>'
                          + _form("video-play", "Video")
                          + _form("video-stop", "Stop Video"))
    else:
        video_controls = '<p class="muted">Live video is disabled in config.toml.</p>'
    return (
        '<div class="media-controls">' + _form("photo", "Take photo") + '</div>'
        '<div class="media-box">'
        + photo + placeholder + '</div>'
        '<p class="caption">Latest camera photo</p>'
        + video_controls
        + '<div class="media-box video-box"><img id="video-image" alt="Live camera video" hidden>'
        '<span class="muted" id="video-placeholder">No active video stream.</span></div>'
    )


def _microphone_extra(data: dict[str, Any], media: dict[str, Any]) -> str:
    """Render live audio and short recording controls."""
    if not data.get("stream_enabled"):
        return '<p class="muted">Audio controls are disabled in config.toml.</p>'
    recording_url = media.get("audio_url")
    recorded = (f'<audio id="record-audio" controls preload="none" src="{esc(recording_url)}" data-url="{esc(recording_url)}">'
                if recording_url else '<audio id="record-audio" controls preload="none" hidden data-url="">')
    download = (f'<a id="download-link" href="/download/audio" download="recording.wav"'
                + ('' if recording_url else ' hidden')
                + '>Download recording</a>')
    return (
        '<p>Live audio: <strong id="live-state">idle</strong></p>'
        '<audio id="live-audio" preload="none" hidden></audio>'
        + _form("live-play", "Play") + _form("live-stop", "Stop")
        + '<p>Recording: <strong id="recorder-state">idle</strong></p>'
        + _form("record", "Record") + _form("stop-record", "Stop Record")
        + '<div class="record-block">' + recorded + '</audio>' + download + '</div>'
    )


def _section_html(index: int, anchor: str, title: str, name: str,
                  result: dict[str, Any], cfg: dict[str, Any], extra: str = "") -> str:
    """Render one complete section for the initial page load."""
    status = _status(result, cfg, name)
    return (
        f'<section class="panel" id="{esc(anchor)}">'
        '<div class="panel-head"><div class="panel-title">'
        f'<span class="index">{index:02d}</span><h2>{esc(title)}</h2></div>'
        '<div class="head-actions">'
        + _badge(status, f"badge-{anchor}")
        + '<button type="button" class="collapse-button">Minimize</button>'
        '</div></div>'
        f'<div class="section-body" id="facts-{esc(anchor)}">{_facts_html(result, cfg, name)}</div>'
        f'<div class="section-extra" id="extra-{esc(anchor)}">{extra}</div>'
        '</section>'
    )


def _hash_payload(cards: str, facts: dict[str, str], badges: dict[str, str]) -> dict[str, Any]:
    """Build the hash map used for change detection in the browser."""
    return {
        "cards": digest(cards),
        "facts": {key: digest(value) for key, value in facts.items()},
        "badges": {key: digest(value) for key, value in badges.items()},
    }


def render_page(snapshot: dict[str, dict[str, Any]], cfg: dict[str, Any],
                media: dict[str, Any]) -> str:
    """Render the complete dashboard page."""
    results = _results(snapshot)
    cards = _cards_html(results, _last_updated(snapshot))

    facts: dict[str, str] = {}
    badges: dict[str, str] = {}
    sections = ""
    for index, (anchor, title, name) in enumerate(SECTIONS, start=1):
        result = results[name]
        facts[anchor] = _facts_html(result, cfg, name)
        badges[anchor] = _badge(_status(result, cfg, name), f"badge-{anchor}")
        extra = ""
        if name == "camera":
            extra = _camera_extra(result.get("data", {}) or {}, media)
        elif name == "microphone":
            extra = _microphone_extra(result.get("data", {}) or {}, media)
        sections += _section_html(index, anchor, title, name, result, cfg, extra)

    hashes = _hash_payload(cards, facts, badges)
    script = (AUTO_REFRESH_JS
              .replace("__REFRESH__", str(int(cfg["server"]["refresh_seconds"]) * 1000))
              .replace("__INITIAL_HASHES__", json.dumps(hashes)))
    nav = "".join(f'<a href="#{esc(anchor)}">{esc(title)}</a>' for anchor, title, _ in SECTIONS)
    title = esc(cfg["server"]["title"])

    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>{title}</title><link rel="stylesheet" href="/style.css"></head><body>'
        '<header class="top"><div class="brand"><span class="mark">SYSTEM BRIDGE</span>'
        f'<h1>{title}</h1><p>Live system information dashboard</p></div>'
        '<span class="badge good" id="connection">LIVE</span></header>'
        f'<nav class="nav">{nav}</nav><main>{cards}{sections}</main>'
        f'<script>{script}</script>'
        '</body></html>'
    )


def render_fragments(snapshot: dict[str, dict[str, Any]], cfg: dict[str, Any],
                     media: dict[str, Any]) -> dict[str, Any]:
    """Render only the parts that the browser may update without a reload."""
    results = _results(snapshot)
    cards = _cards_html(results, _last_updated(snapshot))
    facts: dict[str, str] = {}
    badges: dict[str, str] = {}
    for anchor, _, name in SECTIONS:
        result = results[name]
        facts[anchor] = _facts_html(result, cfg, name)
        badges[anchor] = _badge(_status(result, cfg, name), f"badge-{anchor}")
    return {
        "cards": cards,
        "facts": facts,
        "badges": badges,
        "hash": _hash_payload(cards, facts, badges),
        "camera": {
            "photo_available": bool(media.get("photo_available", False)),
            "photo_url": media.get("photo_url"),
            "video_active": bool(media.get("video_active", False)),
        },
        "audio": {
            "recording": bool(media.get("recording", False)),
            "audio_available": bool(media.get("audio_available", False)),
            "audio_url": media.get("audio_url"),
            "live_active": bool(media.get("live_active", False)),
        },
    }


def render_css(cfg: dict[str, Any]) -> str:
    """Return CSS with colors taken from config.toml."""
    template = CSS_TEMPLATE.read_text(encoding="utf-8")
    colors = cfg["colors"]
    replacements = {
        "__BACKGROUND__": colors["background"],
        "__PANEL__": colors["panel"],
        "__TEXT__": colors["text"],
        "__ACCENT__": colors["accent"],
        "__AVAILABLE__": colors["available"],
        "__UNAVAILABLE__": colors["unavailable"],
        "__BORDER__": colors["border"],
    }
    for marker, color in replacements.items():
        template = template.replace(marker, color)
    return template
