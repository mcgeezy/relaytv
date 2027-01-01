# RelayTV Architecture

This reference describes module ownership, service boundaries, automated
checks, and open product work.

## Module Ownership

- `app/relaytv_app/routes/`: FastAPI domain routers, downward-only shared
  helpers, and thin router aggregation. `routes/__init__.py` stays a thin
  (`<255`-line) aggregation and legacy re-export shim with zero direct
  `@router.*` endpoints; domain modules (`ui.py`, `idle.py`, `overlay.py`,
  `status.py`, `capabilities.py`, `realtime.py`, `playback.py`,
  `playback_controls.py`, `dismiss.py`, `queue.py`, `settings.py`,
  `uploads.py`, `assets.py`, `app_info.py`, `health.py`, `devices.py`,
  `snapshots.py`, `postlive.py`, `youtube_stream.py`, `browse.py`, `iptv.py`,
  `jellyfin.py`, `plex.py`, `seerr.py`, `peers.py`)
  own public endpoint registration and import shared route helpers downwards
  from `routes/_shared.py`.
- `app/relaytv_app/static/ui/`, `static/idle/`, `static/overlay/`, and
  `static/locales/`: plain static HTML/CSS/JS surfaces and localization
  catalogs. `static/ui/` (`index.html`, `app.js`/`app.css`, `i18n.js`,
  `realtime_transport.js`, `playlist_queue.js`, `jellyfin.js`/`jellyfin.css`,
  `plex.js`/`plex.css`, `iptv.js`/`iptv.css`, `seerr.js`/`seerr.css`,
  `peers.js`/`peers.css`) owns the `/ui` web remote and integration browse
  shells; `static/idle/` (`idle.html`, `idle.css`, `idle.js`) owns `/idle`;
  `static/overlay/` (`x11_overlay.html`, `x11_overlay.js`) owns `/x11/overlay`;
  and `static/locales/` holds `manifest.json` and per-locale translation JSON
  catalogs. Browser controllers consume public route payloads and do not own
  catalog, request-policy, or playback product behavior.
- `app/relaytv_app/static/overlay/relaytv_notify.lua` runs inside each DRM
  mpv process. It owns overlay IDs, stacking and expiry so a toast survives
  its short-lived IPC connection. `player.py` selects the active player or
  the private idle splash socket. `drm_thumbnail.py` converts cached or inline
  artwork into temporary premultiplied BGRA files for mpv.
- `app/relaytv_app/i18n.py` and `app/relaytv_app/static/ui/i18n.js` +
  `static/locales/`: dual-scope localization — persisted device-wide TV locale
  for `/idle`, native/web overlay toasts, and TV-facing copy, alongside
  independent per-browser controller locale preferences in `/ui` with English
  (`en`) fallback and RTL layout metadata.
- `app/relaytv_app/config.py`: runtime config service — typed env
  parsing, the settings bus, and the explicit subprocess env-mirroring
  boundary. Runtime code reads configuration through it instead of
  mutating `os.environ`.
- `app/relaytv_app/media_identity.py`: strictly leaf-level `ProviderSpec`
  capability registry and canonical URL, CDN stream host, opaque sentinel
  (`iptv.invalid` / `plex.invalid`), loopback relay, and live-semantics
  classification. Imports only stdlib and `url_boundary` so `resolver.py`,
  `player.py`, `public_media.py`, `state.py`, and `peers.py` share one
  source of truth without circular dependencies.
- `app/relaytv_app/state_schema.py` and `app/relaytv_app/state.py`:
  persisted queue, history, session, and settings data — owns the globals,
  their setters, out-of-order publication guards, and rollback-safe versioned
  JSON persistence (`schema_version` envelopes, deterministic `v0 -> v1`
  migration table, `.v<N>.bak` forward-version downgrade protection, and
  mode-`0600` `.corrupt-*` quarantine surfaced through `persistence_health()`).
- `app/relaytv_app/public_media.py` and `app/relaytv_app/thumb_cache.py`:
  credential- and signing-token-redacting public media serializer for `/status`,
  `/queue`, `/history`, and realtime snapshots, paired with the bounded,
  SSRF-guarded local thumbnail cache.
