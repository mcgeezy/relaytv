# Native Runtime Operations

## Scope

This runbook is the first-line operator workflow for native Qt on desktop and DRM/KMS hosts.

Primary docs:

- `docs/INSTALL.md`
- `docs/OPERATIONS_TEST_MATRIX.md`: per-profile expected runtime decisions
  and validation checklists (x11, wayland, headless, native Qt embedded,
  Qt external mpv, Raspberry Pi, arm64/amd64)

## Qt on DRM checks

With `RELAYTV_MODE=drm-qt`, check `/runtime/capabilities` for `drm_qt=true`,
`qt_shell_running=true`, `qt_runtime_mode_effective=embed` and
`visual_runtime_mode=qt_shell`. The notification strategy is `overlay`.
Check `notifications_deliverable` after the web page connects. A missing
desktop session is expected on EGLFS.

`video_profile.display_active_mode` reports the running Qt shell’s physical
screen size. It is empty until fresh telemetry arrives. A UHD TV can report
`3840x2160` as its preferred mode while the Pi 4 shell runs at `1920x1080`.
Check the video track dimensions separately to see the stream resolution.

1. Verify a single shell PID across idle, play, pause, stop and the next play.
   Check that a moving test clip is visible and that notifications appear over
   both video and the idle dashboard.
2. Turn off the dashboard after Stop. Expect a black background. Check that
   disabling idle notifications also suppresses toasts. Re-enable the dashboard
   and check the QR code on a networked host.
3. Watch `native_qt_fd_count` during sustained playback. A steady rise with
   every frame indicates an incorrect libmpv build. Check the image for
   `/opt/relaytv/libmpv-drm-qt/libmpv.so.2`.
4. If a mouse is attached, move it over the idle dashboard and over active
   video to confirm the cursor and red × appear (plus the bottom playback bar
   during video), auto-hide after inactivity, and dismiss cleanly when clicked.
   Set `RELAYTV_QT_CURSOR_MODE=hidden` to keep the cursor permanently hidden
   and suppress both controls.
5. If the shell cannot start, verify connector status, device mappings,
   permissions on the card and render nodes, and exclusive display access.
   The supervisor throttles restart attempts. Check its last reason in
   `/runtime/capabilities`. Use `./scripts/install.sh --mode drm` for rollback.

## Quick Health Snapshot

```bash
curl -sS http://127.0.0.1:8787/status
curl -sS http://127.0.0.1:8787/runtime/capabilities
cd /path/to/relaytv
./scripts/host-ops.sh native-ready --wait 25
```

Use `native-ready` as the main runtime gate. It exits non-zero when the live runtime does not match the expected native profile, when configured/effective backend diverge, or when expected visual runtime mode does not match active runtime mode.

Full acceptance gate:

```bash
cd /path/to/relaytv
./scripts/host-ops.sh acceptance --no-up
```

`acceptance` runs `native-ready`, validates native telemetry + control ack contract (`scripts/validate-native-qt-telemetry.sh`, which resolves `RELAYTV_API_TOKEN` from the environment or `.env` automatically when write auth is enabled), verifies overlay API deliverability, and (by default) runs a YouTube pipeline check.

## Standard Bring-Up

Wayland native:

```bash
cd /path/to/relaytv
./scripts/host-ops.sh up --wayland-native --stable-playback
```

X11 native:

```bash
cd /path/to/relaytv
./scripts/host-ops.sh up --x11-native --native-playback
```

The mode flags force a coherent launch profile even if `.env` was generated under a different session type.

## Screen sleep during video

The Qt player asks the desktop to keep the display awake while a selected video
track is playing. Pausing, stopping, reaching the end, or exiting releases the
request. Audio-only playback, album art, idle screens and notifications leave
the normal idle timer alone. Manual locking and power settings stay under user
control.

The Qt image includes the required desktop bindings. Upgrade the image when
testing a branch that adds this feature. Mounting the Python source alone over
an older image will lack `python3-jeepney` and `python3-pywayland`.

- On GNOME, run `gnome-session-inhibit --list` during playback and again after
  pausing. Look for `RelayTV: Playing video (idle)` only during playback.
  Other desktops can provide the `org.freedesktop.ScreenSaver` session service.
