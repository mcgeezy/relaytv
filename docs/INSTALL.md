# Install

Use [Quick Start](#quick-start) for a new installation or
[Updating RelayTV](#updating-relaytv) for an existing one. For a custom
setup, see the [operator guide](#operator-guide).

## Supported Hosts and Prerequisites

Published RelayTV images support native 64-bit Linux on `amd64`/`x86_64` and
`arm64`/`aarch64`. This includes 64-bit Raspberry Pi OS, Debian, Ubuntu,
Fedora, RHEL, and CentOS hosts. The television runtime depends on native host
networking plus direct display, audio, and device access, so WSL and Docker
Desktop on macOS or Windows are not supported install targets.

RelayTV requires [Docker Engine](https://docs.docker.com/engine/install/) and
the [Docker Compose v2 plugin](https://docs.docker.com/compose/install/linux/).
When Docker is absent, the interactive bootstrap offers to install it from
Docker's official package repository on the distributions above. The
installer downloads Docker's official installation script to a temporary file
before running it with administrator access; it does not pipe the script
directly into a shell.

Use `--install-docker` to approve dependency installation up front,
`--no-install-docker` to require an existing Docker installation, or `--yes`
for a fully non-interactive install. RelayTV does not add users to the
`docker` group because [that group grants root-level
privileges](https://docs.docker.com/engine/install/linux-postinstall/). If the
current account cannot access Docker, bootstrap commands use `sudo` for that
installation and print matching operator commands at completion.

## Quick Start

Run these commands on the Linux host connected to your TV.

```bash
mkdir -p ~/relaytv
cd ~/relaytv
curl -fsSL https://raw.githubusercontent.com/mcgeezy/relaytv/main/install.sh | bash
```

Confirm the installation directory and follow the prompts. The installer
detects the display, offers HDMI-CEC when available, starts RelayTV and
checks `/health`.

Scan the QR code on the TV or open `http://YOUR_RELAYTV_HOST:8787/ui` from
a browser on the same network. Replace `YOUR_RELAYTV_HOST` with the host's
name or IP address.

## Updating RelayTV

Run the current installer on the TV host. If you customized your setup,
check the [operator guide](#operator-guide) before updating.

```bash
curl -fsSL https://raw.githubusercontent.com/mcgeezy/relaytv/main/install.sh | bash -s -- --update
```

The installer preserves your settings, `.env` secrets and `./data`. It
downloads the image before restarting RelayTV. If the startup health check
fails, the installer restores the previous configuration and image.

## Operator guide

- Check [display modes](#mode-defaults) for automatic selection, overrides
  and upgrades from older versions.
- Use [installer options](#installer-options) for a custom directory or
  unattended install.
- Review [update options](#update-options) or [pin a version and roll back](#version-pinning-and-rollback).
- Build from a [source checkout](#source-checkout-install-and-update).

### Installer options

```bash
# Install into a specific directory
curl -fsSL https://raw.githubusercontent.com/mcgeezy/relaytv/main/install.sh | bash -s -- --dir /opt/relaytv

# Non-interactive install; installs Docker if needed and skips optional CEC
mkdir -p ~/relaytv && cd ~/relaytv && curl -fsSL https://raw.githubusercontent.com/mcgeezy/relaytv/main/install.sh | bash -s -- --yes

# Approve Docker installation if it is missing
mkdir -p ~/relaytv && cd ~/relaytv && curl -fsSL https://raw.githubusercontent.com/mcgeezy/relaytv/main/install.sh | bash -s -- --install-docker

# Require Docker Engine and Compose v2 to be installed already
mkdir -p ~/relaytv && cd ~/relaytv && curl -fsSL https://raw.githubusercontent.com/mcgeezy/relaytv/main/install.sh | bash -s -- --no-install-docker

# Force optional CEC passthrough when /dev/cec* exists
mkdir -p ~/relaytv && cd ~/relaytv && curl -fsSL https://raw.githubusercontent.com/mcgeezy/relaytv/main/install.sh | bash -s -- --enable-cec

# Refuse to overwrite source checkouts by default; force only when intentional
curl -fsSL https://raw.githubusercontent.com/mcgeezy/relaytv/main/install.sh | bash -s -- --dir /opt/relaytv --force
```

### Update options

After the first upgrade, you can also run the refreshed local copy with
`./install.sh --update`. From outside the install directory, `--update`
locates the deployment using the `relaytv` container's Compose working
directory or `~/relaytv`. It fails if no installation exists. To target a
specific installation, add `--dir /path/to/relaytv`. Without `--update`,
an interactive installer offers to update a detected installation.

During an update, the installer performs the following steps.

- Refreshes `docker-compose.yml`, `install.sh`, `scripts/install.sh`,
  `scripts/doctor.sh`, and `scripts/host-ops.sh`
- Regenerates installer-owned `.env` keys and `docker-compose.override.yml`
  while preserving operator secrets (`RELAYTV_API_TOKEN`, service credentials),
  port and playback overrides, `./data`, `./bin` and saved HDMI-CEC settings
- Applies the [display detection and upgrade rules](#mode-defaults)
- Pulls the configured image before recreating the container so playback stays
  up while downloading
- Verifies `/health` after restart and automatically restores the previous
  configuration files and container image if health verification fails
- Keeps the previous RelayTV image on disk by default for manual rollback.
  Add `--prune` to remove the superseded image once `/health` passes.

### Version pinning and rollback

```bash
# Pin or roll back to a specific immutable release tag
mkdir -p ~/relaytv && cd ~/relaytv && curl -fsSL https://raw.githubusercontent.com/mcgeezy/relaytv/main/install.sh | bash -s -- --branch vX.Y.Z

# Unpin a saved tag back to ghcr.io/mcgeezy/relaytv:latest and prune the replaced image
mkdir -p ~/relaytv && cd ~/relaytv && curl -fsSL https://raw.githubusercontent.com/mcgeezy/relaytv/main/install.sh | bash -s -- --branch main --prune
```

## Source Checkout Install and Update

For local development or custom image builds from a Git checkout instead of
pulled release images:

```bash
cd /path/to/relaytv
./scripts/install.sh
docker compose up -d --build
./scripts/doctor.sh
```

To update a source checkout after pulling new commits:

```bash
cd /path/to/relaytv
git pull --ff-only
./scripts/install.sh
docker compose up -d --build
```

## What The Installer Does

`scripts/install.sh`:

- detects the active desktop (`wayland` or `x11`) or a connected console
  display (`drm-qt`). See [DRM/KMS](#drmkms) for upgrades and rollback.
- atomically refreshes installer-owned `.env` keys while preserving
  operator-owned values such as `RELAYTV_API_TOKEN` and `RELAYTV_PORT`
- restricts `.env` permissions to the target user (`0600`)
- emits Docker build bundle flags only when an optional runtime path needs them
- generates host integration overrides only for existing system paths and
  devices, including desktop sockets, NVIDIA CDI or Container Toolkit GPU
  passthrough, Raspberry Pi V4L2 devices, and optional HDMI-CEC passthrough
- refuses to overwrite an unmarked, user-managed `docker-compose.override.yml`
- disables container SELinux labeling in the generated override on enforcing
  SELinux hosts, avoiding relabeling of shared system paths
- records host identity (`PUID`, `PGID`, render group gid, and device group ids)
- selects a runtime profile (`native-qt` by default)
- leaves `MPV_AUDIO_DEVICE` blank by default (while preserving any saved override)
  so runtime auto-detect chooses the active audio output

Root `install.sh`:

- serves as both the one-line bootstrap installer and in-place updater
- validates native Linux and the published image architecture before download
- offers to install Docker Engine and Compose v2 when missing, then validates
  daemon and socket access
- detects an existing RelayTV deployment automatically when re-run in the
  install directory, invoked via the saved `install.sh`, or run interactively /
  with `--update` (discovering the active `relaytv` container's Compose working
  directory or `~/relaytv`); prompts before fresh installs into the current
  directory
- writes a release-only `docker-compose.yml` (with no source build dependency)
  and saves `install.sh`, `scripts/install.sh`, `scripts/doctor.sh`, and
  `scripts/host-ops.sh` into the deployment directory
- runs `scripts/install.sh` to generate `.env` and `docker-compose.override.yml`,
  preserving saved CEC and image pin choices on updates unless overridden
- backs up managed configuration/script files and records the running image
  before an update, rolling back both files and container image automatically if
  configuration, pull, startup, or `/health` verification fails
- pulls and starts the configured published image by default, optionally pruning
  the superseded image after `/health` passes when `--prune` is supplied

Published-image defaults:

- the bootstrap installer writes a release-only `docker-compose.yml` that uses the published image
- source checkouts use the repo `docker-compose.yml` and should start with `docker compose up -d --build`
- default image ref is `ghcr.io/mcgeezy/relaytv:latest`
- re-run `install.sh` (or `./install.sh --update`) to refresh compose files, helper scripts, host overrides, and the container image together; `docker compose pull && docker compose up -d` refreshes only the image

Published image:

- `ghcr.io/mcgeezy/relaytv:latest` is the default public image tag offered by the installer.
- Immutable release tags are also published by the release workflow; see
  [RELEASE.md](RELEASE.md) for tag shapes and image traceability.
- Use `main` for published-image installs; use a source checkout plus `docker compose up -d --build` for local development or testing.
- Local developers can still use build-time bundle flags with `docker compose up -d --build` when testing optional runtime paths.

## Network Trust Model

RelayTV is designed for a trusted local network. The HTTP API can start
playback, mutate the queue, upload media, change settings, send TV
notifications, and interact with Jellyfin. Do not expose the service directly
to the public internet.

If remote access is needed, put RelayTV behind a VPN, trusted reverse proxy, or
Home Assistant access layer that provides authentication and transport
security.

Optionally, set `RELAYTV_API_TOKEN` in the `.env` in your RelayTV directory to require
`Authorization: Bearer <token>` on all write requests (playback control,
queue/settings changes, uploads, Jellyfin commands). Reads — `/health`,
`/status`, the web UI, and static assets — stay open, and the web UI prompts
for the token on first use. Leave it unset (the default) for the fully open
trusted-LAN behavior. See `API.md` ("Optional API token") for details and
reverse-proxy examples.

### Reverse proxies and realtime updates

The browser UI and companion clients prefer RelayTV's read-only WebSocket
state channel and automatically fall back to Server-Sent Events and then HTTP
polling when the network path cannot sustain it. A reverse proxy should forward
the public `Host` and `X-Forwarded-Proto`, permit HTTP/1.1 WebSocket Upgrade and
Connection headers, disable buffering for the SSE fallback, and use a long
read timeout. The forwarded public scheme is required for same-origin browser
validation when TLS terminates at the proxy.

Use the complete nginx and Caddy examples in [API.md](API.md#network-trust-model).
RelayTV's stock Uvicorn process trusts forwarded headers from loopback. If a
proxy connects from another address, scope Uvicorn's
`--forwarded-allow-ips` setting to that proxy rather than trusting arbitrary
clients.

## Docker Build Bundles

The default container build is now lean and native-Qt-first. Optional feature bundles are build-time opt-ins exposed through `docker-compose.yml` args and `.env`:

- `RELAYTV_INSTALL_X11_OVERLAY=1`: include GTK/WebKit packages for the legacy X11 overlay fallback
- `RELAYTV_INSTALL_HEADLESS=1`: include `Xvfb` and `x11vnc` for headless remote mode
- `RELAYTV_INSTALL_DENO=1`: include deno, yt-dlp's default-enabled JavaScript
  challenge runtime (pinned static binary, sha256-verified; amd64/arm64 only)
  - default is `1`; deno sandboxes the remote challenge code and needs no
    per-invocation flags, so it also covers mpv's own ytdl hook
- `RELAYTV_INSTALL_NODE=1`: optional opt-in to install Debian's `nodejs` package
  - default is `0` (Deno is primary; yt-dlp requires Node >= 22 and rejects Debian 13's Node 20)
- `RELAYTV_INSTALL_IDLE_BROWSER=1`: include Chromium for the optional browser-backed idle dashboard
- `RELAYTV_INSTALL_OPS_TOOLS=1`: include extra debug/ops tools (`mesa-utils`, `procps`, `socat`)
- `RELAYTV_INSTALL_CJK_FONTS=1`: include `fonts-noto-cjk` for full multi-weight Noto Japanese, Chinese, and Korean typography (default `0`; `fonts-noto-core`, `fonts-noto-color-emoji`, and the compact pan-CJK `fonts-droid-fallback` are included in the default image, and custom or CJK fonts can also be placed in `./data/fonts` without rebuilding)

`scripts/install.sh` auto-emits `RELAYTV_INSTALL_HEADLESS=1` when headless remote display is enabled on a source checkout, and `RELAYTV_INSTALL_X11_OVERLAY=1` when `RELAYTV_X11_OVERLAY=1` is explicitly enabled.

## Runtime Profiles

Default desktop product profile:

- `native-qt`

Selection options:

- `--runtime-profile native-qt|auto`
- shortcut: `--native-qt`

Examples:

```bash
# default product install path
./scripts/install.sh

# force native Qt explicitly
./scripts/install.sh --mode wayland --native-qt

# deploy a known-good immutable release image (published-image install)
./install.sh --branch vX.Y.Z --mode wayland --native-qt

# deploy a known-good immutable release image (source checkout)
RELAYTV_IMAGE_REF=ghcr.io/mcgeezy/relaytv:vX.Y.Z \
  ./scripts/install.sh --mode wayland --native-qt
docker compose pull relaytv
docker compose up -d relaytv
```

You can also set the default profile with env:

```bash
RELAYTV_INSTALL_RUNTIME_PROFILE=native-qt ./scripts/install.sh --mode wayland
```

## Mode Defaults

On a new installation, the installer prefers an active Wayland or X11
desktop. Without an active
desktop, a compatible DRM/KMS console with a connected display uses Qt
EGLFS (`drm-qt`). See [DRM/KMS](#drmkms) for output requirements and
upgrade behavior. Use `--mode drm` for [classic mpv](#classic-drm-playback)
or `--mode headless` for [hosts without a display](#headless).

Updates keep a saved headless installation or an explicit console choice.
If no desktop is active, the installer can reuse a saved desktop session
type. Use `--mode auto` to repeat detection.

### Wayland

- preferred on modern Linux desktops
- installer writes Wayland runtime values automatically
- native Qt is the default product path

### X11

- supported native Qt desktop path
- use when the host session is X11 or when that environment is operationally simpler

To override detection on an X11 host, run the installer with `--mode x11`.

```bash
mkdir -p ~/relaytv && cd ~/relaytv && curl -fsSL https://raw.githubusercontent.com/mcgeezy/relaytv/main/install.sh | bash -s -- --mode x11
```

### DRM/KMS

On a fresh install with a supported display, a compatible image and no active
desktop session, RelayTV selects `drm-qt`. The installer sets `RELAYTV_MODE=drm-qt`,
`RELAYTV_VIDEO_MODE=drm`, `RELAYTV_PLAYER_BACKEND=qt` and the detected
`RELAYTV_DRM_CONNECTOR`. Qt needs exclusive access to the DRM device.

Starting in v0.16.0, a normal update switches supported classic DRM consoles
to `drm-qt`. Earlier installers recorded the same mode for automatic and
manual DRM installs. To keep standalone mpv, run this command once, even
if you selected classic DRM manually before v0.16. The installer remembers
the choice on subsequent updates.

```bash
curl -fsSL https://raw.githubusercontent.com/mcgeezy/relaytv/main/install.sh | bash -s -- --update --mode drm
```

Use the current installer for the first upgrade from a release before
v0.16. An older copy of `install.sh` can skip the libmpv compatibility
check. Avoid `--no-pull` if the cached image predates DRM-Qt.

The installer keeps a connected TV on its current output and remembers
the saved connector if you update over SSH with the TV off. An active
Wayland or X11 session still takes priority during automatic detection.
Use `--mode auto` to clear the classic preference and repeat detection,
or `--mode drm-qt` to select Qt directly with the TV connected.

Automatic selection uses classic DRM when the selected output is one Qt
cannot use, such as DPI or Composite. This includes a saved output that is
currently disconnected and, when the host has Python 3 and can read the
settings file under `data/`, the output chosen in Settings. Classic DRM also handles
two connected outputs on one card that Qt cannot tell apart, such as
`DVI-D-1` and `DVI-I-1`. These automatic choices apply only to the current
install or update. A later update can select `drm-qt`, or return an
automatically selected `drm-qt` install to classic DRM. Updates keep
`--mode drm-qt` and any output controlled by a `QT_QPA_EGLFS_KMS_CONFIG`
entry in `.env`.

Official images pinned below v0.16 also use classic DRM, whether the install
is new, redetected or previously ran `drm-qt`. The installer respects an
explicit `--mode drm-qt`. Before starting DRM-Qt, the bootstrap installer
checks the selected image for the bundled libmpv library. If the check fails during an update, it restores the previous
configuration and leaves the running container alone. Pull a compatible
image or pass `--mode drm`. With `--no-start`, the check runs the next time
the bootstrap installer starts RelayTV.

Classic DRM obeys the saved `video_mode`, which `drm-qt` ignores. If an
install moving from `drm-qt` to classic DRM still has `video_mode` set to
`x11`, the installer stops without changing the configuration. Stop RelayTV,
set `video_mode` to `drm` in `data/settings.json`, then rerun the installer.

To return to an older release, run the
[current bootstrap installer](#updating-relaytv) with `--branch v0.15.0`.
It converts a `drm-qt` configuration to classic DRM for the older script and
restores the v0.16 files if the downgrade fails. This works with the TV off
for v0.13.2 and later. Turn the TV on before installing an older tag.

Qt EGLFS owns one fullscreen window. It embeds libmpv and the browser
dashboard, so the idle clock, weather, QR and web notifications work without
X11 or Wayland. The shell keeps the display between videos. Disabling the
dashboard blanks the idle screen and leaves notifications available until
you disable those separately.

- Use the image built with this feature. Mounting only the app onto an older
  image omits the required private libmpv build.
- Set `drm_connector` to a connected output, such as `HDMI-A-1` or `DP-2`.
  Raspberry Pi defaults to 1920×1080 when advertised, allowing a UHD TV to
  upscale. Other displays use their preferred mode. An explicit `drm_mode`
  such as `preferred`, `highest` or `1920x1080@60` overrides the default.
  Numeric mpv mode indices select the preferred mode in Qt.
- Output changes take effect on the next play or when applying settings
  immediately during playback. An operator-provided
  `QT_QPA_EGLFS_KMS_CONFIG` file takes precedence over generated settings.
- When a mouse or touchpad is connected, the installer maps udev-identified
  pointer devices (via stable `/dev/input/by-id` links, falling back to
  `/dev/input/by-path`, excluding keyboard-capable nodes) and adds the host
  `input` group so pointer motion reveals the red × and playback bar. Rerun
  the installer after attaching, unplugging or swapping a pointer device so
  the generated device mappings stay valid.

See [Qt on DRM checks](NATIVE_RUNTIME_OPERATIONS.md#qt-on-drm-checks).

### Classic DRM playback

Use `./scripts/install.sh --mode drm` for standalone mpv playback. This
sets `RELAYTV_MODE=drm` and `RELAYTV_PLAYER_BACKEND=mpv`.

RelayTV loads its Lua notification script in mpv automatically in classic mode.
The published image includes mpv with Lua support and FFmpeg for artwork.
No desktop session or extra service is required. To receive notifications
between videos, keep the idle dashboard, idle notifications and splash
enabled. When the splash is off, notifications resume with the next video.
See [DRM/KMS notifications](API.md#drmkms-notifications) for a test request
and supported artwork.

### Headless

Headless is explicit only. Auto mode does not silently choose it.

Enable it with:

```bash
./scripts/install.sh --mode headless
```

or:

```bash
RELAYTV_INSTALL_MODE=headless ./scripts/install.sh
```

Source builds (`docker compose up -d --build`) enable an in-container virtual X server plus VNC (`RELAYTV_HEADLESS_REMOTE_ENABLED=1`, `RELAYTV_INSTALL_HEADLESS=1`). Published release images omit `Xvfb` and `x11vnc` (`RELAYTV_INSTALL_HEADLESS=0`), so release-only installs default to API-only headless mode (`RELAYTV_HEADLESS_REMOTE_ENABLED=0`).

Rerunning the installer in a physical-display mode after headless mode disables
the saved headless remote service. To keep remote helpers enabled during that
switch, explicitly pass `RELAYTV_HEADLESS_REMOTE_ENABLED=1` in the environment.
With image-only Compose installations, saved remote settings are retained for
custom images and untagged digest references, whose Xvfb support the installer
cannot infer. Official published tags (`latest`, `main`, `vX.Y.Z`, `X.Y.Z`, and
`X.Y`) default to API-only mode; custom images still require an explicit
initial remote setting.

## Idle dashboard

- On Raspberry Pi desktops the Qt shell normally uses a separate mpv process. The `drm-qt` mode embeds libmpv on both Pi and x86 hosts.
- Raspberry Pi class hosts default to the browser-backed idle screen through the Qt web overlay.
- The older native Qt idle layer (`RELAYTV_QT_NATIVE_IDLE=1`) and native Qt toast delivery (`RELAYTV_QT_NATIVE_TOASTS=1`) are deprecated compatibility overrides.
- Cursor handling defaults to `RELAYTV_QT_CURSOR_MODE=autohide` (`RELAYTV_QT_CURSOR_AUTOHIDE_MS=3000`): the cursor stays hidden at idle and during playback, reveals on mouse movement alongside the top-right red × (and the bottom playback bar during video), and hides again after inactivity. Set `RELAYTV_QT_CURSOR_MODE=hidden` to restore persistent cursor hiding and disable both on-screen mouse controls.

## Runtime Detection

Default behavior is clean autodetect and ignores ambient shell vars such as `DISPLAY` or `XDG_SESSION_TYPE`.

If you explicitly want to inherit the current shell environment:

```bash
./scripts/install.sh --use-shell-env
```

## Raspberry Pi Notes

On Raspberry Pi hosts, the installer generates `docker-compose.override.yml`
for available V4L2 devices and `/dev/dma_heap`. It looks up `rpi-hevc-dec`
in sysfs and maps its video node and matching media controller. Device numbers
vary, and `/dev/media0` can belong to the camera ISP. The legacy
`/dev/video19` and `/dev/media0` mapping is a fallback when no V4L2 topology
is visible and `/dev/video19` exists. Rerun the installer if the devices
change or an older install mapped the wrong controller.

The normal startup command stays the same.

```bash
docker compose pull && docker compose up -d
```

Overrides:

- `RELAYTV_PI_VIDEO_DEVICES_ENABLED=1` force on
- `RELAYTV_PI_VIDEO_DEVICES_ENABLED=0` force off

The installer distinguishes Pi generations from the model name, ignoring the
board revision suffix. Pi 3/4-class and unidentified Pi hosts default to the
fast mpv profile, a 1080p quality/display cap, and the conservative YouTube
format policy. Pi 5 defaults to the fast profile and 1080p quality cap while
leaving the display cap unset and disabling the conservative format policy.
The runtime permits AV1 on 64-bit Pi 5 when mpv reports an AV1 decoder;
`RELAYTV_VIDEO_PROFILE_ALLOW_AV1` remains an explicit override.

Pi 4 Auto prefers HD at up to 1080p30 and favors H.264. If Twitch or YouTube
offers 720p60 and 480p30 but no HD at 30 fps, Auto prefers 720p60. A source
that offers only H.264 at 1080p60 can still play as a last resort. The
[Pi 4 playback guide](IPTV_OPERATIONS.md#raspberry-pi-4-playback) explains
why a 60 fps source may display at 30 fps.

Auto can pair separate video and audio streams, even with
`RELAYTV_ARM_ENFORCE_SAFE_YTDL_FORMAT=1`. Lower quality and display caps
still apply. Formats with incomplete metadata can be selected if no known
compatible format is available. If every format exceeds the limits, Auto
reports the selection failure. Manual selectors and provider-specific
format overrides let operators choose other formats. Keep
`RELAYTV_ARM_FAST_PROFILE=1` for bilinear scaling of lower-resolution video
on the Pi 4’s 1080p display.

On 64-bit Pi 4, the image includes Raspberry Pi OS FFmpeg libraries for the
V4L2 Request API. When the `rpi-hevc-dec` device is available, the container
tests HEVC Main and Main 10 with short local clips at startup. Both must decode
in hardware before RelayTV uses the Pi libraries. If a test fails or times out,
the player keeps Debian FFmpeg. The host packages stay unchanged. Keep mpv's
default `auto-safe` setting for normal use. Setting `RELAYTV_MPV_HWDEC=no` in
the container environment disables the probe and hardware decoding.

Check `video_profile.pi_hevc_verified` in `GET /runtime/capabilities` after
startup. When true, Jellyfin Auto can direct-play SDR HEVC Main (8-bit) and
Main 10 (10-bit) up to 1920×1080, 30 fps and 25 Mbps. This exception requires
stream metadata and respects the display cap and subtitle burn-in rules.
For incompatible streams, Jellyfin Auto requests an H.264 transcode up to
1080p30 on both primary and additional servers. Lower display or manual
quality limits still apply. Explicit direct playback bypasses this decision.
Check `hwdec_current` during playback for the decoder actually in use.
Pi 5 and other ARM64 machines retain their existing playback policies.

Set `RELAYTV_PI_GENERATION=3|4|5` to override model detection. For this setting
and `RELAYTV_ARM_FAST_PROFILE`, `RELAYTV_ARM_ENFORCE_SAFE_YTDL_FORMAT`,
`RELAYTV_ARM_DEFAULT_QUALITY`, and `RELAYTV_DISPLAY_CAP_HEIGHT`, precedence is:
explicit installer shell environment, existing `.env` value, detected default.
Existing values are preserved on subsequent installer runs, including on
non-Pi hosts. Remove a saved setting to adopt its detected default again.
An empty generation setting means autodetect; other invalid generation values
stop installation before rewriting `.env`.

Raspberry Pi Wayland installs use an Xwayland/xcb Qt bridge by default because
native Wayland Qt can produce black video on Pi graphics stacks. When the
target user's `.Xauthority` file exists, the installer mounts it into the
container and writes `XAUTHORITY=/tmp/.Xauthority` so the bridge can connect to
the host display.

If a host specifically works better with native Qt Wayland, opt into it
explicitly:

```bash
QT_QPA_PLATFORM=wayland ./scripts/install.sh --use-shell-env
```

If `~/.Xauthority` is deleted after install, container recreation fails with
`bind source path does not exist`. Rerun the installer to regenerate the
override without the stale mount.

## Desktop GPU decoding

The installer maps devices and groups into the container. It leaves host
drivers and Docker configuration under your control.

| GPU | Host requirements | Decoder tested in the amd64 image |
| --- | --- | --- |
| Intel | Working i915 or xe driver and a render node under `/dev/dri` | VA-API with the image's Intel drivers |
| AMD | Working amdgpu driver and a render node under `/dev/dri` | VA-API with Mesa |
| NVIDIA | Working `nvidia-smi` and Docker GPU passthrough as described below | NVDEC |

At startup, RelayTV plays tiny local H.264, HEVC Main, HEVC Main 10, VP9
and AV1 samples through mpv without opening a window, playing audio or
contacting a media server. A successful check confirms hardware decoding
for that sample. Higher resolutions, frame rates and other profiles may
still require software decoding. Results are cached in the state directory.
Restart after changing drivers. A different GPU, driver or image invalidates
the previous result. Rerun the installer if device mappings changed.

With a detected 4K display, Auto can select 4K web video on desktop.
If a stream stays at 1080p, check the quality cap, the detected display
height and any `YTDLP_FORMAT_<PROVIDER>` override. A nonempty provider
selector takes precedence over Auto and the global manual selector.
On Pi 5 and other ARM64 hosts, Auto defaults to a 1080p ceiling even on
a 4K display. Set a higher quality cap explicitly if the device supports it.

When at least one sample passes, RelayTV prefers the detected decoder and
keeps mpv's software fallback. For streams above 1080p, Jellyfin Auto can
request transcoding for a codec that failed verification. Automatic YouTube
selection prefers other high-resolution formats when VP9 or AV1 fails.
Manual format and playback choices still take precedence. Setting
`RELAYTV_MPV_HWDEC` or supplying mpv decoder options bypasses automatic
selection. Use `RELAYTV_MPV_HWDEC=no` to force software decoding.

Check the hardware diagnostics in Settings or run `./scripts/doctor.sh`.
Compare the verified codecs with the active decoder during playback. If
verification fails, check render group permissions and the container's
`vainfo` output for Intel or AMD. For NVIDIA, check that the container can
access the GPU and the driver video libraries.

## Verify Generated Runtime Env

```bash
grep -nE 'RELAYTV_IMAGE_REF|RELAYTV_MODE|RELAYTV_VIDEO_MODE|RELAYTV_DRM_CONNECTOR|RELAYTV_PLAYER_BACKEND|XDG_SESSION_TYPE|QT_QPA_PLATFORM|WAYLAND_DISPLAY|RELAYTV_QT_RUNTIME_MODE|RELAYTV_QT_SHELL_MPV_ARGS|RELAYTV_QT_SHELL_MODULE|RELAYTV_HEADLESS_REMOTE_|RELAYTV_HEADLESS_VNC_' .env
```

## Pulled Image Runtime Contract

Published images still require the same Linux media-host integration as local builds:

- `/dev/dri` passthrough for GPU acceleration and `/dev/snd` passthrough for
  audio. Both live in the generated `docker-compose.override.yml`, written by
  `scripts/install.sh` from the devices the host actually exposes — the base
  compose files map no devices, so hosts without KMS or audio hardware can
  still start the container. Re-run `scripts/install.sh` after hardware or
  kernel changes to refresh the override.
- NVIDIA decode acceleration requires host NVIDIA drivers plus either NVIDIA
  Container Device Interface (CDI) support (`nvidia.com/gpu` advertised in
  `docker info` or `/etc/cdi` / `/var/run/cdi`) or Docker NVIDIA Container
  Toolkit (`nvidia` runtime). When an NVIDIA device and either runtime mechanism
  are detected, `scripts/install.sh` writes a generated compose override (using
  a CDI GPU reservation when available, or `gpus: all` otherwise) along with
  NVIDIA driver capabilities (`compute,video,graphics,utility`). Override
  auto-detection if needed with `RELAYTV_NVIDIA_CDI=0|1` or
  `RELAYTV_NVIDIA_DOCKER_TOOLKIT=0|1`.
- host display/session env such as `DISPLAY`, `XDG_SESSION_TYPE`, `WAYLAND_DISPLAY`, and `XDG_RUNTIME_DIR`
- host networking
- the stable `/run/user` parent and X11 socket directory for desktop session
  access; RelayTV selects the current session credential inside the container

All optional host bind mounts use Compose long syntax with
`create_host_path: false`. Missing host paths are omitted, so Compose cannot
create a directory in place of an absent system file. In particular,
`/etc/timezone` is not mounted; `/etc/localtime` is included only when it
exists. This follows Docker's [bind-mount
behavior](https://docs.docker.com/engine/storage/bind-mounts/) while keeping
the generated host contract explicit.

GNOME/Mutter Xwayland credentials use session-scoped names such as
`.mutter-Xwaylandauth.ABC123`. The installer never writes one of those names
as a Compose bind source. It mounts the stable runtime parent instead, and the
RelayTV app resolves the newest readable credential whenever it launches a
display process. Rerunning the installer migrates older generated overrides
and removes the former `RELAYTV_XAUTHORITY_HOST_PATH` entry from `.env`.

Pulled images are an operator convenience, not a generic desktop-container portability layer.

## Common Notes

### Audio Device

`MPV_AUDIO_DEVICE` is intentionally left blank by default so RelayTV chooses the
active sink at runtime. On direct-ALSA hosts (and Raspberry Pi hosts where
PipeWire/PulseAudio exposes only the 3.5mm mailbox jack while HDMI audio stays on
`vc4hdmi*`), auto-detect selects the confirmed HDMI output matching the connected
DRM port.

In the Web UI (**Settings → Playback & Device → Audio device**), RelayTV curates viable
PipeWire, PulseAudio, and connected ALSA HDMI/analog/optical outputs with
human-readable TV/monitor names while filtering dummy/monitor sinks and
disconnected HDMI ports. You can also set `MPV_AUDIO_DEVICE` manually in `.env`.

### yt-dlp Auto-Update

Open **Settings → Streams & Storage → YouTube** and enable **Keep yt-dlp
up to date**. RelayTV checks immediately, then every six hours by default.
The toggle takes effect without a restart. These environment variables set
the defaults and schedule.

```bash
RELAYTV_YTDLP_AUTO_UPDATE=1
RELAYTV_YTDLP_AUTO_UPDATE_INTERVAL_HOURS=6
RELAYTV_YTDLP_AUTO_UPDATE_TIMEOUT_SEC=180
RELAYTV_YTDLP_AUTO_UPDATE_STATE_FILE=/data/.relaytv-ytdlp-update.json
RELAYTV_YTDLP_UPDATE_DIR=/data/ytdlp
RELAYTV_YTDLP_UPDATE_CHANNEL=nightly
```

Updates install to `RELAYTV_YTDLP_UPDATE_DIR` on the data volume, so they
survive a container recreate. `$HOME` is `/tmp` and `/tmp` is tmpfs, so the
older user-site location was discarded on every deploy while the update state
file (on `/data`) still read "checked recently" — leaving the device on the
image's yt-dlp until the interval elapsed again.

`RELAYTV_YTDLP_UPDATE_CHANNEL` defaults to `nightly` because yt-dlp ships
extractor fixes there first; stable can go weeks between releases while a site
change breaks playback. A failed nightly install falls back to `stable`
automatically, and `stable` pins the old behaviour. A persisted copy is
discarded if it will not run or if a rebuilt image ships something newer.

Official release images disable `yt-dlp` auto-update by default for source and
object traceability. Enabling it is a user opt-in that may improve resolver
freshness, but audited/reproducible build claims only cover the image as built.
See [RELEASE.md](RELEASE.md) for release input details.

### Playback starts then stops after a few seconds

Almost always a stale yt-dlp. The resolve succeeds, so `POST /play_now` returns
200 and the container log looks clean, but the stream URL it produced is one the
site now rejects and mpv dies on the first fetch. mpv runs with `--no-terminal`,
so its reason is not on stdout — check instead:

```bash
curl -s http://<host>:8787/status | jq .last_playback_error
cat /data/.relaytv-ytdlp-update.json
```

`last_playback_error` carries mpv's own message (for example
`stream: Failed to open <url>` after an HTTP 403). If yt-dlp is behind, force a
check by toggling auto-update off and on in Settings, or restart the container.

### CEC

`scripts/install.sh` detects likely HDMI-CEC hardware and prompts to enable it
when run interactively. If enabled, it writes the detected CEC device nodes into
`docker-compose.override.yml`. Linux CEC adapters exposed as `/dev/cec*` are
included directly. USB libCEC adapters are included only when `cec-client -l`
reports an allowlisted device path such as `/dev/ttyACM*`.

Manual override:

```bash
RELAYTV_CEC_ENABLED=1 ./scripts/install.sh
```

An explicit `RELAYTV_CEC_ENABLED=0`, `1`, or `auto` (or bootstrap `--no-cec` /
`--enable-cec`) also updates the saved runtime and monitor flags to match the
resolved CEC state. Individually supplied `RELAYTV_CEC` and `RELAYTV_CEC_MONITOR`
environment overrides take precedence. Reruns without an explicit CEC choice
preserve the saved flags.

Equivalent compose passthrough:

```yaml
devices:
  - /dev/cec0:/dev/cec0
  - /dev/ttyACM0:/dev/ttyACM0
```

If more than one adapter is visible, use `GET /devices` to check the
`cec_devices` list. To pin the controller to a specific port, set
`RELAYTV_CEC_ADAPTER=/dev/cec0` in `.env` (substitute the port connected to
your TV) and recreate the container. Leave it unset for libCEC's automatic
selection. A missing or inaccessible configured port disables commands
until it is available. Selecting a port does not grant device access.

When `cec-client -l` reports only `com port: Linux`, libCEC 7 uses the
[Linux backend](https://github.com/Pulse-Eight/libcec/blob/libcec-7.0.0/src/libcec/adapter/AdapterFactory.cpp#L210-L213)
for `/dev/cec0`. RelayTV translates that device path to the virtual port.
A second kernel device visible in the container needs an explicitly reported
port or a device mapping that exposes the desired connector as `/dev/cec0`.
An unsupported selection returns `cec_adapter_unsupported` and sends nothing.

In **Settings → TV & Idle → TV Control**, enable **Control the TV on playback** to
choose a **TV action**. The default wakes the TV and selects RelayTV's input.
Use **Wake TV only** to omit the input announcement, or **Switch input only**
to omit the wake request. Switch-only requires a registered monitor. TVs can
react to either command by changing both power and input. Expand **HDMI-CEC
diagnostics** to inspect the controller and last reports. See the
[verification guide](CEC.md) for troubleshooting.

Once the monitor registers, **TV remote** below the main volume slider
provides power, input and TV volume controls. The settings panel can also
send manual power, input and volume commands, even if
automatic takeover is off. It also offers optional status polling, idle
standby and TV remote playback controls. Each is off by default. Save
settings to enable them. Manual commands take effect immediately. These
controls require the registered CEC monitor. A TV or receiver can ignore
commands it does not support. See [button mapping and examples](CEC.md)
and the [optional Home Assistant package](home-assistant/README.md).

### TV Language, Clock Format, and Custom Fonts

Choose the language for this browser under **Settings → This Remote**.
Use **Settings → TV & Idle** to change the shared display language and
clock format for everyone watching the TV.

- `RELAYTV_LOCALE`: default TV display locale (`auto` resolves to English `en`, or set a BCP-47 tag such as `es`, `de`, `ja`, `ar`, or `he`; nine locales ship: `en`, `es`, `de`, `fr`, `pt-BR`, `ja`, `pl`, `ar`, `he`, with `ar` and `he` rendered right-to-left and legacy `iw` accepted as `he`). Governs the TV idle dashboard, weather outlook, and server-originated TV notifications, and can also be updated live through `/settings` without restarting `mpv` or the container.
- `RELAYTV_CLOCK_FORMAT`: TV idle clock preference (`auto`, `12h`, or `24h`; default `auto` follows the active TV locale).

Container font coverage:

- Base images include `fonts-droid-fallback` (compact pan-CJK, so Japanese renders out of the box), `fonts-noto-core`, and `fonts-noto-color-emoji` for Latin, Pan-European, Cyrillic, Greek, Arabic, Hebrew, Devanagari, Thai, and emoji glyphs across Qt surfaces, browser overlays, and `mpv` subtitles.
- `fontconfig` automatically scans `/data/fonts` (`./data/fonts` on the host) via `/etc/fonts/conf.d/99-relaytv-data-fonts.conf`. Drop custom or CJK `.ttf`, `.otf`, or `.ttc` font files into `./data/fonts` to persist them across image upgrades without rebuilding, or build from source with `--build-arg RELAYTV_INSTALL_CJK_FONTS=1` for full multi-weight Noto CJK.

### X11 Overlay

The standalone host X11 overlay is a fallback/diagnostic path, not the primary product runtime.

If you still need it, run:

```bash
python3 app/relaytv_app/overlay_app.py --url http://127.0.0.1:8787/x11/overlay
```