- `app/relaytv_app/playback_service.py`: playback transition commands
  (play-now, queue, close, advance, resume, natural end, stop) and CEC
  pause ownership. The [writer inventory](TRANSITION_INVENTORY.md) tracks
  remaining adapter-side publications. The service also owns the
  read-only handoff snapshot (what is playing, and where) that device transfer
  sends to a peer, and generation-conditional handoff completion. Local teardown
  holds the runtime lock before the playback-intent lock; peer I/O and media
  resolution stay outside both. Remaining local entries advance through the
  existing autoplay worker after teardown.
- `app/relaytv_app/player.py`: playback process/runtime adapter (mpv
  lifecycle, Qt shell coordination, CEC wiring, track/property control, diagnostic log
  extraction). Queue Play-now opts into an explicit superseded exception so
  canceled resolution can use revision-guarded queue rollback; legacy player
  callers retain their normal return contract.
- `app/relaytv_app/cec_controller.py` supervises the registered libCEC
  client and parses HDMI traffic. `devices.py` shares adapter discovery across
  the device and TV endpoints. `cec_policy.py` decides which outbound action
  is needed. `cec_events.py` queues playback events for the transition
  service. `cec_commands.py` encodes the permitted commands and filters
  diagnostic traffic. `cec_remote.py` delivers TV keys to the playback
  service. `cec_automation.py` schedules status requests and idle standby.
  The monitor owns worker lifetimes and invalidates delayed work on
  disconnect. See [HDMI-CEC playback and verification](CEC.md).
- `app/relaytv_app/qt_shell_app.py`, `app/relaytv_app/qt_shell_engine.py`,
  `app/relaytv_app/x11_overlay.py`, `app/relaytv_app/overlay_app.py`, and
  `app/relaytv_app/display_credentials.py`: native Qt TV shell (`qt_shell_app.py`
  windowing/WebEngine composition, `QFileSystemWatcher` control wakeup,
  event-driven `libmpv` OpenGL frame callback, cursor auto-hide, and
  WebEngine overlay watchdog paired with `qt_shell_engine.py`'s pure-Python
  `LibMpvEngine`, `SubprocessMpvEngine` with idle option staging, safe default
  `hwdec` (`auto-safe` unless verified or explicitly configured), and canonical runtime telemetry snapshots
  including live `hwdec-current`, `request_id`-deduped `QtRuntimeController`,
  and live mpv log rotation), X11 click-through GTK/Qt WebEngine
  notification/idle overlay fallback coordinated through
  `player.reconcile_idle_surfaces()`, and X11 / Wayland display authority
  discovery and refresh.
- `app/relaytv_app/cursor_policy.py` sets the shared cursor mode and timeout.
  By default, mouse movement reveals the cursor and red × for three seconds
  (`RELAYTV_QT_CURSOR_AUTOHIDE_MS`, 250–15000 ms). `RELAYTV_QT_CURSOR_MODE=hidden`
  suppresses the cursor, × and playback bar. With `visible`, the cursor stays
  visible while both sets of controls still time out.
  Qt owns embedded surfaces. The managed `/idle?kiosk=1` browser and standalone
  or external mpv (`static/overlay/relaytv_dismiss.lua`) handle their own input.
  The Lua script uses curl 8.3+ to expand a private token file into a loopback
  request header. `routes/dismiss.py` disables the dashboard and closes active
  playback resumably. Desktop idle windows exit; DRM-Qt keeps a black display.
  On DRM-Qt the installer maps only udev-identified pointer event devices
  without keyboard capability and adds the host input group when available.
  It uses stable `/dev/input/by-id` links, falling back to `/dev/input/by-path`,
  and assigns consecutive event numbers inside the container. Rerun the
  installer after attaching, unplugging or swapping a mouse or touchpad.
  A missing mapped device can prevent Docker from starting the container.
- The Qt shell shows `_PlaybackControlsBar` in `qt_shell_widgets.py` only for
  loaded, playing or paused video. It shares the × placement and stack repair
  path; `_DismissButton` uses a child `_DismissGLSurface` (`QOpenGLWidget`,
  `WA_AlwaysStackOnTop`) with a styled fallback so the red × composites cleanly
  above child `QWebEngineView` layers on opaque idle screens. The inline track
  drawer keeps EGLFS on one window. Native and WebEngine toasts reserve space
  above the dock. WebEngine pointer tracking stays on mapped windows to avoid
  wrapping private Chromium objects. Hover and drawer inactivity expire after
  at least five and ten seconds respectively. A drag freezes the seek range
  until release or cancellation.
