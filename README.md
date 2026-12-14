# OpenSystemBridge

OpenSystemBridge is a small, dark-mode-only web server that shows system information in a clean HTML and CSS dashboard. The page updates only changed parts in place, so it never performs a full reload and controls keep their state. Sections can be minimized individually. It is written in Python with the standard library only.

Python: 3.11 or newer (uses `tomllib`)

## Features

The dashboard shows:

- Hostname, FQDN, IPv4 and IPv6 addresses, MAC addresses and vendor information
- Wi-Fi availability, connected SSID and nearby networks with SSID, BSSID, signal, vendor and estimated distance
- Bluetooth availability, connected devices and nearby devices with MAC, vendor, signal and estimated distance
- Operating system, distribution, release, architecture and uptime
- RAM size, used and available memory, usage percentage, swap and RAM speed when exposed by the platform
- Disk usage for mounted filesystems
- CPU model, core count, total and per-core usage
- GPU inventory and utilization when a supported tool is available
- Battery type, technology, status, full charge and current charge
- Attached USB and PCI devices
- Load averages and a combined overall usage percentage
- Camera inventory, automatic photos, a Take photo button and an MJPEG live video stream
- Microphone inventory, a live audio stream with Play and Stop, and a short recording mode with Record, Stop Record and Download
- Audio devices and currently playing media when the platform exposes it
- User name, groups, preferred shell, logged-in users and own login times

Live audio and video are sent directly from the capture process to the browser in small chunks. Recordings are temporary and deleted after a short configurable delay or immediately after download.

Every check has its own `interval` and `enabled` setting in `config.toml`.

## Start

```bash
python3 server.py
```

Optionally pass another configuration file:

```bash
python3 server.py /path/to/config.toml
```

Then open `http://127.0.0.1:8080` in a browser. The default bind address is `0.0.0.0`; change `server.host` to `127.0.0.1` if the dashboard should only be reachable locally.

Only a short startup message is written to stderr. Normal requests and media actions are not logged. External commands are started directly without a shell, so they do not appear in shell history.

## Configuration

All settings are in `config.toml`. Colors must be hex values such as `#000000`. The dashboard is dark mode only; there is no light theme.

### `[server]`

| Key | Meaning |
| --- | --- |
| `host` | Bind address, for example `127.0.0.1` or `0.0.0.0` |
| `port` | HTTP port, default `8080` |
| `title` | Page title |
| `refresh_seconds` | Interval for partial dashboard updates, in seconds |

### `[colors]`

| Key | Meaning |
| --- | --- |
| `background` | Page background |
| `panel` | Panel background, darker gray tone |
| `text` | Main text color |
| `accent` | Highlight and secondary text |
| `available` | Available / successful state |
| `unavailable` | Unavailable / error state |
| `border` | Borders |

### `[general]`

| Key | Meaning |
| --- | --- |
| `command_timeout` | Timeout for external information commands in seconds |
| `oui_lookup` | Enable optional vendor lookup for MAC addresses |
| `oui_timeout` | Timeout for vendor lookups |
| `distance_exponent` | Path-loss exponent used for distance estimation |
| `tx_power_dbm` | Reference RSSI used for distance estimation |
| `max_items` | Maximum number of list entries shown per section |

### `[checks.<name>]`

Every check uses the same two parameters:

```toml
[checks.wifi]
interval = 30
enabled = true
```

`enabled = true` means the check runs. `enabled = false` disables it. `interval` is the polling interval in seconds. Available check names are `hostname`, `wifi`, `bluetooth`, `system`, `memory`, `disk`, `cpu`, `gpu`, `battery`, `usb`, `pci`, `load`, `camera`, `microphone`, `audio` and `users`.

### `[camera_capture]`

| Key | Meaning |
| --- | --- |
| `interval` | Automatic photo interval in seconds, default `25` |
| `enabled` | Enables automatic photo capture; disable for information-only mode |
| `width`, `height` | Requested photo resolution |
| `quality` | JPEG quality |

The Take photo button works even when automatic capture is disabled. Photos are kept as a single `data/photo.jpg` file and replaced on the next capture.

### `[video_stream]`

| Key | Meaning |
| --- | --- |
| `interval` | Status polling interval in seconds |
| `enabled` | Enables the live video controls |
| `width`, `height` | Requested frame size |
| `fps` | Frames per second sent to the browser |
| `quality` | MJPEG quality; lower values mean smaller packets |

Video frames are streamed directly to the browser and are not written to disk.

### `[audio_stream]`

| Key | Meaning |
| --- | --- |
| `interval` | Status polling interval in seconds |
| `enabled` | Enables live audio, recording and the related controls |
| `sample_rate` | Audio sample rate |
| `channels` | Audio channel count |
| `retention_seconds` | Time a finished recording stays on disk; `0` removes it immediately |

Live audio is sent directly to the browser. A recording starts only after the Record button is clicked. Downloading removes the recording immediately; otherwise the cleanup timer removes it after `retention_seconds`.

## HTTP endpoints

| Path | Description |
| --- | --- |
| `/` | Dashboard page |
| `/style.css` | CSS generated from the configured colors |
| `/data.json` | Latest collector results as JSON |
| `/fragments` | HTML fragments and media state for partial updates |
| `/photo.jpg` | Latest camera photo, when available |
| `/audio.wav` | Latest temporary recording, when available |
| `/download/audio` | Download and immediately delete the recording |
| `/audio.stream` | Chunked WAV live audio stream |
| `/video.stream` | Chunked MJPEG live video stream |
| `POST /api/microphone` | Actions `play`, `stop`, `record` and `stop_record` |
| `POST /api/video` | Actions `play` and `stop` |
| `POST /api/camera/photo` | Capture one photo immediately |

## Platform notes

The application uses only Python standard library modules. Some information can only be read with operating system utilities that are already installed:

- Linux: `ip`, `nmcli`, `iwlist`, `bluetoothctl`, `lsusb`, `lspci`, `nvidia-smi`, `dmidecode`, `v4l2-ctl`, `pactl`, `arecord` and `ffmpeg` are used when present.
- Windows: PowerShell cmdlets, `getmac`, `netsh` and `ffmpeg` are used when present.
- macOS: `system_profiler`, `pmset`, `sysctl`, `airport`, `imagesnap` and `ffmpeg` are used when present.
- Android: `dumpsys` and `getprop` are used when accessible.

Missing tools never stop the server; the related section is simply marked as unavailable. Distance values are estimates based on RSSI and are not precise measurements. GPU utilization is only reported when a tool such as `nvidia-smi` exposes it. Playback titles require PulseAudio/PipeWire (`pactl`) on Linux. Camera and microphone access may require user permissions. Audio and video streams depend on a capture tool such as `ffmpeg`.

## Project structure

```text
server.py              Entry point, starts collectors and the HTTP server
config.toml            Configuration file
osbridge/config.py     Configuration loading and validation
osbridge/collectors.py System, network, hardware and user collectors
osbridge/media.py      Camera, microphone, streams and temporary recordings
osbridge/store.py      Thread-safe result storage and collector threads
osbridge/render.py     HTML rendering and CSS color injection
osbridge/web.py        HTTP request handlers
osbridge/util.py       Shared helper functions
static/style.css       Dark-mode CSS template
data/                  Runtime directory for photo.jpg and audio.wav
```