- On Raspberry Pi OS with labwc, the player can use XWayland while a transparent
  one-pixel Wayland surface holds the idle inhibitor. It takes no input or
  keyboard focus. This fallback requires the Wayland socket and the layer-shell,
  single-pixel-buffer and idle-inhibit protocols.
- If neither service is available, playback continues with the host's normal
  sleep policy. Check the Qt shell logs for `RelayTV display inhibitor` and
  confirm the container can access the desktop user's runtime directory.

## Idle Screen

Default desktop Qt path on current product builds is the embedded `libmpv` player with the browser-backed idle screen rendered through the Qt web overlay.
The older native Qt idle widget layer is deprecated and now a compatibility override only.
Native Qt toast delivery is also deprecated and retained only as an explicit override.

Primary product path:

- browser-backed idle through the Qt web overlay
- overlay toasts for idle/runtime notifications

Compatibility overrides:

- `RELAYTV_QT_NATIVE_IDLE=1`
- `RELAYTV_QT_NATIVE_TOASTS=1`

Status/runtime visibility:

- `/status` and `/notifications/capabilities` now expose `native_qt_idle_deprecated`, `native_qt_idle_status`, `native_qt_idle_override_enabled`
- `/status` and `/notifications/capabilities` also expose `native_qt_toasts_deprecated`, `native_qt_toasts_status`, `native_qt_toasts_override_enabled`

Idle should visually match the current browser composition:

- `banner.png` remains top-centered
- device name remains bottom-left
- time/date sits in the upper hero row instead of drifting to vertical center
- weather renders to the right of time/date when enabled
- forecast row renders below the hero row

Quick idle checks:

```bash
curl -sS http://127.0.0.1:8787/settings
curl -sS http://127.0.0.1:8787/idle/weather
```

Expected:

- `/settings` shows weather enabled under `idle_panels.weather.enabled`
- weather location/units config is populated when weather is intended to display
- `/idle/weather` returns current conditions plus daily forecast data

After startup, close, or natural end of playback, check that the display matches the idle settings.

Settings apply checks:

- when `idle_dashboard_enabled` is changed from disabled to enabled while
  playback is idle, clicking Apply should bring the idle dashboard up
  immediately
- with the dashboard off and `idle_notifications_enabled` on, send a toast
  while typing in another app. The app should retain focus and receive clicks
  and scroll events even under the toast. Check that the cursor stays visible
  and the desktop remains usable after the toast disappears
- when both dashboard and idle notifications are disabled, RelayTV should stop
  idle visual surfaces and return to the desktop/session background
- when `locale` (`RELAYTV_LOCALE`) or `clock_format` (`RELAYTV_CLOCK_FORMAT`:
  `auto`, `12h`, or `24h`) changes in `/settings`, the idle clock, date,
  forecast weekday labels, weather summary, and `ltr`/`rtl` layout direction
  update live without restarting `mpv` or the container
- with default `RELAYTV_QT_CURSOR_MODE=autohide`, moving the mouse over the
  idle dashboard reveals the cursor and top-right red × (and moving over active
  video also reveals the bottom playback bar); clicking × disables the idle
  dashboard and closes playback resumably, and both controls auto-hide after
  inactivity

TV fonts and missing-glyph (`□□□`) checks:

- Base images bundle `fonts-noto-core` (including Arabic and Hebrew),
  `fonts-noto-color-emoji`, and the compact pan-CJK `fonts-droid-fallback`
  (so Japanese/CJK renders out of the box), plus
  `/etc/fonts/conf.d/99-relaytv-data-fonts.conf` scanning `/data/fonts`.
- RelayTV ships nine locales (`en`, `es`, `de`, `fr`, `pt-BR`, `ja`, `pl`,
  `ar`, `he`); `ar` and `he` lay out right-to-left, and legacy `iw` is
  accepted as `he`.
- For full multi-weight Noto CJK typography or other custom fonts, place `.ttf`/`.otf`/`.ttc` files
  in `/data/fonts` (`./data/fonts` on the host) and restart the container (or
  build custom images with `RELAYTV_INSTALL_CJK_FONTS=1`).