- `qt_playback_client.py` serializes asynchronous commands and visible-only
  snapshot reads against `routes/playback_controls.py`. The 300 ms engine
  heartbeat drives local time and DVR bounds. A 1.5 second refresh supplies
  capabilities, projected Plex clocks, track IDs and the playback generation.
  Missing catalog metadata triggers bounded discovery retries (up to two
  attempts per reveal, reset on hide) and can be requested again on drawer
  open. Hiding the dock retires outstanding replies. The scoped loopback token
  is separate from dismissal and never enters WebEngine. `playback_service.py`
  fences commands against replacement and `playback_tracks.py` routes
  item-specific track choices to mpv or the originating Jellyfin or Emby
  server.
- `app/relaytv_app/host_topology.py`, `app/relaytv_app/video_profile.py`,
  `app/relaytv_app/ytdlp_format_policy.py`, and `app/relaytv_app/ytdlp_update.py`:
  pure-stdlib sysfs host/Pi/GPU/V4L2 topology and hotplug fingerprinting shared
  with `container_entrypoint.py` (`host_topology.py`), startup-only local
  decode checks and mpv selection (`gpu_probe.py`, `gpu_decode.py`), single-flight cached
  runtime-verified GPU/VAAPI (`vainfo`)/V4L2/`libdav1d` decode and EDID DRM
  display capability profiles (`video_profile.py`), provider- and profile-aware
  `yt-dlp` format selection and non-HW-AV1 fallback policy
  (`ytdlp_format_policy.py`), and the wake-coalesced, generation-stoppable
  persistent-volume `yt-dlp` update worker coordinated with
  `container_entrypoint.py`'s atomic `.ytdlp-current` / `.ytdlp-slots` slot
  promotion.
- `app/relaytv_app/upload_store.py` and `app/relaytv_app/routes/uploads.py`:
  bounded local media upload storage, `schema_version`-stamped upload and
  progressive-ingest session metadata, range-capable playback serving, and
  coordinated active-upload vs retention cleanup.
- `app/relaytv_app/postlive_relay.py`: disk-bounded local relay (`1 GiB`
  free-space floor and `12 GiB` per-session spool cap) for still-processing
  YouTube replays (see `POSTLIVE_REPLAY.md`).
- `app/relaytv_app/youtube_stream.py` and `app/relaytv_app/routes/youtube_stream.py`:
  process-local, loopback-only bounded-range media proxy for finite YouTube
  `googlevideo.com` streams so `mpv` avoids open-ended range throttling while
  signed upstream URLs remain server-side.
- `app/relaytv_app/url_boundary.py`: shared URL validation, redirect policy, and
  connect-time DNS-rebinding / private-range SSRF guards across resolver, peer,
  thumbnail, and integration HTTP transports.
- `app/relaytv_app/devices.py`: single-flight, sysfs-hotplug-invalidated DRM
  connector (`HDMI`, `DP`/`DisplayPort`, `eDP`, `DSI`, `LVDS`, `DVI`), CEC
  adapter, and curated audio output discovery (PipeWire, PulseAudio, and
  confirmed ALSA HDMI/analog/optical sinks).
- `app/relaytv_app/device_identity.py`: this install's stable identity —
  `device_id` (persisted outside `settings.json` so it survives a settings
  reset), display name, TTL-cached and offline-VLAN-resilient LAN address, and
  the identity payload advertised to peers and over mDNS.
- `app/relaytv_app/realtime.py`: versioned realtime protocol primitives and the
  process-local publication hub. Producers publish transport-neutral events;
  the hub performs thread-to-event-loop handoff, bounded delivery, snapshot
  coalescing, and subscriber accounting. Route adapters own SSE/WebSocket wire
  framing, while playback and integration product behavior stay in their
  established services.
- `app/relaytv_app/discovery_mdns.py`: mDNS advertising and browsing for
  RelayTV devices. Browser callbacks only enqueue names; a worker thread
  resolves them and re-resolves known services on an interval, because
  state-change callbacks alone do not keep entries fresh.
