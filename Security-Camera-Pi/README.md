# Security Camera capture daemon

Camera daemon for the Security Camera backend, designed for Raspberry Pi 5 and also supporting
OpenCV/V4L2 cameras on Linux. It watches the camera locally, uploads motion stills to
`POST /api/events`, and pushes a low-resolution live preview to `POST /api/camera/frame`. The
device never listens for inbound connections.

The daemon is deliberately stateless apart from `offline_queue/`:

```
Picamera2 or OpenCV/V4L2
  ├─ full-size BGR 1920x1080 ──> JPEG q90 ──> POST /api/events
  │                                        └─ transient failure ──> offline queue
  ├─ full-size BGR 1920x1080 ──> resize 640x360 ──> JPEG q60 ──> POST /api/camera/frame
  └─ Picamera2 lores YUV420 / OpenCV BGR ──> 640x360 grayscale ──> motion detector
```

## Requirements

- Raspberry Pi 5 with a supported Camera Module and Raspberry Pi OS 64-bit (Bookworm or newer),
  or Linux with an OpenCV-compatible camera such as `/dev/video0`.
- Python 3.11+.
- OpenCV is installed with the Python package. On x86_64 Linux, use a V4L2 camera such as
  `/dev/video0` and configure `CAMERA_BACKEND=opencv`.
- A reachable backend and a camera API key (`PiAuth__Systems__<systemId>`/`PiDevices`).
  The Compose stack publishes the backend on the edge server's LAN interface. Use the generated
  `BACKEND_URL=http://<edge-lan-ip>:8080`; the Pi and ESP32 communicate with the edge over the
  local network, not through the public Cloudflare hostname.
- No cloud SDK, face recognition or inbound listener is used.

## Install

```bash
sudo apt update
sudo apt install -y python3-picamera2 python3-opencv python3-venv libcamera-apps
git clone <repository-url>
cd Security-Camera-Pi

# --system-site-packages makes the apt-installed picamera2 module visible.
python3 -m venv --system-site-packages .venv
source .venv/bin/activate
python3 -m pip install --upgrade pip
python3 -m pip install -e .
```

For an x86_64 Linux laptop, install the package in a Python virtual environment, set
`CAMERA_BACKEND=opencv` and `CAMERA_DEVICE_INDEX=0` in `.env`, and make sure the service user can
access `/dev/video0`.

Verify the camera before starting the daemon:

```bash
libcamera-hello --timeout 5000
python3 -c 'from picamera2 import Picamera2; print(Picamera2.global_camera_info())'
```

## Configuration

Copy `.env.example` to `.env` and edit it:

| Variable | Default | Meaning |
|---|---|---|
| `BACKEND_URL` | required | Backend origin on the edge LAN, for example `http://192.168.1.10:8080`; no trailing `/api` |
| `API_KEY` | required | Camera kit key, sent as `X-Api-Key`; never logged |
| `CAMERA_BACKEND` | `auto` | `auto` prefers Picamera2 and falls back to OpenCV when Picamera2 cannot be imported; `picamera2` and `opencv` force a backend |
| `CAMERA_DEVICE_INDEX` | `0` | OpenCV device index (`0` commonly maps to `/dev/video0`) |
| `MOTION_MIN_AREA` | `1500` | Largest contour area in the internal 320x180 motion image that counts as motion |
| `COOLDOWN_SECONDS` | `8` | Motion is ignored for this long after a trigger |
| `PREVIEW_INTERVAL` | `1` | Seconds between live-preview uploads |
| `QUEUE_MAX_MB` | `500` | Maximum on-disk size of `offline_queue/`, including sidecars |

`MOTION_MIN_AREA` is field-tunable: increase it to ignore leaves/small pets, decrease it for
distant motion. The daemon uses a 1920x1080 full-resolution still and a 640x360 lores stream by
default. OpenCV captures are normalized to those same dimensions and continue through the existing
JPEG, motion, and RTSP paths.

## Camera streams and JPEG encoding

Picamera2 is configured with two streams:

| Stream | Size | Format | Used for |
|---|---|---|---|
| `main` | 1920x1080 | `RGB888` | Event stills and, downscaled, the live preview |
| `lores` | 640x360 | `YUV420` | Motion detection only |

Picamera2's `RGB888` buffers are BGR-ordered in memory, which is the channel order OpenCV expects,
so main-stream frames pass straight through to JPEG encoding. `lores` is used only for motion:
the first 360 rows of the I420 buffer are the Y/luma plane, and that 360x640 slice is passed to
the motion detector. Chroma rows are never treated as image data.

All JPEGs go through the shared `frame_to_jpeg(frame, fmt, quality, expected_size=...)` helper in
`frames.py`. It validates the declared format, dtype and exact `(width, height)`, converts I420
with `cv2.COLOR_YUV2BGR_I420`, and raises `FrameFormatError` if a planar buffer is passed as BGR.
The preview is produced by capturing `main`, validating it, resizing to 640x360, and encoding at
quality 60. This prevents a raw I420 buffer from ever being JPEG-encoded as a single-channel
image.

## Run

```bash
source .venv/bin/activate
python -m security_camera_pi
```

Useful options:

```bash
python -m security_camera_pi --env-file /etc/security-camera-pi.env --log-level INFO
python -m security_camera_pi --simulate-offline
```

`--simulate-offline` never contacts the backend. Every motion event is written to the offline
queue, so you can verify capture, sidecar generation, pruning and graceful shutdown without a
server. The preview pusher also fails silently in this mode.

Logs are one JSON object per line on stdout/stderr, suitable for journald. API keys are never
included.

## Backend contract

On motion the daemon:

1. Captures a full-resolution JPEG.
2. Generates a UUID `clientEventId` and a UTC ISO-8601 `capturedAt`.
3. Sends multipart `POST /api/events` with `image`, `clientEventId`, `capturedAt` and
   `isOfflineSync=false`, using a 5-second timeout.

A `200`/`201` means success. Network errors, timeouts, `429` and `5xx` responses are queued.
Other `4xx` responses are permanent and are logged without queueing.

The preview thread sends a raw JPEG body (`Content-Type: image/jpeg`) to
`POST /api/camera/frame`; it does not use multipart. The preview is a colour 640x360 JPEG
(q60) downscaled from the validated `main` stream. Preview failures are intentionally silent at
normal log levels.

## Offline queue

A transient failure writes two files:

```
offline_queue/20260102T030405678000Z_6f9619ff-8b86-d011-b42d-00c04fc964ff.jpg
offline_queue/20260102T030405678000Z_6f9619ff-8b86-d011-b42d-00c04fc964ff.json
```

The sidecar stores the original `clientEventId`, `capturedAt`, `isOfflineSync: true` and the JPEG
name. The filename uses a filesystem-safe compact UTC timestamp; the original timestamp is kept
verbatim in the sidecar and request.

A background thread retries the oldest event first:

- Exponential backoff starts at 1 second and is capped at 60 seconds.
- `200`/`201` deletes the JPEG and sidecar.
- `429`, `5xx`, network errors and timeouts keep the event queued.
- Other `4xx` responses move both files to `offline_queue/rejected/`.
- When `QUEUE_MAX_MB` is exceeded, the oldest non-uploading entries are deleted.

Queued events are sent with `isOfflineSync=true`, the original `clientEventId` and the original
`capturedAt`, so backend idempotency and away-mode scheduling use the real capture time.

## systemd

Install the application under `/opt/security-camera-pi`, create the virtual environment there, and
put the real configuration in `/etc/security-camera-pi.env`:

```bash
sudo mkdir -p /opt/security-camera-pi
sudo cp -r src pyproject.toml README.md systemd .env.example /opt/security-camera-pi/
sudo python3 -m venv --system-site-packages /opt/security-camera-pi/.venv
sudo /opt/security-camera-pi/.venv/bin/python -m pip install -e /opt/security-camera-pi

sudo cp /opt/security-camera-pi/.env.example /etc/security-camera-pi.env
sudoedit /etc/security-camera-pi.env

sudo cp /opt/security-camera-pi/systemd/security-camera-pi.service \
  /etc/systemd/system/security-camera-pi.service
sudo systemctl daemon-reload
sudo systemctl enable --now security-camera-pi
```

Check status and logs:

```bash
systemctl status security-camera-pi
journalctl -u security-camera-pi -f
```

The service runs as `pi:pi` with the `video` group, restarts on failure and sends `SIGTERM` on
shutdown. The daemon stops its threads, closes the camera and leaves pending queue files intact.

## Troubleshooting the RTSP feed

When the dashboard shows no camera feed, the daemon log tells you which of the three hops failed.
The Pi publishes H.264 with ffmpeg into MediaMTX (`rtsp://<RTSP_USER>:<API_KEY>@<RTSP_HOST>:
<RTSP_PORT>/<SYSTEM_ID>`), and the browser reads it back through the dashboard's WebRTC player.

**`rtsp_publisher_pipe_closed` / `rtsp_publisher_exited`** — ffmpeg died, so the next frame write
hit a closed pipe. Since this version the log line also carries `ffmpeg_stderr` (a redacted tail of
ffmpeg's own output) and a `hint` naming the cause:

| `hint` / `ffmpeg_stderr` | Fix |
|---|---|
| `MediaMTX rejected the publish (401)` | `API_KEY` in `pi.env` is not the backend's key for this `SYSTEM_ID`. Re-run `scripts/init_env.py` (it keeps them in sync) and re-push with `--push-pi`. |
| `MediaMTX is not reachable at RTSP_HOST:RTSP_PORT` | Wrong `RTSP_HOST` (the Docker host's LAN address, not `localhost` from the Pi), or port 8554 not reachable. `nc -vz <host> 8554` from the Pi. |
| `ffmpeg cannot use the configured encoder` | `STREAM_FFMPEG_ENCODER` is missing from this ffmpeg build; it now falls back to `libx264` automatically. |
| `ffmpeg exited without a message` | Reproduce by hand with the same `STREAM_*`/`RTSP_*` values, `loglevel error` replaced with `-loglevel verbose`. |

**`ffmpeg_encoder_unavailable`** — informational: the configured encoder is absent, so software
`libx264` is used (higher CPU, still fine at 720p15 on a Pi 5). Check what your build offers with
`ffmpeg -hide_banner -encoders | grep h264`.

**ffmpeg is running but the dashboard stays black** — the publish side works, so check that the
site's `sys-XXX-cam.<domain>` hostname reaches MediaMTX over Cloudflare Tunnel and that the
read token matches the tenant. WHEP signaling uses HTTPS; UDP ICE is not carried through the
tunnel, so WebRTC may fall back to the authenticated MJPEG endpoint when NAT/firewall traversal
fails.

## Tests

The queue suite uses a local mock HTTP server and does not need a camera:

```bash
source .venv/bin/activate
python -m pip install -e '.[test]'
python -m pytest
```

Covered cases include JPEG/sidecar creation, 200/201 deletion, 5xx and 429 retries, permanent 4xx
rejection, oldest-first ordering, size-limit eviction, backoff caps and the real background retry
thread. Frame tests cover I420 and BGR/RGB888 encoding with known red/blue colours, exact decoded
dimensions, rejection of planar I420 passed as BGR, Y-plane-only motion extraction, and the
camera preview/still/motion paths.