Pi refresh sequence (published-image install):

```bash
cd ~/relaytv
./install.sh --update
docker logs --tail 120 relaytv
```

Pi refresh sequence (source checkout):

```bash
cd /path/to/relaytv
git pull --ff-only origin main
./scripts/install.sh
docker compose up -d --build
docker logs --tail 120 relaytv
```

## Native Soak

Short gate:

```bash
cd /path/to/relaytv
./scripts/host-ops.sh soak --native-qt --sec 180 --poll 5 --no-up
```

Evidence runs:

```bash
cd /path/to/relaytv
./scripts/host-ops.sh soak --native-qt --preset 30m --no-up
./scripts/host-ops.sh soak --native-qt --preset overnight --no-up
```

Artifacts are written under `logs/relaytv-hostops-soak` by default.

## Acceptance + Overnight Playbook

Run this exact sequence on each host class (NUC and Raspi):

```bash
cd /path/to/relaytv
./scripts/host-ops.sh acceptance --no-up --wait 5
./scripts/host-ops.sh soak --native-qt --preset overnight --no-up --capture-logs-on-pass
```

Optional report artifact path:

```bash
cd /path/to/relaytv
mkdir -p logs/relaytv-migration-evidence/$(hostname -s)
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
./scripts/host-ops.sh acceptance --no-up --wait 5 | tee logs/relaytv-migration-evidence/$(hostname -s)/${STAMP}-acceptance.log
./scripts/host-ops.sh soak --native-qt --preset overnight --no-up --capture-logs-on-pass \
  --report logs/relaytv-migration-evidence/$(hostname -s)/${STAMP}-overnight-summary.json
```

Keep evidence in persistent paths (`logs/relaytv-migration-evidence/...` or `logs/relaytv-hostops-soak/...`) when you want retained soak history across hosts or releases.

Quick post-run check:

```bash
cd /path/to/relaytv
./scripts/host-ops.sh native-ready --wait 5
curl -sS http://127.0.0.1:8787/status | jq '{playing,state,player_backend,player_runtime_engine,visual_runtime_mode,notifications_deliverable,qt_shell_display_ready,qt_shell_supervisor_last_action,qt_shell_supervisor_last_reason}'
```

## Troubleshooting Flow

1. Run `native-ready`.
2. Check:
   - `player_runtime_engine`
   - `backend_ready`
   - `playback_telemetry_source`
   - `playback_telemetry_freshness`
3. If native runtime is unhealthy, capture logs.
4. If queue or playback behavior is wrong, capture `status` and recent logs together.

### Black Video With Audio After Host Boot

RelayTV starts a Qt shell supervisor with the app. It watches the host display
socket, waits for it to stay stable, and then repairs common Qt display startup
failures without restarting the container.

Status fields:

- `qt_shell_display_socket_available`
- `qt_shell_display_ready`
- `qt_shell_display_boot_grace_remaining_sec`
- `qt_shell_supervisor_last_action`
- `qt_shell_supervisor_last_reason`
- `qt_shell_supervisor_restart_count`
- `overlay_subscribers`

Expected healthy values after the desktop is fully up:

```bash
curl -sS http://127.0.0.1:8787/status | jq '{
  qt_shell_running,
  overlay_subscribers,
  qt_shell_display_socket_available,
  qt_shell_display_ready,
  qt_shell_display_boot_grace_remaining_sec,
  qt_shell_supervisor_last_action,
  qt_shell_supervisor_last_reason,
  qt_shell_supervisor_restart_count
}'
```

The browser-side X11 toast overlay prefers the versioned
`/x11/overlay/ws` channel and falls back to `/x11/overlay/events` when a proxy
or older network path blocks WebSocket. `/x11/overlay/client_state` remains the
authoritative client delivery-health signal; playback visibility continues to
use its independent HTTP sampler.

The supervisor repairs:

- idle Qt shell process missing or stale after the display becomes ready
- active native Qt playback with audio output but no video output after startup
  grace (both x86_64 `libmpv` OpenGL and ARM/Raspberry Pi `mpv --idle=yes`
  subprocess engines emit the same canonical `mpv_runtime_*` output/track
  fields and stage idle volume/mute/language/header options in memory under
  `subprocess_runtime_idle`)