- `app/relaytv_app/peers.py`: peer device product behavior — registry
  persistence, address validation, reachability probes, and the wire form of a
  transferred queue item. Peers exchange display-safe items and the receiver
  rebuilds playable items from the URL, so resolved streams and provider
  tokens never cross devices. A peer's API token is stored only in the
  mode-0600 peer file, never returned by an endpoint, and never logged.
- `app/relaytv_app/resolver.py`: URL validation, provider classification
  re-exports, strategy-finality-aware `yt-dlp`/Invidious stream resolution with
  multi-subscriber in-flight coalescing (`_RESOLVE_INFLIGHT`), pollable
  subprocess cancellation (`resolve_cancel_scope`), and bounded `ytdlp_info`
  metadata projection.
- `app/relaytv_app/youtube_playlist.py`: finite YouTube playlist enumeration
  and bounded, process-local queue import jobs. Flat metadata creates ordinary
  video entries; imports append through the playback service in one batch.
  Request IDs prevent duplicate retries, and cancellation/generation ownership
  is checked after extraction before committing. Route adapters own endpoints
  and completion notifications; playlist extraction never imports routes.
  Smart/Play share routes reuse these jobs with a playback intent reserved at
  acceptance. Queue commits, interruption capture, and first-video playback stay
  in the playback service. Clear is serialized with import commits/rollback;
  cancellation before the player's load boundary prevents a delayed start.
- `app/relaytv_app/integrations/browse_service.py` and `app/relaytv_app/routes/browse.py`:
  unified multi-server browse registry (`/data/media_servers.json`), latency
  probing, cross-server catalog aggregation and deduplication across Jellyfin,
  Emby, and Plex, and unified playback/queue dispatch via `playback_service.py`.
- `app/relaytv_app/integrations/iptv_service.py`,
  `app/relaytv_app/integrations/iptv_store.py`, and
  `app/relaytv_app/routes/iptv.py`: SQLite-backed versioned IPTV catalog
  (`iptv.db`), M3U playlist ingest and refresh, channel search/favorites,
  opaque `iptv.invalid` queue/history references so upstream stream credentials
  never persist in clear queue payloads, and live channel playback.
- `app/relaytv_app/integrations/jellyfin_service.py`: Jellyfin/Emby
  product behavior — provenance-checked command ingress (`command_source`
  distinguishing trusted `server_ws` and authenticated `seerr_caller` casts from
  untrusted `http_api` `ControllingUserId` overrides), stream selection and
  transcode policy, track preferences, metadata enrichment, stopped/progress
  payloads, and throttled caller watch-state attribution (`jellyfin_cast_watch_attribution`)
  across persisted `jellyfin_controlling_user_id` queue/session items. Slow
  queue preference lookups publish field updates by stable queue ID only while
  the captured URL is still current; they never replace the live queue with
  their earlier snapshot.
- `app/relaytv_app/integrations/jellyfin_receiver.py`: Jellyfin/Emby
  transport, auth, server-type detection, active-user verification, status,
  catalog cache, `/Sessions/Playing*` session reporting, and user-scoped
  `/UserItems/{itemId}/UserData` (with `/Users/{userId}/Items/{itemId}/UserData`
  fallback) plus `/Users/{userId}/PlayedItems/{itemId}` watch-state transport on
  `shared_api_key` targets.
- `app/relaytv_app/integrations/jellyfin_ws.py`: the control socket that
  makes the device a cast target. Transport only, like the receiver: it
  normalizes inbound `Play`/`Playstate`/`GeneralCommand` messages and hands
  them to the registered command sink with `command_source="server_ws"`,
  reusing the same product handler as `POST /integrations/jellyfin/command`
  without granting HTTP callers arbitrary `ControllingUserId` authority. Each
  connection generation owns its threads, queue, and stop flag, and
  configuration changes run as transactions that suspend the socket — a retired
  generation can never be restarted, publish status, or reach the player.
- `app/relaytv_app/integrations/plex_auth.py`: Plex device identity, account
  linking and renewal, server discovery and selection, encrypted reference
  keys, and credential generation checks. Private account and server state is
  stored separately from ordinary settings.
- `app/relaytv_app/integrations/plex_client.py`: bounded Plex HTTP transport
  and secret-safe upstream error mapping.
- `app/relaytv_app/integrations/plex_service.py`: Plex catalog normalization,
  encrypted item/artwork/media references, playback decisions, direct relay,
  transcoding, seeking, and timeline reporting.
- `app/relaytv_app/routes/plex.py`: the public Plex account, catalog, artwork,
  playback, and stream-relay endpoints. It accepts and returns opaque
  references; upstream paths and tokens stay inside the integration services.
- `app/relaytv_app/integrations/seerr_client.py`: immutable Seerr configuration
  snapshots and secret-safe HTTP transport. It bounds requests and response
  bodies, rejects cross-origin redirects, and maps upstream failures into safe
  RelayTV errors.
- `app/relaytv_app/integrations/seerr_service.py`: Seerr product behavior —
  discovery, search, item/request normalization, request policy, and the
  validated Jellyfin playback bridge (forwarding verified Quick Connect caller
  identity via `command_source="seerr_caller"`). It exposes an allowlisted
  product model, never a generic upstream proxy.
- `app/relaytv_app/integrations/seerr_sessions.py`: bounded, memory-only
  caller sessions created through Seerr's Jellyfin Quick Connect flow. The
  browser receives only an opaque RelayTV cookie; upstream cookies and flow
  secrets never leave the server.
- `app/relaytv_app/routes/seerr.py`: the public Seerr endpoint surface and
  request models. Playback enters through the Jellyfin command sink and the
  established playback service; neither the route nor Seerr service writes
  playback globals.
- `scripts/`: install, doctor, host operations, hermetic Playwright UI smoke
  harnesses, and release support.

## Concurrency Boundaries

- Background services own a per-generation stop signal and publish only while
  they still own the live service slot. The ownership check belongs at the
  publication boundary after blocking network work, and applies to destructive
  callbacks such as mDNS removal as well as successful results.
- Async route handlers keep blocking filesystem work and synchronization that
  can wait behind storage maintenance in a worker thread. Upload cleanup and
  active-upload ownership are one coordinated boundary: cleanup must not
  delete an in-flight request, and waiting for that coordination must not
  stall unrelated HTTP or realtime work.
- Tests for lifecycle and concurrency fixes drive the real interleaving and
  must fail when the production ownership or offload guard is reverted.

## Machine-Checked Guardrails

Each boundary above is pinned by automated tests; five of them regenerate a
companion inventory doc (rerun with the test's `--write` mode after
intentional changes and commit the diff):

- Route surface: `tests/test_route_inventory.py` (hand-maintained
  method/path/function list; public paths and aliases must stay stable).
- Route package bounds & static JS syntax:
  `tests/test_routes_package_bounds.py` (`routes/__init__.py` stays `<300` lines
  with zero direct `@router.*` endpoints, domain routers import downwards from
  `routes/_shared.py`, and every `static/**/*.js` asset passes `node --check`).
- Env/config boundary: `tests/test_env_inventory.py` →
  `ENV_INVENTORY.md`. Also pins the subprocess mirroring contract:
  settings-bus values are consumed in-process, and only pinned
  operator-provided variables are mirrored to child processes.
- Playback transition writers: `tests/test_transition_inventory.py` →
  `TRANSITION_INVENTORY.md`. Playback session globals are written only
  by `state.py` and `playback_service.py` (plus pinned adapter exceptions).
- Provider & media URL capability matrix: `tests/test_media_identity.py`
  (pins `ProviderSpec` capabilities, lookalike-host boundaries, and `player.py`
  URL-classification containment).
- State schema migrations & quarantine: `tests/test_state_migrations.py`
  (pins `v0 -> v1` persisted state envelope migrations, `.v<N>.bak`
  forward-version downgrade protection, and `.corrupt-*` quarantine).
- Localization catalog & key parity: `tests/test_i18n_catalogs.py`
  (verifies locale manifest/catalog key parity, placeholder safety, and
  `/ui` + TV template bindings).
- Jellyfin route surface & cast attribution: `tests/test_jellyfin_inventory.py`
  → `JELLYFIN_INVENTORY.md` and `tests/test_jellyfin_cast_attribution.py`.
  Product logic belongs in `jellyfin_service.py`; the receiver and WebSocket
  stay transport-only, and `ControllingUserId` requires trusted provenance.