During embedded WebEngine renderer recycles (`qt_overlay_last_recycle_ts`) or
transient initial load retries (`qt_overlay_load_failures < 4`), the supervisor
grants a 12-second in-process recovery grace window before escalating to a full
Qt shell restart, and skips idle/orphan repairs whenever a cold-start or
seamless `MPV_LOCK` playback load is in flight.

If Qt reports a loaded video output but the TV is still black, check for a
separate X11 notification overlay covering the Qt shell:

```bash
ps -eo pid,args | rg 'relaytv_app\.overlay_app|relaytv_app\.qt_shell_app'
```

The X11 overlay should only run for desktop-visible notifications when the idle
dashboard is disabled. During native Qt idle or playback, notifications are
delivered through the Qt shell surface instead.

Desktop notifications require an X11 display (Xwayland works) and a composited
desktop. Leave `RELAYTV_OVERLAY_CLICKTHROUGH` at its default of `1`. If the
overlay cannot start, RelayTV leaves the desktop accessible. The next
notification requests another launch. On a Wayland-only host without
Xwayland, desktop toasts are unavailable.

To check input handling on an isolated X server, install the project's
`dev` and `qt` extras, Tk for Python, Xvfb, xauth, xwininfo and libXtst.
Run `PYTHONPATH=app pytest -q tests/test_desktop_overlay.py` as a desktop user.

If the app is idle and the TV is black after boot, check the embedded Qt overlay
health:

```bash
curl -sS http://127.0.0.1:8787/status | jq '{
  state,
  qt_shell_running,
  native_qt_overlay_enabled,
  native_qt_overlay_software_mode,
  native_qt_overlay_load_ok,
  native_qt_overlay_visible
}'
```

On Wayland, RelayTV defaults the embedded overlay to software rendering because
QtWebEngine can initialize before the compositor/GPU path is ready during host
startup. Mutter's `.mutter-Xwaylandauth.*` filenames change across graphical
sessions, so they must not be used as Compose bind sources. The installer mounts
the stable `/run/user` parent and RelayTV resolves the current credential when it
launches each display process.

If the host journal shows an early `python3.13` segfault in `libQt6Core.so.6` or
Mutter logs `meta_window_set_stack_position_no_sync` while RelayTV is starting,
the Qt shell is being launched too early in the graphical-session startup
window. RelayTV waits before starting the idle Qt shell on fresh boots. Tune with:

- `RELAYTV_QT_SHELL_BOOT_GRACE_SEC=60`

It intentionally skips repair during playback transitions and applies a cooldown
between restarts to avoid loops. Useful tuning env vars:

- `RELAYTV_QT_SHELL_SUPERVISOR=0` disables the supervisor
- `RELAYTV_QT_SHELL_BOOT_GRACE_SEC=45.0`
- `RELAYTV_QT_SHELL_SUPERVISOR_INTERVAL=3.0`
- `RELAYTV_QT_SHELL_DISPLAY_SETTLE_SEC=5.0`
- `RELAYTV_QT_SHELL_VIDEO_GRACE_SEC=8.0`
- `RELAYTV_QT_SHELL_SUPERVISOR_COOLDOWN_SEC=20.0`

If the supervisor repeatedly reports `display_not_stable`, inspect host session
startup order and Wayland/X11 socket mounts. A systemd unit ordered after the
graphical session is still the preferred host-level fix for boot races.

### YouTube Bot Checks Or Cookie Resolver Errors

If YouTube starts returning bot-check or sign-in challenges after repeated
testing, configure a Netscape-format cookies file through the Settings UI or:

```bash
curl -sS -X POST http://127.0.0.1:8787/settings/youtube/cookies \
  -H 'Content-Type: application/json' \
  --data '{"cookies_text":"# Netscape HTTP Cookie File\n..."}'
```

Then verify RelayTV reports cookies as configured without exposing the stored
path:

```bash
curl -sS http://127.0.0.1:8787/settings | jq '{youtube_cookies_configured}'
```