- Plex route surface: `tests/test_plex_inventory.py` →
  `PLEX_INVENTORY.md`. Route registration stays in `routes/plex.py`; account,
  transport, and product behavior stay in the Plex integration modules.
- Runtime profiles: `tests/test_runtime_matrix.py` →
  `OPERATIONS_TEST_MATRIX.md` decision table.
- Behavioral test-suite hygiene: `tests/test_smoke.py`
  (`test_smoke_suite_bounds_and_no_pr_grab_bags` caps `test_smoke.py` at
  `<= 600` lines and forbids `test_pr[0-9]*.py` grab-bag files so coverage
  lands in behavioral domain modules).
- Hermetic Playwright browser smoke in CI: `scripts/run-ui-smoke-suite.sh`
  (runs `core-ui-smoke.js`, `tv-surfaces-smoke.js`, `iptv-ui-smoke.js`,
  `seerr-ui-smoke.js`, `playlist-ui-smoke.js`, and `peers-ui-smoke.js` against
  isolated local RelayTV instances covering `/ui`, `/idle`, `/x11/overlay`,
  IPTV, Seerr, playlist import, and peer transfer).

## API Trust Boundary

RelayTV assumes a trusted LAN by default. Write endpoints
(POST/PUT/PATCH/DELETE) can be protected with optional bearer auth via
`RELAYTV_API_TOKEN` (env-only: never persisted to settings, never
returned by `/settings`, never logged). Reads — health, status, assets,
UI — stay open. The private CEC traffic viewer requires the same bearer
token when configured. See `app/relaytv_app/api_auth.py` and
`tests/test_api_auth.py` for the contract.

The Qt controls are an exception to open reads and optional write authentication.
Both `GET /x11/overlay/playback_controls` and `POST /x11/overlay/playback_control`
require a loopback request with the shell's scoped `X-RelayTV-Control-Token`
or a valid operator Bearer token. The latter also works remotely when
`RELAYTV_API_TOKEN` is configured. With it unset, only the loopback shell
capability works. Neither the dismiss nor the overlay heartbeat token grants
access. Cross-site POST checks still apply.

All write requests (`POST`/`PUT`/`PATCH`/`DELETE`) and compatibility mutating
`GET` aliases (`GET /snapshot`) reject cross-site browser requests when
`Sec-Fetch-Site`, `Origin`, or `Referer` indicates a foreign origin (including
cross-port mismatches), and require bearer authentication whenever
`RELAYTV_API_TOKEN` is configured, except for explicitly scoped local display
capabilities. With the token unset, a request carrying no
browser provenance headers is indistinguishable from a legacy local API client;
that is an accepted consequence of the tokenless local-first contract. A
fail-closed default would be a breaking API migration requiring a documented
companion-client deprecation path.

## Realtime Compatibility Boundary

The versioned WebSocket routes are read-only notification channels. Playback,
queue, settings, and integration commands remain HTTP writes behind the API
trust boundary above; adding commands to a socket requires a separate
authenticated protocol design. Native clients may send bearer credentials in
an `Authorization` header, but credentials must never appear in WebSocket URLs
or query strings.

`GET /realtime/capabilities` is the transport-negotiation boundary. A `404`
identifies a server that predates capability discovery, so companion clients
must retain their legacy SSE and HTTP-polling paths. The compatible
`/ui/events` and `/x11/overlay/events` SSE routes have no scheduled removal.
Reconsider removal only after supported Home Assistant and Android releases no
longer need them, browser and proxy fallback telemetry is stable, and minimum
versions plus migration paths are documented. Retaining the thin SSE adapters
indefinitely is preferable to breaking slowly updated companion installations.

## Open Follow-Ups

- Unified media audio/subtitle track language priority lists and catalog
  metadata language preferences coordinated across direct `mpv` streams,
  Jellyfin/Emby, Plex, Seerr, and companion clients.

## Non-Goals

- No FastAPI replacement; no frontend framework unless plain static
  assets become limiting.
- No removal of endpoint aliases until companion apps and Home Assistant
  integrations have migration paths.
- No playback backend rewrite ahead of transition-ownership needs.