When cookies are configured, RelayTV passes them to yt-dlp and skips yt-dlp
client fallbacks that do not support cookie auth. Avoid repeated live YouTube
resolve tests while bot checks are active; prefer checking settings and recent
resolver logs first.

### Idle Weather Or Layout Drift

If idle is missing weather, forecast, or expected placement:

1. Verify `/idle/weather` returns `200` with populated `current` and `daily` fields.
2. Verify `/settings` still has weather enabled in `idle_panels.weather`.
3. If backend data is present, treat the next step as a Qt render/application issue rather than a network or provider issue.
4. If `RELAYTV_QT_NATIVE_IDLE=1` is explicitly enabled, add temporary logging in [qt_shell_app.py](../app/relaytv_app/qt_shell_app.py) around:
   - `_refresh_weather()`
   - `_apply_weather()`
   - `_apply_weather_forecast()`

Useful temporary checks to log:

- whether the `/idle/weather` callback received a dict
- whether `current` is present
- whether `daily.time` has entries
- whether the native weather and forecast frames are being set visible

## Logs

RelayTV logs:

```bash
cd /path/to/relaytv
./scripts/host-ops.sh logs relaytv --since 5m
```

Jellyfin correlation:

```bash
cd /path/to/relaytv
./scripts/host-ops.sh logs jellyfin --since 5m
```

Targeted runtime filter:

```bash
cd /path/to/relaytv
./scripts/host-ops.sh logs relaytv --since 5m \
  --grep "qt_shell|native_qt|telemetry|overlay|queue|playlist|control|ack"
```

Logging defaults now bias toward signal over hot-path request noise:

- successful `GET /status`, `GET /playback/state`, `GET /ui/events`, and `GET /integrations/jellyfin/status` access lines are suppressed by default
- playback/control mutations still show up in normal access logs
- slow or failing requests are still logged by the app layer

Useful logging knobs:

- `RELAYTV_LOG_LEVEL`
  - default backend/runtime log level
- `RELAYTV_RESOLVER_LOG_LEVEL`
  - resolver-specific level override
- `RELAYTV_ACCESS_LOG`
  - set `0` to disable Uvicorn access logs completely
- `RELAYTV_ACCESS_LOG_LEVEL`
  - level for remaining access logs when enabled
- `RELAYTV_ACCESS_LOG_HOT_PATHS`
  - comma-separated override for successful hot-path access suppression
- `RELAYTV_SLOW_REQUEST_MS`
  - threshold for app-layer slow request summaries

## Queue Or Transition Drift

If UI `now_playing` or queue state does not match visible playback:

```bash
cd /path/to/relaytv
./scripts/host-ops.sh status
./scripts/host-ops.sh logs relaytv --since 3m --grep "playlist-pos|time-pos|queue|auto_next|loadfile|playlist-next"
```

## Rollback Path

Rollback is now a deploy-time action, not a live compat runtime path.

When updating via `install.sh`, if runtime configuration, container startup, or
`/health` verification fails, the updater automatically restores the previous
managed files and container image.

To manually roll back a published-image install to a known-good immutable
release tag, run the same `install.sh` script with `--branch`:

```bash
cd ~/relaytv
./install.sh --branch vX.Y.Z
```

On a source checkout, redeploy a pinned image with `scripts/install.sh`:

```bash
cd /path/to/relaytv
RELAYTV_IMAGE_REF=ghcr.io/mcgeezy/relaytv:vX.Y.Z \
  ./scripts/install.sh --mode wayland --native-qt
docker compose pull relaytv
docker compose up -d relaytv
```

## Useful Knobs

Only use these when the default path is insufficient:

- `SOAK_BASE_URL`
- `SOAK_CAPTURE_LOGS_ON_PASS=1`
- `SOAK_REQUIRE_DIAGNOSTICS_OK=0`
- `SOAK_REQUIRE_SUMMARY_OK=0`
- `SOAK_FAIL_DIAG_LEVELS=error,stale`
- `RELAYTV_MPV_SEAMLESS_REPLACE=0` to disable in-process replace behavior during diagnosis
