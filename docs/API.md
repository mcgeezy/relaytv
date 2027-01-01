# RelayTV API

Base URL (default): `http://<host>:8787`

RelayTV serves its HTTP API from the root path. Most endpoints return JSON. HTML, SVG, image, SSE, and WebSocket endpoints are called out explicitly below.

This file is the active endpoint reference for the native Qt runtime. Historical compat-only endpoints are removed from the active tree and are not documented here.

## Network trust model

RelayTV's API is intended for trusted LAN use. Write endpoints can control
playback, mutate queue/history state, upload local media, change settings, send
TV notifications, and interact with Jellyfin. Do not expose RelayTV directly to
the public internet. Use a VPN, trusted reverse proxy, or Home Assistant access
layer if remote access is required.

### Optional API token

By default every endpoint is open (trusted LAN). Setting `RELAYTV_API_TOKEN`
in the `.env` in your RelayTV directory enables bearer auth for all write
requests (`POST`/`PUT`/`PATCH`/`DELETE`):

```bash
# .env
RELAYTV_API_TOKEN=use-a-long-random-value
```

```bash
docker compose up -d --force-recreate relaytv
```

With the token enabled:

- Write requests must send the header, or they receive
  `401 {"detail": "api token required"}` with `WWW-Authenticate: Bearer`:

  ```bash
  curl -X POST http://<host>:8787/pause \
    -H "Authorization: Bearer use-a-long-random-value"
  ```

- Health, status, UI assets, SSE/WebSocket streams and library browsing stay
  open. When a token is configured, the private diagnostic `GET /tv/traffic`
  requires it. The legacy mutating alias `GET /snapshot` is classified as a write.
- Browser cross-site write protection: all write requests (`POST`/`PUT`/`PATCH`/
  `DELETE` and `GET /snapshot`) reject cross-site browser requests (`Sec-Fetch-Site`,
  `Origin`, and `Referer` authority checks, including cross-port mismatches) even
  when `RELAYTV_API_TOKEN` is unset, while headerless LAN API clients keep their
  local-first behavior.
- The web UI prompts for the token on the first rejected control action and
  stores it in browser localStorage (`relaytv_api_token`); it can also be
  pre-set from the browser console with
  `localStorage.setItem('relaytv_api_token', '<token>')`.
- The token is env-only. It is never persisted with settings and never
  returned by `/settings`.

Unset or blank `RELAYTV_API_TOKEN` restores the fully open behavior.

Clients can validate write credentials without changing server state by
calling `POST /auth/check`. A successful response is
`{"ok": true, "token_required": true|false}`; an incorrect or missing token on
a protected server receives the same `401` response as other writes.

The token protects control actions; it is not transport security. For
exposure beyond the trusted LAN, terminate TLS and (optionally) an extra
auth layer at a reverse proxy. Example with Caddy:

```caddyfile
relay.example.com {
    reverse_proxy 127.0.0.1:8787
}
```

Example with nginx:

```nginx
server {
    listen 443 ssl;
    server_name relay.example.com;
    # ssl_certificate / ssl_certificate_key ...

    location / {
        proxy_pass http://127.0.0.1:8787;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        # Required for WebSocket realtime delivery:
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        # Required for /ui/events (Server-Sent Events):
        proxy_buffering off;
        proxy_read_timeout 1h;
    }
}
```

RelayTV's stock Uvicorn process trusts forwarded headers from loopback, which
matches the example above. If the reverse proxy reaches RelayTV from another
source address, trust only that proxy address with Uvicorn's
`--forwarded-allow-ips` option; forwarded scheme headers from untrusted clients
must not control the WebSocket origin check.

**Preserve the real client address.** A proxy connecting over loopback can
make remote clients appear local. Overwrite incoming `X-Forwarded-For` with
the verified client address as above. Otherwise a remote request for
`/idle?kiosk=1` could receive a running kiosk's dismiss token and use it
through that proxy. Keep kiosk URLs and display tokens out of shared caches.

## UI and utility endpoints

- `GET /ui`: main web UI HTML
- `GET /realtime/capabilities`
  - uncached discovery document for the versioned realtime protocol
  - clients select only transports whose `enabled` field is true
  - a `404` identifies a legacy server and clients should use SSE or polling
- `WEBSOCKET /ui/ws`
  - preferred versioned live-state channel for the browser UI and native clients
  - requires the `relaytv.realtime.v1` WebSocket subprotocol
  - server-to-client only; playback commands remain authenticated HTTP writes
- `GET /ui/events`
  - compatible Server-Sent Events fallback for the main web UI and companion clients
- `GET /static/ui/{asset_name}`: static CSS/JavaScript used by `/ui`
- `GET /static/locales/{asset_name}`: JSON translation catalogs (`<locale>.json`)
  and locale registry (`manifest.json`) served for live `/ui` and `/idle` locale
  switching. When `RELAYTV_I18N_PSEUDO=1` is enabled for testing,
  `/static/locales/x-pseudo.json` is generated dynamically.
- `GET /idle`: idle dashboard HTML. Ordinary tabs and embedded dashboards
  leave cursor control to the host. RelayTV launches its managed browser
  with `?kiosk=1` while a kiosk token is active. The token is restricted to
  document requests (`Sec-Fetch-Dest: document`) from loopback with a `Host`
  of `127.0.0.1`, `localhost`, or `[::1]` on the configured server port.
- `GET /idle/weather`: Open-Meteo current conditions and forecast proxy used by
  idle surfaces
- `GET /`: redirects to `/ui`
- `GET /health`: `{"ok": true}`
- `GET /app/info`: returns RelayTV version, image revision, changelog/release
  links, and a cached GitHub latest-release update check for the About UI.
- `GET /manifest.json`: PWA manifest
- `GET /sw.js`: service worker
- `GET /thumbs/{filename}`: cached thumbnail image
- `GET /snapshots/{filename}`: saved JPEG snapshot
- `GET /postlive/{token}.mkv`: internal loopback stream for still-processing
  YouTube replays (see `POSTLIVE_REPLAY.md`). The player mints a
  single-use token per playback and hands the URL to mpv; the stream is
  progressive-only, so a consumed, unknown, or superseded token returns 404.
  Once the underlying download completes, the player swaps mpv onto the
  finalized local spool file (gaining seeking) and this route drops out.
  Not part of the public API surface — clients should never call it.
- `GET /youtube-stream/{token}` and `HEAD /youtube-stream/{token}`: internal
  loopback-only bounded-range media proxy for finite YouTube `googlevideo.com`
  streams, avoiding open-ended range throttling while keeping signed URLs in
  server state. Non-loopback requests receive `404`.
- `GET /snapshot` and `POST /snapshot`: capture a snapshot of active playback
  (prefer `POST /snapshot`; `GET /snapshot` is retained for compatibility and
  guarded as a write). Oldest `snapshot-*.jpg` files are pruned beyond
  `RELAYTV_SNAPSHOT_MAX_FILES` (default `50`) and `RELAYTV_SNAPSHOT_MAX_BYTES`
  (default `100 MiB`).
- `GET /share`
  - query: `url` or `link` (`http(s)://` or `rtsp(s)://`), optional `cec`
  - PWA share-target entrypoint; redirects (`303`) to `/ui?share=…` so the Link dialog opens prefilled without side effects on an unauthenticated GET

Selected SVG/asset helpers also exist for the UI:

- `GET /qr/connect.svg`
- `GET /assets/logo.svg`
- `GET /assets/banner.svg`
- `GET /assets/banner.png`
- `GET /pwa/brand/logo.svg`
- `GET /pwa/brand/banner.svg`
- `GET /pwa/brand/banner.png`
- `GET /pwa/weather/{asset_name}`
- `GET /pwa/icon.svg`
- `GET /pwa/splash.svg`
- `GET /pwa/jellyfin.svg`
- `GET /pwa/emby.svg`
- `GET /pwa/{asset_path:path}`
- `GET /favicon.ico`

`WEBSOCKET /ui/ws` is the preferred browser-state push path. `GET /ui/events`
preserves the compatible SSE payload contract for older or WebSocket-blocked
clients. Neither transport is a durable event log or supports replay cursors.
The contract is:

- snapshot events remain authoritative
- hint events trigger targeted refresh/render work
- clients should reconnect on disconnect and keep `/status` as bootstrap/fallback

Current UI realtime event types:

- `hello`
  - initial connection confirmation
- `ping`
  - keepalive event when no other data was emitted recently
- `playback`
  - compact fast snapshot derived from `/playback/state`
  - intended for hot now-playing/progress/volume/session updates
- `status`
  - full server-authoritative snapshot equivalent to `/status`
- `queue`
  - queue mutation hint with current queue snapshot and `queue_length`
  - currently emitted for add, remove, move, dedupe, clear, play-now, YouTube playlist imports, and media-server queue mutations
- `jellyfin`
  - Jellyfin browse/runtime refresh hint
  - currently emitted for connect, disconnect, register, catalog cache clear, play, and queue-only Jellyfin actions


Clients should treat `status` as the authoritative full-state refresh, use `playback` for fast-path UI updates, and treat `queue` / `jellyfin` as immediate refresh hints rather than a standalone source of truth.

WebSocket messages use this envelope:

```json
{
  "version": 1,
  "event": "playback",
  "sequence": 42,
  "timestamp": 1787420000.0,
  "data": {}
}
```

Clients request the `relaytv.realtime.v1` subprotocol and refresh `/status`
after reconnect or a sequence gap. Application events are delivered in
increasing sequence order; clients should discard a duplicate or older
application event. A `ping` may repeat or observe the latest sequence without
advancing the client's last applied application sequence. Browser handshakes
must be same-origin. Origin-less native clients are accepted because this
channel exposes the same open read data as `GET /status`; native clients may
still send their configured bearer header. Bearer credentials must be sent in
the `Authorization` header and must never be placed in a WebSocket URL or query
string.

## IPTV catalog and playback

IPTV is disabled by default. Source and directory reads remain available for
management, while channel browse/check/play calls return `503` until IPTV is
enabled. Catalog responses expose opaque IDs and metadata, never playlist or
stream URLs or request headers.

- `GET /integrations/iptv/status`
- `GET /iptv/directory?q=` and `POST /iptv/directory/{preset_id}/add`
- `GET /iptv/sources`
- `POST /iptv/sources`
  - body: `{"name", "location"?, "content"?, "refresh_interval_sec"?, "refresh_now"?}`
  - supply either an HTTP/HTTPS `location` or pasted M3U `content`
- `PATCH /iptv/sources/{source_id}` and `DELETE /iptv/sources/{source_id}`
- `POST /iptv/sources/{source_id}/refresh`
  - A refresh superseded by an edit returns `ok: false` and `stale: true`.
    `rescheduled` reports whether the updated source was queued for another
    refresh. Older responses cannot overwrite the edited source's catalog or validators.
- `GET /iptv/channels`
  - filters: `source_id`, `q`, `group`, `visibility`, `favorites`, `added_only`,
    `availability`, `include_unavailable`, `sort`, `offset`, `limit`
  - `added_only` returns only channels added to My Channels; `favorites` returns
    only pinned favorites
  - sorts: `manual`, `playlist`, `name`, `group`
- `PATCH /iptv/channels/{channel_id}`
  - body: `{"source_id", "favorite"?, "added"?, "hidden"?}`
  - `added` toggles My Channels membership; `favorite` pins within My Channels
- `POST /iptv/channels/visibility`
  - body: `{"source_id", "group", "hidden"}`
- `POST /iptv/channels/reorder`
  - body: `{"source_id", "channel_id", "before_channel_id"?}` or
    `{"source_id", "channel_id", "after_channel_id"?}`
- `POST /iptv/channels/remove-unavailable`
  - body: `{"source_id"?}`; an empty source selects all sources
- `POST /iptv/channels/{channel_id}/check`
  - body: `{"source_id"}`
- `POST /iptv/channels/{channel_id}/action`
  - body: `{"source_id", "command": "play_now"|"play_next"|"play_last"}`

See `IPTV_OPERATIONS.md` for source, availability, and credential behavior.

## Playback and session control

Primary play-family endpoints:

- `POST /play`
  - body: `{"url", "use_ytdlp"?, "cec"?}`
  - immediate play, clears queue
- `POST /smart`
  - body: `{"url", "use_ytdlp"?, "cec"?, "playlist_mode"?, "request_id"?}`
  - individual videos: if already playing, enqueues; otherwise plays immediately
  - YouTube playlist links: returns `202` with an import job. During playing or
    paused playback it appends the entire playlist; when idle it starts the first
    video and queues the rest before existing queued items
- `POST /play_now`
  - body: `{"url", "preserve_current"?, "preserve_to"?, "resume_current"?, "reason"?, "title"?, "thumbnail"?, "playlist_mode"?, "request_id"?}`
  - immediate play with optional preserve-current semantics
  - YouTube playlist links return `202`: start the first video, queue the
    remaining videos before the interrupted video's resume entry and existing
    queued items. Preserve-current options apply to that interrupted entry
- `POST /share`
  - body: `{"url"?, "link"?, "cec"?}`
  - immediate play, clears queue
- `POST /play_temporary`
  - body: `{"url", "resume"?, "resume_mode"?, "timeout_sec"?, "volume_override"?}`
  - The interruption preserves queue edits. A newer explicit selection takes
    priority over any pending restore. If playback changes during capture,
    this request can return `409`.
- `POST /play_temporary/cancel`
  - Cancel or timeout restores the interrupted item when `resume` is true.
    With no prior item or with `resume` disabled, the temporary clip stops.
    A nested clip does not extend the parent clip's timeout.
- `POST /play_at`
  - body: `{"url", "start_at": epoch_seconds}`

### Shared RTSP and RTSPS streams

RelayTV accepts `rtsp://` and `rtsps://` stream links (IP cameras, NVRs,
`go2rtc` / Frigate / Scrypted / UniFi Protect relays, and Home Assistant camera
feeds) across user playback and queue entrypoints:

- Supported endpoints and UI surfaces: `GET /share`, `POST /share`,
  `POST /smart`, `POST /play`, `POST /play_now`, `POST /play_temporary`,
  `POST /enqueue` (plus `/queue/add`, `/api/queue/add`, `/v1/queue/add`), and
  the `/ui` Add Link dialog. Shared text containing an embedded `rtsp://` or
  `rtsps://` URL is extracted case-insensitively. RFC1918 LAN addresses are
  allowed; link-local (`169.254.0.0/16`), unspecified (`0.0.0.0`/`::`), and
  multicast literals remain rejected, and outbound HTTP / resolved-extractor URL
  validators remain restricted to `http` and `https`.
- Direct `mpv` playback and live semantics: RTSP/RTSPS items use
  `provider: "rtsp"` and `is_live: true`, playing directly through `mpv` /
  `libmpv` without invoking `yt-dlp` (`ytdl=no`, skipping metadata/stream
  subprocess probes, queue prefetch, and mpv up-next pre-opening). Playback
  starts, restarts, `/history/play`, and `play_temporary` interruptions always
  join the live edge rather than sending RTSP `Range:` seeks (`start_pos` and
  `resume_pos` are ignored). Cached DVR rewind (`POST /playback/live`) remains
  available, and transient camera keyframe/Wi-Fi stalls do not treat the stream
  as completed or auto-advance the queue.
- Credential redaction: unredacted RTSP URLs remain only in server-owned state
  so `/queue/play`, `/history/play`, and `/history/requeue` replay with intact
  credentials. All public API and realtime payloads (`/status`,
  `/playback/state`, `/queue`, `/history`, `/ui/ws`, `/ui/events`), derived
  fallback titles, TV overlay toasts, and player debug logs strip URL userinfo
  (`username`/`password`) as well as camera authentication query parameters
  (`user`, `username`, `usr`, `pass`, `passwd`, `password`, `pwd`).
- Peer transfer rules: RTSP items carrying inline userinfo or sensitive camera
  query credentials stay on the originating device — `POST /peers/{peer_id}/send`
  reports them in `rejected` with reason `"rtsp_credentials_stay_on_this_device"`
  (preserving them locally during `move`), and `POST /peers/{peer_id}/handoff`
  refuses to hand off a credentialed RTSP session. Unauthenticated LAN RTSP
  relays (for example `rtsp://go2rtc.lan:8554/front_door`) transfer and hand off
  normally.
- Transport override: `RELAYTV_RTSP_TRANSPORT` is a static/child-process
  environment variable (not a runtime `/settings` key) that sets
  `--rtsp-transport` for `mpv` / `libmpv` (default `tcp`; allowed values `tcp`,
  `udp`, `udp_multicast`, `http`, or empty string `""` to defer to mpv's
  built-in default). An explicit `--rtsp-transport` in `MPV_ARGS`,
  `RELAYTV_QT_EXTERNAL_MPV_ARGS`, or `RELAYTV_QT_SHELL_MPV_ARGS` takes
  precedence.


## Uploaded media ingest

RelayTV supports direct media upload for Android share targets and other local automations that have file bytes instead of a public URL. Upload clients should not send Android `content://` URIs to RelayTV and should not weaken the normal URL validators. Send file bytes to the ingest endpoints below, then use the returned RelayTV media URL for playback or queueing.

All ingest endpoints accept `multipart/form-data`:

- `file`: required uploaded media file
- `title`: optional display title

Supported uploads are selected by MIME type and/or safe file extension. Current accepted media families include:

- video: `video/mp4`, `video/webm`
- audio: `audio/mpeg`, `audio/mp4`, `audio/m4a`, `audio/aac`, `audio/ogg`, `audio/opus`, `audio/wav`, `audio/flac`
- Ogg/generic: `application/ogg`
- `application/octet-stream` when the filename has an allowed media extension such as `.mp3`, `.m4a`, `.aac`, `.wav`, `.flac`, `.ogg`, `.opus`, `.mp4`, `.m4v`, or `.webm`

Upload endpoints:

- `POST /ingest/media`
  - stores the uploaded file and returns a RelayTV-local media URL
  - does not automatically queue or play the item
  - use the returned `url` with existing `/enqueue` or `/play_now` flows
- `POST /ingest/media/enqueue`
  - stores the uploaded file and appends it to the queue in one call
  - response includes `action: "enqueue"` and `result` from queue insertion
- `POST /ingest/media/play`
  - stores the uploaded file and starts playback in one call
  - for eligible `video/mp4` and `video/webm`, RelayTV may start playback progressively once enough bytes have arrived and the upload remains healthy
  - if progressive start is not safe, RelayTV falls back to full-upload-before-play and may show a toast: `Upload still in progress. Waiting for full file for reliable playback.`
- `GET /media/uploads/{upload_id}/{filename}`
  - serves the stored file URL returned by ingest
  - returns `410` when the upload expired or was removed
  - returns `404` when the filename does not match the stored upload metadata
  - uses `Cache-Control: private, max-age=60`

Typical `POST /ingest/media` response:

```json
{
  "ok": true,
  "media_id": "u_0123456789abcdef0123",
  "media_path": "/media/uploads/u_0123456789abcdef0123/clip.mp4",
  "url": "http://relaytv.local:8787/media/uploads/u_0123456789abcdef0123/clip.mp4",
  "item": {
    "url": "http://relaytv.local:8787/media/uploads/u_0123456789abcdef0123/clip.mp4",
    "provider": "upload",
    "title": "Shared Clip",
    "mime_type": "video/mp4",
    "size_bytes": 123456
  },
  "cleanup": {
    "removed": 0
  }
}
```

Typical direct-play response adds:

```json
{
  "playback_mode": "progressive",
  "fallback_reason": "",
  "now_playing": {
    "provider": "upload",
    "title": "Shared Clip"
  }
}
```

Common errors:

- `400`: unsupported media type or empty upload
- `410`: returned media URL points to an upload that expired or was removed
- `413`: upload exceeds the configured storage size limit
- `500`: storage or playback handoff failure

Upload storage defaults:

- root directory: `RELAYTV_UPLOADS_DIR`, default `/data/uploads`
- max upload storage size: settings `uploads.max_size_gb`, default `5`
- retention: settings `uploads.retention_hours`, default `24`
- cleanup runs before/after ingest and removes uploads by configured size or retention limit, whichever comes first

Progressive direct-play tuning:

- `RELAYTV_UPLOAD_PROGRESSIVE_MP4_READY_MB`, default `24`
- `RELAYTV_UPLOAD_PROGRESSIVE_WEBM_READY_MB`, default `12`
- `RELAYTV_UPLOAD_PROGRESSIVE_MAX_STALL_SEC`, default `2`
- `RELAYTV_UPLOAD_PROGRESSIVE_MIN_THROUGHPUT_KBPS`, default `256`

Example upload-only flow:

```bash
curl -F "title=Shared Clip" \
  -F "file=@clip.mp4;type=video/mp4" \
  http://relaytv.local:8787/ingest/media
```

Example one-call queue:

```bash
curl -F "title=Queued Clip" \
  -F "file=@clip.mp4;type=video/mp4" \
  http://relaytv.local:8787/ingest/media/enqueue
```

Example one-call play:

```bash
curl -F "title=Play Now Clip" \
  -F "file=@clip.mp4;type=video/mp4" \
  http://relaytv.local:8787/ingest/media/play
```

Transport/control endpoints:

- `POST /playback/play`
- `POST /playback/toggle`
- `POST /pause`
- `POST /resume`
- `POST /toggle_pause`
- `POST /next` advances the RelayTV queue and returns HTTP 400 when it is empty.
- `POST /previous`
- `POST /seek`
  - body: `{"sec": number}`
- `POST /seek_abs`
  - body: `{"sec": number}` or `{"live": true}` (jumps rewound live playback back to the live edge)
- `POST /playback/live`
  - jumps rewound live stream playback back to the live edge (`409` when nothing is playing)
- `POST /volume`
  - body: `{"set": number}` or `{"delta": number}`
- `POST /mute`
  - body: optional `{"set": boolean}`
- `POST /now_playing/clear`
  - discards the current now-playing item and advances into the queue when non-empty, or clears the session and returns to idle/desktop
- `POST /close`
  - close playback but retain resumable session state
  - Returns `status`, `resume_available`, `position`, and `kept_player_shell`.
    `closed` includes repeated requests for an already closed session and
    preserves its resume point. `idle` means there is no retained item.
    `superseded` means a newer playback command took priority before the
    close could complete; the newer playback is left alone.
- `POST /stop`
  - stop playback and return to idle visuals while retaining resume metadata
- `POST /resume_session`
  - resume the retained closed session
- `POST /resume/clear`
  - clear retained resume state and return to idle

Most playback control responses include compact control-ack fields when available:

- `request_id`
- `ack_observed`
- `ack_reason`

## Queue and history

Queue endpoints:

- `POST /enqueue`
- `POST /queue/add`
- `POST /api/queue/add`
- `POST /v1/queue/add`
  - body: `{"url", "playlist_mode"?, "request_id"?}`
  - individual videos return the existing single-item response. Finite YouTube
    playlist links automatically return `202` with an append-only import job
- `POST /queue/playlists`
  - body: `{"url": "https://www.youtube.com/playlist?list=…", "request_id": "<UUID>"}`
  - returns `202` immediately with a background job. YouTube video/list links
    are accepted too; their selected video, timestamp, and index are ignored
  - reads a finite playlist once with the device's configured YouTube cookies,
    then appends ordinary video entries in playlist order without interrupting
    playback. Repeated videos remain separate queue entries. Stream resolution
    happens near playback; flat playlist metadata cannot establish playability
  - reusing a request ID for the same playlist returns the existing job without
    adding again; using it for a different playlist returns `409`
  - up to two extraction workers and 64 retained jobs; capacity exhaustion
    returns `429`. Extraction has a 120-second deadline. Playlists over 1,000
    entries or 16 MiB of metadata fail explicitly and add nothing. Dynamic
    YouTube mixes (`RD…`) require a saved finite playlist instead
- `GET /queue/playlists/{job_id}`
  - returns `job_id`, canonical `url`, `status`, `title`, `added`, `skipped`,
    `queue_length`, `detail`, `expires_at` (Unix seconds), `action`,
    `effective_action`, `outcome`, and `playing_url`
  - statuses: `loading`, `adding`, `completed`, `failed`, `cancelled`.
    `skipped` counts known private/deleted placeholders and invalid entries;
    restrictions discovered only during playback use normal queue error handling
  - `added` is the number of imported entries still queued, excluding a video
    started immediately and any preserved interruption. Outcomes are `queued`,
    `playing`, `playback_failed`, or `superseded`. A failed first-video start
    retains all imported videos if no newer queue edit intervened; otherwise
    that newer edit wins and the job reports the actual remaining count
  - jobs and idempotency records remain in memory for one hour from creation;
    restart/expiry returns `404`. After an uncertain result or `404`, check the
    queue before intentionally starting a new import; never silently create a
    fresh request ID to retry an uncertain write
- `DELETE /queue/playlists/{job_id}`
  - cancels a loading import before it appends anything. Once `adding` starts,
    cancellation returns `409`; a completed import is not undone
  - shutdown retires loading imports and pending first-video resolution; old
    work cannot publish into a restarted service. Cancelling does not free the extraction slot until the
    bounded subprocess exits
  - playlist start/cancel use the normal optional bearer-token write guard;
    status remains an ordinary read

Automatic playlist detection for `/smart`, `/play_now`, and the enqueue aliases:

- `playlist_mode` defaults to `auto`. A real YouTube URL carrying a finite `list=`
  imports the entire playlist, including `watch?v=…&list=…` links. Mobile, music,
  short, embedded, and pasted `www` links are supported. Selected video, index,
  and timestamp do not change the playlist's starting point. Video URLs carrying
  a dynamic mix (`list=RD…`) fall back to the individual video in `auto` mode,
  while playlist-only mix links (`playlist?list=RD…`) or `playlist_mode: "playlist"`
  return `400`.
- Use `playlist_mode: "video"` to act on only the shared video; a playlist-only
  link cannot use that override. `"playlist"` explicitly requires a playlist.
  The web UI's individual-video buttons send `"video"` automatically.

- Optional UUID `request_id` binds the canonical playlist, requested action,
  and playback/preservation options. Reusing it with changed options returns
  `409`; an unchanged retry returns the existing job without starting playback
  or importing again. Smart's append/play decision is made once on acceptance.
- Existing phone clients that send only `{"url"}` work without an app update.
  Identical requests without IDs coalesce while in flight. After completion a
  new URL-only request is treated as an intentional re-share; reliable retries
  across a lost completed response require a persistent client-generated ID.
- Extraction failure leaves playback and queue untouched. Stop, Close, and newer
  Play commands supersede an older pending playlist start. Clear cancels pending
  additions/starts and empties the queue; if the first video has already begun
  loading, it finishes starting and its remaining queue is cleared.
- Completion and failure produce TV notifications. Existing phone builds may
  display `Sent` upon `202`; job status/TV notifications describe the eventual
  outcome. Native phone progress polling is a separate client feature.

- `GET /queue`
  - queue items include an opaque `queue_id` that remains stable while the
    item is reordered; use it for delayed or interactive mutations. IDs are
    assigned before insertion becomes visible; repeated entries have distinct
    IDs even when their URLs match
  - Plex items can include `year`, `subtitle`, `duration_sec` and
    `plex_video_height`. The height describes the selected source version
    in pixels. A transcode can be smaller. Older items may omit these fields.
- `POST /queue/remove`
  - preferred body: `{"queue_id": string}`; legacy `{"index": int}` remains
    supported
- `POST /queue/play`
  - preferred body: `{"queue_id": string}`; legacy `{"index": int}` remains
    supported
  - plays the queued item immediately, preserving current playback to the
    front of the queue (same semantics as `POST /history/play`); the item is
    consumed from the queue only when the play is accepted. A failed play is
    restored at its original position unless a newer queue mutation occurred;
    in that case the newer user decision wins
  - if Stop/Close or another Play supersedes resolution, returns `409` rather
    than reporting a successful play. The same guarded restoration applies;
    a concurrent queue Clear still wins
- `POST /queue/move`
  - preferred body: `{"queue_id": string, "to_queue_id": string}`; legacy
    `{"from_index": int, "to_index": int}` remains supported
- `POST /queue/dedupe`
  - Jellyfin items from different servers or media versions remain distinct.
- `POST /clear`
  - clears the queue and cancels pending playlist additions/starts

History endpoints:

- `GET /history`
  - Use the returned `history_id` for both actions below. Index-only
    requests remain supported. An ID takes precedence over any supplied
    index and a removed entry returns `409`. Refresh the list on conflict.
- `POST /history/play`
  - Send `{"history_id": "…"}` or the legacy `{"index": 0}`.
- `POST /history/requeue`
  - Send `{"history_id": "…"}` or the legacy `{"index": 0}`.
  - Both history actions use the server's saved item. For Plex, this keeps
    the catalog reference and any selected version and tracks. Avoid
    sending a history URL to `POST /enqueue`. Public URLs can omit
    credentials or contain only a placeholder.
- `POST /history/clear`

## Peer devices and queue transfer

Send what is playing, the queue, or any subset of both to another RelayTV
device on the same network. Peers are added by address and verified before they
are saved; nothing is discovered or added automatically.

Two gestures sit on top of these endpoints, differing only in what happens on
the sending device: **Send** gives the session away and stops here, **Copy**
leaves this device untouched. The payload is identical either way.

Devices found over mDNS are also reflected in `GET /discovery/status`, whose
`mdns.browse` block carries the same discovery state as advertising status.

Identity:

- `GET /peers/identity`
  - returns `{"device_id", "device_name", "base_url", "version"}`
  - anonymous and read-only by design: a device must be able to confirm what
    it is talking to before any token is exchanged
  - `device_id` is generated once into `/data/device_id`; set `RELAYTV_DEVICE_ID`
    only to pin an identity across cloned images

Registry:

- `GET /peers`
  - returns `{"device", "peers", "discovered", "discovery"}`
  - `discovered` lists devices seen over mDNS that are not saved yet, each
    `{"device_id", "device_name", "base_url", "version", "source", "last_seen_at"}`.
    Candidates are suggestions only — adding one is always an explicit action,
    and saved devices are filtered out by id or address
  - `discovery` reports `{"enabled", "active", "ttl_sec", "found", "last_error"}`
    so a client can tell "nothing found yet" apart from "discovery is not
    running". Browsing needs multicast and therefore host networking; on a
    bridged container `active` stays false
- `POST /peers`
  - body: `{"base_url", "name"?, "token"?, "verify"?}`
  - probes `GET /peers/identity` on the address first and refuses this device's
    own id, an already-registered device (`409`), a URL with embedded
    credentials, and any scheme other than http/https
  - `token` is the peer's `RELAYTV_API_TOKEN`, needed only when that device
    requires one. It is stored in the mode-0600 peer file, never in
    `settings.json`, and never returned by any endpoint: peer payloads carry
    `has_token` instead
- `PATCH /peers/{peer_id}`
  - body: `{"name"?, "base_url"?, "token"?}`; an empty `token` clears it
- `DELETE /peers/{peer_id}`
- `POST /peers/probe`
  - body: `{"base_url", "token"?}`
  - tests an address without saving it; returns
    `{"online", "error", "device_id", "device_name", "version", "is_self"}`
- `POST /peers/{peer_id}/probe`
  - probes a saved peer and folds the result into its record
    (`last_seen_at`, `last_ok_at`, `last_error`)

Send:

- `POST /peers/{peer_id}/send`
  - body: `{"mode": "append"|"replace"|"move", "queue_id"?, "queue_ids"?,
    "index"?, "indexes"?}`
  - omit all selectors to send the whole queue. `indexes` sends just those
    queue positions, in queue order; `index` is the older single-item form and
    still works. New clients should use the stable id forms so a selection
    cannot move onto another item. An explicit empty selector list is a `400`,
    not a no-op; an unknown id is a `409`, and an out-of-range position is a
    `400` before anything is sent
  - `append` and `replace` are copies: the sending device keeps its queue.
    `move` gives up ownership — it imports as `append` on the peer and then
    drops the sent items locally, but only after the peer confirms the import,
    so a transfer that fails in transit loses nothing. Unselected items stay.
    A `move` response adds `{"moved": true, "local_queue_length"}`
  - `move` drops only what the peer **accepted**, matched atomically by stable
    queue ID when the response arrives, never by position or URL. Accepted
    entries are removed even if reordered; already-removed entries are ignored.
    Rejected items, items that could not travel (IPTV, Plex, or credentialed RTSP), and unsent entries
    (including duplicates of a sent URL) stay local. Per-item results are
    correlated in request order and must echo the submitted URL; missing,
    reordered, or malformed results remain local. If a peer reports no per-item
    results and its `accepted` count does not cover everything sent, nothing is
    dropped locally
  - the browser always submits the displayed selection explicitly, including
    when all displayed items are selected; additions after submission are not
    included. Omitting selectors remains supported for other API clients
  - returns `{"sent", "accepted", "rejected", "queue_length", "peer", "mode"}`
  - IPTV, Plex, and credentialed RTSP items are reported in `rejected`, not
    sent. IPTV stream URLs may carry credentials anywhere in the path; Plex
    references are encrypted for the sending device's linked account and
    selected server; credentialed RTSP URLs report
    `"rtsp_credentials_stay_on_this_device"` while unauthenticated LAN RTSP
    relays travel normally
- `POST /peers/{peer_id}/handoff`
  - body: `{"queue_ids"?, "indexes"?, "keep_local"?}`; an empty body (or none)
    hands over the current playback plus the whole queue and stops here
  - `queue_ids` (preferred) or `indexes` restrict which queue items travel with
    the session; the rest stay here and this device advances into them instead
    of going idle
  - `keep_local` sends exactly the same payload but skips every local teardown,
    so both devices play the same thing from the same position. This is the UI's
    **Copy**; it defaults to `false` so an unasked-for handoff still moves the
    session rather than duplicating it
  - `409` when nothing is playing. IPTV, Plex, and credentialed RTSP sessions
    cannot be handed off: IPTV streams come from a local catalog the peer does
    not have, Plex references are bound to the sending device's account and
    server, and inline RTSP credentials stay on the originating device
    (unauthenticated LAN RTSP relays can still hand off)
  - ordering is deliberate — playback stops locally only after the peer reports
    it took over, so a failed handoff leaves this device playing
  - without `keep_local` the local session is cleared, not closed: the session
    moved to the peer, so this device returns to idle with nothing to resume
    rather than showing the item it gave away
  - local teardown is conditional on the captured playback generation still
    being current. If another Play or Stop/Close intervenes, the peer keeps
    what it received but the replacement local state is untouched and
    `local_stopped` is `false`. Otherwise any remaining local queue entries
    become eligible for normal autoplay after teardown
  - returns `{"playing", "resume_pos", "sent", "accepted", "rejected",
    "queue_length", "local_stopped", "local_queue_length", "kept_local", "peer"}`

Receive:

- `POST /queue/import`
  - body: `{"items": [{"url", "title"?, "thumbnail"?, "channel"?, "duration"?,
    "provider"?}], "mode": "append"|"replace", "from": {"device_id", "name",
    "base_url"}?}`
  - a write endpoint, so it is covered by `RELAYTV_API_TOKEN` when set
  - items are references, not recipes: the receiving device re-resolves each
    URL with its own provider configuration, cookies, and quality policy, and
    only the listed display hints are carried over. Resolved stream URLs and
    provider tokens are sender-scoped and never travel
  - per-item outcomes come back in `results` as
    `{"url", "title", "accepted", "reason"}`, so a partial import reports
    honestly instead of failing the whole request
  - imported items record `peer_origin` (`{"device_id", "name"}`) and are never
    auto-forwarded to another peer
  - `provider: "upload"` marks media the sending device hosts itself; the
    receiver streams it over HTTP from that device and marks the item
    `peer_hosted` so local upload resolution stays out of the way
- `POST /queue/handoff`
  - body: `{"now_playing": {…item…}, "resume_pos"?, "items": [{…item…}], "from"?}`
  - items use the same shape and rebuilding rules as `/queue/import`
  - this device starts playing `now_playing` at `resume_pos`, then imports the
    rest of the queue. Playback is taken over first on purpose: if it cannot
    start, the error propagates and the queue is not imported, so the sending
    device keeps both its playback and its items
  - whatever was playing here is preserved to the front of the queue rather
    than discarded, so a handoff never destroys the receiver's own session
  - returns `{"playing", "now_playing", "accepted", "results", "queue_length",
    "queue"}`

## Notifications and overlay delivery

Notification entrypoints:

- `POST /overlay`
- `POST /toast`
- `POST /notify`

`/toast` and `/notify` are aliases of `/overlay`.

Overlay request body:

- `title?`
- `text?`
- `duration?`
- `position?`
- `style?`
- `image_url?`
- `level?`
- `icon?`
- `link_url?`
- `link_text?`

Overlay responses include:

- `ok`
- `duration_ms`
- `position`
- `style`
- `visual_runtime_mode`
- `notification_strategy`
- `notifications_available`
- `notifications_reason`
- `overlay_subscribers`
- `notifications_deliverable`
- `delivery_mode`
- `delivery_outcome` reports `delivered` for a handoff to the runtime or a
  connected client, `accepted` for a toast held until a surface connects,
  or `unavailable` when neither path was available. Handoff does not confirm
  that a user saw the toast. During desktop startup RelayTV retains up to eight
  recent toasts for at most 15 seconds. Disabling notifications clears them.
- `native_qt_idle_deprecated`
- `native_qt_idle_status`
- `native_qt_idle_override_enabled`
- `native_qt_toasts_deprecated`
- `native_qt_toasts_status`
- `native_qt_toasts_override_enabled`

`POST /overlay` returns `503` in headless runtime when notifications are unavailable.

Notification/runtime introspection:

- `GET /notifications/capabilities`
  - includes native Qt idle/toast deprecation and override-only metadata

### DRM/KMS notifications

For `drm-qt`, the default on DRM/KMS consoles, `/runtime/capabilities` reports
`drm_qt=true`, `visual_runtime_mode=qt_shell` and
`notification_strategy=overlay`. The web overlay receives notifications.
Reasons for unavailable delivery include `qt_shell_unavailable` and
`idle_notifications_disabled`. The settings API exposes `video_mode=drm`
and rejects conflicting video modes while preserving the saved preference
for a later desktop install.

When mpv drives the display directly, RelayTV reports `visual_runtime_mode=drm`
and `notification_strategy=mpv_osd`. The `notifications_deliverable` flag
checks for an eligible player and socket without contacting mpv. No WebSocket
or SSE subscriber is required. A successful request reports
`delivery_mode=mpv_osd` when the player accepts the message.

```sh
curl -X POST http://127.0.0.1:8787/notify -H 'Content-Type: application/json' \
  -d '{"title":"Front door","text":"Someone rang the bell","icon":"camera","position":"top-right","duration":5}'
```

- Notifications appear over playing or paused video and the enabled idle
  splash. A missing player returns HTTP 503 with `mpv_osd_unavailable`.
  A failed or timed-out handoff returns HTTP 503 with
  `mpv_osd_delivery_failed`. During startup the socket can exist before the
  renderer is ready. RelayTV does not replay a timed-out message.
- Up to four toasts stack at the latest requested position. Use `top-` or
  `bottom-` with `left`, `center` or `right`. Duration is limited to 0.25–30
  seconds. The renderer uses the TV locale and its own styling. CSS and
  interactive links are ignored.
- The idle splash can keep a QR code for the phone remote in the bottom
  right. Set `idle_qr_enabled` and `idle_qr_size` (96–280, default 168)
  in `/settings`. Changes apply while idle. The code uses the advertised
  IP address and server port to open `/ui` without embedding credentials.
  It is hidden if no usable address is available or playback starts.
- The QR code has its own space and uses no notification slot.
  Bottom-right notifications stack above it. On very small displays the
  code temporarily hides if even one compact notification cannot fit.
  Turning off `idle_notifications_enabled` leaves the QR setting intact.
- For artwork, send a RelayTV `/thumbs/<id>.jpg` path, the exact HTTP(S) URL
  of an already cached thumbnail (up to 8,192 characters), or a base64 JPEG
  or PNG data URL up to 2 MiB decoded. The renderer centers and crops
  the image to 16:9 below the text, like the web overlay. Large cards can
  leave room for fewer than four notifications. The newest ones stay visible.
  Uncached URLs cause no network request. Missing or disabled artwork falls
  back to an icon.
- “Added to queue” notifications wait up to two seconds for a thumbnail
  already being cached. The queue request returns without waiting for artwork.

### Advanced X11 overlay runtime endpoints

- `GET /x11/overlay`
- `WEBSOCKET /x11/overlay/ws`
  - preferred versioned toast stream; requires `relaytv.realtime.v1`
- `GET /x11/overlay/events`
  - compatible Server-Sent Events fallback for X11 overlay clients
- `POST /x11/overlay/client_state`
  - body: `{"state", "reason"?, "client_event"?, "client_reason"?, "active_toasts"?}`
- `POST /x11/overlay/dismiss` (no body): the red × on interactive displays.
  Saves `idle_dashboard_enabled=false`, closes active playback with the
  resume and queue behavior of `POST /close`, and returns to the desktop
  (black screen on DRM-Qt). Re-enable the dashboard through `POST /settings`.
  A settings save failure returns `500` before closing the display.
  - Returns `ok`, `idle_dashboard_enabled`, `closed_playback`, `resume_available`,
    `position`, and `status` (`idle`, `closed`, or `superseded` if newer playback won).
  - Normal write authentication applies (Bearer token when configured,
    trusted LAN otherwise). Managed displays can also send a per-display
    `X-RelayTV-Dismiss-Token` from loopback for this POST only. RelayTV
    revokes the token on teardown and rotates it on launch. The overlay
    heartbeat token cannot authorize dismissal. Cross-site write checks still apply.
- `GET /x11/host_urls`

The embedded overlay automatically selects WebSocket, then SSE. Playback-state
visibility polling remains separate, and client delivery telemetry continues
through `/x11/overlay/client_state`. These X11 endpoints are not the primary
native Qt control surface.

### Qt playback controls

Both the snapshot GET and the command POST require authorization, even when
other LAN reads and writes are open. The shell can send its
`X-RelayTV-Control-Token` only from loopback. When `RELAYTV_API_TOKEN` is
configured, `Authorization: Bearer <operator-token>` also works remotely.
Dismiss and heartbeat tokens grant no playback access. The shell reads its
capability from a private mode-0600 file and bypasses proxies and redirects.
Success and error responses disable storage and caching.

`GET /x11/overlay/playback_controls` reads cached session and engine data.
The snapshot includes `ok`, an opaque `playback_generation`, `state`, `playing`,
`paused`, `has_video`, `position`, `duration`, `clock_offset`, `clock_projected`,
`seekable`, `live`, `can_skip_relative`, `dvr`, `queue_length`, `has_next`,
`audio_tracks`, `subtitle_tracks`, `audio_count`, `subtitle_count`,
`subtitle_state` and `needs_discovery`. Times are in seconds. Projected clocks
already include the Plex offset. Seekable live windows span `buffer_start`
through `live_edge`. Track rows include `id`, `label`, `selected` and `is_off`.
The synthetic Off row is excluded from the subtitle count. On first reveal,
the Qt dock requests `?discover_tracks=1` when `needs_discovery` is true.
It retries once on a later poll and can try again on the next reveal.
Concurrent requests share a single Jellyfin
or Emby catalog lookup. The ordinary GET never contacts a provider.

`POST /x11/overlay/playback_control` accepts JSON with the snapshot's
`playback_generation`, an `action` and the corresponding fields below.

| Action | Additional fields |
| --- | --- |
| `toggle_pause` | Send the desired `paused` boolean. Omitting it toggles. |
| `seek` | Relative `sec` from −3600 through 3600 |
| `seek_abs` | Absolute `sec` of zero or more |
| `live`, `next` | None |
| `select_audio` | Nonnegative integer `track_id` from the snapshot |
| `select_subtitle` | Either a nonnegative integer `track_id` or `off: true` |

Success returns `ok`, `action` and the resulting `playback_generation`, plus
`paused`, `position`, `ack_observed` or `ack_reason` when available. Track choices
apply to this item only. On HTTP 409 with `detail` equal to `superseded`, discard
the old command and refresh. If `ack_reason` is `control_pending`, wait for
telemetry to confirm the pause state or playlist advance. Never replay a timed-out command.
With an empty RelayTV queue, the TV `next` action can advance an independent
mpv playlist. While confirmation is pending, `has_next` is false. These items
have opaque references in history. Their private paths cannot be restored from disk.

## Runtime status and diagnostics

- `GET /status`
  - full server-authoritative runtime state
- `GET /playback/state`
  - compact fast playback-state endpoint for the web UI
- `GET /runtime/capabilities`
  - backend/runtime capability snapshot
  - `video_profile.hardware_decode` reports the tested `backend`, `status`,
    `cached` flag and `codecs` map. A missing codec is untested. A true value
    means mpv used hardware for the local sample. A false value means the
    sample did not verify hardware decoding.
  - `verified` and `partial` mean all or some tested samples passed. Other
    states are `failed`, `pending`, `disabled` (manual selection) and
    `unavailable`. VA-API reports its selected `render_node`. The live
    decoder is reported separately in `hwdec_current`. The top-level
    `av1_hwdec` flag stays boolean. Inside `video_profile`, a manual decoder
    choice or incomplete probe can leave `av1_hwdec` unknown (`null`).
- `GET /tv/status`
  - `cec_monitor_enabled` is the effective monitor setting, including
    environment overrides. Check `cec_controller.availability.available`,
    `running` and the registered `logical_addr` before offering controls.
    These are independent of the TV's last known power or selected input.
    Use `cec_controller.effective_phys_addr` for RelayTV's input. It
    accounts for `RELAYTV_CEC_PHYS_ADDR` when the operator overrides the
    detected `phys_addr`.
  - `tv_power_fresh` and `active_source_fresh` indicate whether each report
    is under 30 seconds old and still valid. Sending an input command
    invalidates the previous source report. A power command invalidates
    both reports until the TV or another source supplies new evidence.
    `tv_idle_remaining_sec` is a countdown in whole
    seconds, or `null` while no standby countdown is running.
  - `tv_power_state` and `active_source_phys_addr` are the latest HDMI-CEC
    observations. Their independent ages in seconds are `tv_power_age_sec`
    and `active_source_age_sec`. Unknown ages are `null`. A TV Set Stream Path
    request can supply a path with a null age. Require `active_source_fresh`
    for a recently confirmed selection. Losing the controller
    clears both observations. Reading status sends no TV command.
  - `cec_controller.availability` includes detected ports, `selected_adapter`
    (empty for automatic selection), the libCEC argument `client_port` and
    probe errors. The controller reports
    `logical_addr`, `phys_addr`, `last_decision`, `last_decision_ts`,
    `last_command_state`, `last_wake_tx`, `last_feature_abort` and `last_error`.
    A decision records what RelayTV intended. A transmitted frame alone cannot
    establish the TV's resulting power state.
- `POST /tv/command`
  - Send a JSON object with an `action` of `wake`, `standby`, `volume_up`,
    `volume_down`, `mute`, `select_input` or `refresh`. Volume commands go to
    the TV. Mute toggles the TV's mute state. Refresh asks for power and
    active source asynchronously. Read `/tv/status` for the latest replies.
  - Only input selection requires a second field. For HDMI 2, send
    `{"action":"select_input","physical_address":"2000"}`. Use four hex
    digits with trailing zero padding, e.g. `2100` for 2.1.0.0. The root
    `0000`, unregistered `ffff`, invalid topologies and extra fields fail validation.
  - To request power from a contextual idle shortcut, include the boolean
    `"shortcut":true` with `wake` or `standby`. The server rechecks idle or
    closed playback, an empty queue, no pending transition and fresh CEC
    reports before writing. Wake needs reported standby. Standby needs
    reported On and RelayTV's input. An unavailable shortcut returns
    `409 cec_shortcut_unavailable`. Refresh the UI and let the user decide
    again. Never retry a rejected shortcut as an explicit command.
    The flag defaults to false for manual controls and integrations.
  - A successful response such as `{"ok":true,"action":"wake"}` confirms
    submission to the registered controller. The TV can ignore the request.
    Invalid bodies return 422. An inactive monitor or a changed controller
    returns 409. Unavailable hardware or failed submission returns 503.
- `GET /tv/traffic`
  - Returns `{"frames":[{"ts":1700000000.25,"direction":"rx","frame":"01:90:00"}]}`.
    Up to 100 observed control frames are kept in memory, oldest first.
    Times are Unix seconds. Directions are `rx` (received) and `tx` (sent).
    Registration loss clears the history. Vendor payloads, device names
    and numeric remote keys are excluded. Responses use `Cache-Control: no-store`.
    Supply the bearer token when configured.
- `GET /devices`
  - discovered device/runtime capability helpers
- `GET /discovery/status`
  - mDNS discovery status

## Settings and configuration

- `GET /settings`
  - returns a UI-safe settings view (including `locale` and `clock_format` for
    the TV display)
  - secrets are masked; configured-state flags are exposed instead
- `POST /settings`
  - partial settings update
  - request body supports the current `SettingsReq` fields, including:
    - `device_name`
    - `locale` (`auto` or a validated BCP-47 tag such as `en`, `es`, `de`,
      `pt-BR`, `ja`, `ar`; sets the shared TV display language for native Qt
      idle/toasts, `/idle`, `/x11/overlay`, and server-originated TV toasts
      without changing per-browser `/ui` language overrides)
    - `clock_format` (`auto | 12h | 24h`; controls TV idle clock formatting)
    - `video_mode`
    - `drm_connector`
    - `drm_mode`
    - `audio_device`
    - `quality_mode` (`auto_profile` or `manual`)
    - `quality_cap` accepts a height string of `360`, `480`, `720`, `1080`,
      `1440` or `2160`. An empty string clears this setting.
    - `ytdlp_format` sets the manual selector. A nonempty provider override
      such as `YTDLP_FORMAT_TWITCH` takes precedence.
    - `youtube_cookies_path`
    - `youtube_use_invidious`
    - `youtube_invidious_base`
    - `ytdlp_auto_update_enabled`
    - `audio_lang` (empty for original/auto, or a comma-separated priority list
      of up to 8 BCP-47 / ISO-639-1 / ISO-639-2 language tags such as `ja,en`;
      sets household default audio preference for direct `mpv` streams via
      `--alang` and is inherited by Unified Browse, Jellyfin/Emby, and Plex
      unless overridden per source or per play; `RELAYTV_AUDIO_LANG`)
    - `sub_lang` (empty for default/off, `off` to explicitly disable subtitles
      across all sources, or a comma-separated priority list of up to 8
      language tags such as `en,es`; drives direct `mpv` `--slang` / `--sid=no`
      and is inherited by Unified Browse, Jellyfin/Emby, and Plex unless
      overridden; `RELAYTV_SUB_LANG`).
      **Behavior change in v0.14.0:** `no` is the ISO-639-1 tag for Norwegian
      and selects Norwegian subtitles; up to v0.13 it turned subtitles off. Use
      `off` to disable subtitles. Stored `no` values are not migrated, because
      they may mean either; RelayTV logs a startup warning while `sub_lang` or
      `jellyfin_sub_lang` is exactly `no`. Use `nor` to keep Norwegian without
      the warning
    - `cec_enabled`
    - `tv_takeover_enabled` controls automatic TV actions on Play, Share and
      explicit Resume. Internal reloads and automatic queue advancement skip them.
    - `tv_takeover_mode` accepts `wake_and_switch` (default), `wake_only` or
      `switch_only`. Changes apply live and preserve the enable switch.
      RelayTV skips a satisfied action only when the relevant power or input
      reports are under 30 seconds old. Combined mode requires both.
    - `tv_pause_on_input_change`
    - `tv_auto_resume_on_return` applies only to a confirmed CEC pause on the
      same playback and controller connection. A manual pause cancels it.
    - `tv_poll_interval_sec` is an integer from 10 to 300, or 0 (default, off).
    - `tv_idle_standby_min` is an integer from 1 to 240, or 0 (default, off).
      This timer also requests status while idle to confirm the TV is on
      the RelayTV input. See [TV controls](CEC.md#idle-standby).
    - `tv_remote_enabled` is `"1"` or `"0"` (default, off).
    - `tv_remote_mapping` accepts button names `play`, `pause`, `play_pause`,
      `stop`, `rewind`, `fast_forward`. Map each to `play`, `pause`, `toggle`,
      `stop`, `seek_back`, `seek_forward` or `none`. Partial maps update only
      supplied buttons. An empty object restores all defaults. For example,
      `{"tv_remote_enabled":"1","tv_remote_mapping":{"stop":"none"}}` enables
      the remote and ignores Stop.
    - `volume`
    - `idle_dashboard_enabled`
    - `idle_notifications_enabled`
    - `idle_qr_enabled`
    - `idle_qr_size`
    - `idle_panels`
    - `weather`
    - `uploads`
    - `iptv_enabled`
    - `jellyfin_enabled`
    - `jellyfin_server_url`
    - `jellyfin_api_key` (write-only; blank preserves the stored key)
    - `jellyfin_auth_mode` (`shared_api_key | user_login`)
    - `jellyfin_username`
    - `jellyfin_password`
    - `jellyfin_user_id`
    - `jellyfin_audio_lang` (optional Jellyfin/Emby audio override; accepts a
      comma-separated language priority list; leave empty to inherit `audio_lang`)
    - `jellyfin_sub_lang` (optional Jellyfin/Emby subtitle override; accepts
      `off` or a comma-separated language priority list; leave empty to inherit
      `sub_lang`; `no` means Norwegian, not off, as described for `sub_lang`)
    - `jellyfin_playback_mode`
    - `jellyfin_cast_watch_attribution` (`initiating_user | off`; defaults to
      `initiating_user`; controls whether shared API-key casts mirror watch
      state to `/Users/{userId}/PlayingItems/{itemId}`)
    - `jellyfin_server_type` (`jellyfin | emby`; normally set by server-type
      detection, not by hand)
    - `plex_enabled`
    - `plex_server_machine_id`
    - `plex_playback_mode` (`auto | direct | transcode`)
    - `plex_max_bitrate` (`0 | 4000 | 8000 | 12000 | 20000`; kilobits per
      second, with `0` meaning original quality)
    - `seerr_enabled`
    - `seerr_server_url`
    - `seerr_api_key` (write-only; an empty value preserves the stored key)
    - `seerr_api_key_clear` (explicitly clears the stored key)
    - `seerr_shared_requests_enabled` (compatibility boolean normalized into `seerr_request_mode`)
    - `seerr_request_mode` (`disabled | shared_admin | caller_session`)
    - `seerr_request_user_id` (optional shared-mode attribution)
    - `apply_now`
  - supports `apply_now` for settings that can be applied live
  - response includes:
    - `ok`
    - `playing`
    - `apply_now`
    - `apply_performed`
    - `apply_succeeded`
    - `settings`
    - `now_playing`
    - `live_applied`
    - `live_apply_failed`
    - `restart_sensitive_pending`
    - `restart_recommended`
  - idle visual settings are applied live when playback is idle:
    - enabling `idle_dashboard_enabled` starts the idle dashboard immediately
    - with `idle_dashboard_enabled` false and `idle_notifications_enabled`
      true, desktop notifications on X11 or Xwayland pass clicks and scrolling
      through to the underlying app and leave keyboard focus unchanged by
      default. If the overlay is unavailable the desktop stays accessible
    - disabling both idle dashboard and idle notifications stops idle visual
      surfaces and returns control to the desktop/session background. In
      `drm-qt` the shell retains the display and shows black

Upload settings shape:

```json
{
  "uploads": {
    "max_size_gb": 5,
    "retention_hours": 24
  }
}
```

Upload setting bounds:

- `max_size_gb`: `0.25` to `500`
- `retention_hours`: `1` to `2160`

YouTube cookie helpers:

- `POST /settings/youtube/cookies`
  - body: `{"cookies_text", "filename"?}`
  - stores a Netscape-format cookies file and updates `youtube_cookies_path`
  - responses mask the stored path and expose `youtube_cookies_configured`
- `POST /settings/youtube/cookies/clear`
  - removes RelayTV's uploaded cookies file when it owns that path and clears
    `youtube_cookies_path`

When YouTube cookies are configured, RelayTV passes them to yt-dlp and avoids
yt-dlp client fallbacks that do not support cookie auth.

## Unified multi-server browse API

Aggregates all connected Jellyfin, Emby, and Plex servers into a single browse
experience with latency-based cross-server deduplication (selecting the lowest
measured `latency_ms` copy while merging `resume_pos` and metadata across
duplicates).

- `GET /browse/status`: summary of configured/active servers and best latency
- `GET /browse/servers`: list configured primary and custom servers (sorted by latency)
- `POST /browse/servers`: add or update a custom Jellyfin, Emby, or Plex server
- `DELETE /browse/servers/{server_id}`: remove a custom server
- `POST /browse/servers/probe`: probe one (`{"server_id"?}`) or all enabled servers and record `latency_ms`
- `GET /browse/home`: unified dashboard rows (`recently_added_movies`, `recently_added_tv`, `continue_watching_movies`, `continue_watching_tv`)
- `GET /browse/search`: cross-server deduplicated search (`q`, optional `limit`, `refresh`)
- `GET /browse/movies`: merged and deduplicated movies catalog (`sort`, `limit`, `start`, `starts_with`, `refresh`)
- `GET /browse/tv/series`: merged and deduplicated TV series catalog
- `GET /browse/tv/series/{series_id}/seasons`: merged seasons across servers carrying the series
- `GET /browse/tv/series/{series_id}/episodes`: deduplicated episodes (`season_number` or `season_id`)
- `POST /browse/tv/series/{series_id}/play_all`: start the first episode and queue the rest.
  Clear cancels remaining additions, including an episode lookup already in flight;
  a completed partial import reports `cancelled: true` and its `queued_count`.
  Cancellation before the initial playback action returns `409`.
- `GET /browse/item/{item_id}`: normalized detail view with merged duplicate resume/metadata overlay
- `GET /browse/item/{item_id}/adjacent`: previous/next episode lookup
- `GET /browse/artwork/{server_id}?path=...`: credential-safe artwork proxy for
  Jellyfin, Emby, and custom Plex servers. Browse JSON uses these local artwork
  references and strips private playback fields and URL credentials. Jellyfin/Emby
  proxy paths are limited to item Primary/Backdrop images and optional image tags;
  credentials are sent only in upstream headers. Redirects, non-image responses,
  and images larger than 16 MiB are rejected.
  The catalog UI adds `&optional=true` to handle upstream Jellyfin or Emby
  image responses of `404` or `500` as missing artwork. The proxy returns
  `204` with `X-RelayTV-Artwork: unavailable` and the client tries another
  image or a placeholder. Other callers retain the original error responses.
- `GET /browse/stream/{server_id}?path=...&exp=...&sig=...`: loopback-only (`403`
  off loopback), HMAC-signed media stream proxy for custom Plex servers
- `POST /browse/action`: execute `play_now`, `resume`, `play_next`, or `play_last` on a unified `item_id`

## Plex integration and browse API


The current implementation exposes Plex account linking, server setup,
personal-library browsing, direct playback, and server transcoding. See
[Plex operations](PLEX_OPERATIONS.md). All responses on these routes use
`Cache-Control: no-store`; account and server tokens are never returned.

- `GET /integrations/plex/status`: enabled, linked-account, selected-server,
  and most recent connection-test status
- `POST /integrations/plex/auth/start`: starts a browser-bound Plex PIN/JWK
  flow and returns an opaque flow ID plus the official Plex authorization URL
- `POST /integrations/plex/auth/poll`: checks a flow ID after approval
- `POST /integrations/plex/auth/cancel`: cancels an in-flight flow
- `POST /integrations/plex/disconnect`: removes local Plex account and server
  credentials; returns `409` while Plex is actively playing
- `GET /plex/servers`: returns sanitized directly reachable Plex servers for
  the linked account
- `POST /integrations/plex/server`: selects and identity-checks a server by
  machine ID; changing servers while Plex is actively playing returns `409`
  so the current direct relay or transcode is not invalidated
- `POST /integrations/plex/test`: probes the saved server and reports its PMS
  version
- `GET /plex/home`: returns normalized video rows from the selected server;
  optional `limit` is bounded to 1–50 items per row
- `GET /plex/libraries`: returns movie and TV library sections
- `GET /plex/libraries/{library_id}/items`: paged library contents; supports
  `start`, a `limit` bounded to 1–100, and `sort=title|added|year|rating`
- `GET /plex/search`: searches the selected server; requires `q` and accepts a
  `limit` bounded to 1–100
- `GET /plex/items/{item_id}`: normalized movie, show, season, or episode detail
- `GET /plex/items/{item_id}/children`: paged seasons for a show or episodes
  for a season
- `GET /plex/artwork/{asset_id}`: credentialed artwork proxy; returns an image
  with private no-store caching and content sniffing disabled
- `POST /plex/items/action`: accepts an encrypted `item_id` and
  `command=play_now|resume|play_next|play_last`; immediate actions start the
  item and queue actions store a durable Plex reference. An optional encrypted
  `version_id` selects one of the item's advertised accessible media parts.
  Optional encrypted `audio_id` and `subtitle_id` values select tracks that
  the chosen version advertises; RelayTV revalidates both against that version.
- `GET /plex/stream/{stream_id}`: loopback media relay used by the player;
  forwards a single byte range for direct playback or a session-bound Plex
  Matroska transcode. Transcode credentials, item paths, and session parameters
  remain inside the encrypted stream reference.

Library, item, artwork, and media IDs are authenticated encrypted references
bound to the linked account and selected server. A reference stops resolving
after either changes. Upstream Plex paths and credentials are neither exposed
to nor accepted from browser callers. Persistent queues and history keep the
encrypted item reference and resolve a fresh media part at playback time; a
temporary relay URL is never written as the durable source.

`plex_playback_mode=auto|direct|transcode` and
`plex_max_bitrate=0|4000|8000|12000|20000` are stored with ordinary settings.
Automatic mode asks PMS for a media decision, prefers direct playback when the
selected version matches RelayTV's measured decoder, AV1, and display-height
profile, and uses a single-stream HTTP transcode otherwise. A nonzero bitrate
cap participates in Automatic and
Transcode decisions; zero means original quality. Direct mode bypasses media
decisions and the cap. Transcode mode
requires PMS conversion and fails before the active playback transition when
PMS cannot prepare it. Resume offsets are sent to PMS in seconds. RelayTV owns
the transient session and stops it on disconnect, playback stop/replacement,
natural end, or application shutdown. An explicit audio or subtitle choice
uses PMS conversion so the result behaves consistently across RelayTV player
backends; subtitles are burned into the converted video. Direct mode rejects
an explicit track choice with a clear client error. When no explicit per-play
`audio_id` or `subtitle_id` is supplied, Plex inherits household `audio_lang`
and `sub_lang` priority lists automatically: in `auto` and `transcode` modes,
matching part streams are selected in priority order; in `direct` mode, RelayTV
omits transcode-only track IDs so `direct` playback never raises
`plex_track_requires_transcode` and lets `mpv` apply `--alang`/`--slang`
directly on the stream. `/seek` and `/seek_abs`
restart an active Plex remux/transcode at the requested PMS time offset while
preserving the queue and selected version/tracks; direct Plex files retain the
ordinary player byte-seek path.

Plex account-link, server-selection, and playback writes use the normal
optional `RELAYTV_API_TOKEN` guard. Browse routes are read-only.

## Jellyfin integration and browse API

Integration status and operator helpers:

- `GET /integrations/jellyfin/status`
  - includes secret-safe cast watch-state attribution diagnostics:
    `cast_watch_attribution_mode` (`initiating_user | off`),
    `active_cast_user_attributed` (`bool`), and `last_user_watch_sync_ok`
    (`bool | null`), without exposing raw user IDs or usernames
- `POST /integrations/jellyfin/catalog/cache_clear`
- `POST /integrations/jellyfin/connect`
- `POST /integrations/jellyfin/disconnect`
- `POST /integrations/jellyfin/register`
- `POST /integrations/jellyfin/command`
  - HTTP ingress ignores arbitrary `ControllingUserId` overrides unless they
    match the already-configured local `catalog_user_id` (`preferred` or
    `authenticated`)
- `POST /integrations/jellyfin/heartbeat`
- `GET /integrations/jellyfin/progress_snapshot`
- `POST /integrations/jellyfin/stopped`
- `GET /integrations/jellyfin/stopped_snapshot`

Legacy compatibility endpoint:

- `POST /integrations/jellyfin/push`
  - deprecated legacy Jellyfin plugin ingress
  - returns `410 Gone`

Native Jellyfin browse/detail endpoints:

- `GET /jellyfin/home`
- `GET /jellyfin/search`
  - query: `q`, optional `limit`, optional `refresh`
- `GET /jellyfin/movies`
- `GET /jellyfin/tv/series`
- `GET /jellyfin/tv/series/{series_id}/seasons`
- `GET /jellyfin/tv/series/{series_id}/episodes`
- `POST /jellyfin/tv/series/{series_id}/play_all`
- `GET /jellyfin/item/{item_id}`
- `GET /jellyfin/item/{item_id}/adjacent`
- `GET /jellyfin/audio/options`
- `POST /jellyfin/audio/select`
  - body: `{"index": int}`
- `GET /jellyfin/subtitle/options`
- `POST /jellyfin/subtitle/select`
  - body: `{"index": int}` where `-1` turns subtitles off
- `POST /jellyfin/action`
  - item play command wrapper (`play_now`, `play_next`, `play_last`, `resume`)

## Seerr integration, discovery, and request API

RelayTV supports Seerr `3.1.0` and newer (development baseline: `3.4.1`). The
integration is disabled by default. See [Seerr operations](SEERR_OPERATIONS.md)
for setup, request-identity choices, and troubleshooting.

Integration status and operator helpers:

- `GET /integrations/seerr/status`
  - returns only sanitized configuration, reachability, version,
    media-server, request-mode, and caller-session state
  - never returns the Seerr API key, upstream cookie, flow secret, or raw user
    record
- `POST /integrations/seerr/test`
  - validates the configured origin and active authentication strategy
- `GET /integrations/seerr/users`
  - returns sanitized `id`, `display_name`, and `username` values for the
    operator-controlled shared-mode attribution selector

Caller-specific session endpoints:

- `POST /integrations/seerr/session/quick-connect`
  - starts Jellyfin Quick Connect and returns an approval `code`, opaque
    RelayTV `flow_id`, and expiry
- `POST /integrations/seerr/session/quick-connect/complete`
  - body: `{"flow_id": "..."}`
  - returns `pending: true` until approved; after approval, sets an `HttpOnly`,
    `SameSite=Strict` RelayTV session cookie
- `GET /integrations/seerr/session`
  - returns caller connection state, sanitized identity, and remaining lifetime
- `POST /integrations/seerr/session/logout`
  - retires the in-memory session and clears the browser cookie

Caller sessions last at most 12 hours, are bound to the configured Seerr
origin, and do not survive a RelayTV restart. They are available only in
`caller_session` mode and require Seerr to use Jellyfin as its media server.

Discovery and request endpoints:

- `GET /seerr/discover`
  - query: `section=trending|movies|tv`, optional `page` (`1` to `500`),
    optional `language`
- `GET /seerr/search`
  - query: `query` (1 to 200 characters), optional `page` (`1` to `500`),
    optional `language`
- `GET /seerr/item/{media_type}/{media_id}`
  - `media_type`: `movie | tv`; `media_id`: positive TMDB ID; optional
    `language` query parameter
  - `playback_available` is true only after an exact active-server Jellyfin
    type and TMDB-provider-ID match
- `GET /seerr/requests`
  - query: `take` (`1` to `100`), `skip`, an allowlisted `filter`, and optional
    `language`
  - returns sanitized request state plus recognizable title, year, rating, and
    proxied artwork metadata when Seerr detail lookup succeeds

Catalog and request-enrichment read routes resolve the active controller
language using the same precedence chain as `/ui`: explicit `?language=` query
parameter, `relaytv_lang` cookie, `Accept-Language` header, configured device
`locale` (when not `auto`), and `en` fallback. Tags are normalized to allowlisted
Seerr/TMDB `^[a-z]{2}(?:-[A-Z]{2})?$` codes (such as `en`, `es`, `de`, `fr`,
`pt-BR`, `ja`, `pl`, `ar`, `he`, `zh-CN`, `zh-TW`; invalid inputs fall back to
`en`), and cached `/seerr/requests` metadata is isolated per normalized
language.
- `POST /seerr/requests`
  - example body:

    ```json
    {
      "media_type": "tv",
      "media_id": 123,
      "seasons": [1, 2],
      "is_4k": false
    }
    ```

  - `seasons` may be a list of season numbers, `"all"`, or `null`; it is valid
    only for TV requests
  - accepts no caller-selected user, server, quality profile, root folder,
    tags, quota override, or approval action
  - may return `created: false, reason: "no_requestable_seasons"` as a
    successful semantic response
- `POST /seerr/playback`
  - example body:

    ```json
    {
      "media_type": "movie",
      "media_id": 123,
      "command": "play_now"
    }
    ```

  - `command` accepts `play_now`, `play_next`, or `play_last`
  - refetches the Seerr item and revalidates the active Jellyfin item before
    acting; callers cannot provide a Jellyfin item ID, stream URL, or token
- `GET /seerr/image/{size}/{image_path}`
  - proxies only a validated TMDB image filename at `w185`, `w342`, `w500`,
    `w780`, or `original` (falling back automatically to Seerr's `/_next/image`
    endpoint when Seerr image caching is disabled)

Every Seerr POST route uses the normal optional `RELAYTV_API_TOKEN` write
guard. Upstream errors use `detail: {"code": "...", "message": "..."}`;
common statuses are `400` for invalid input/configuration, `403` for disabled
requests or permission failures, `404` for missing items/expired flows, `409`
for duplicates or unavailable playback validation, `502` for upstream/auth
failures, `503` for a disabled/unconfigured integration, and `504` for timeouts.

## Localization and error codes

RelayTV separates the shared TV display locale (`settings.locale` and
`settings.clock_format`, also configurable via `RELAYTV_LOCALE` and
`RELAYTV_CLOCK_FORMAT`) from each browser's `/ui` controller locale (`?lang=`,
`localStorage['relaytv_ui_locale']` + `relaytv_lang` cookie, `Accept-Language`,
falling back to `settings.locale` and then `en`).

Translation catalogs and the locale registry live under
`app/relaytv_app/static/locales/` and are served at
`GET /static/locales/{asset_name}` (`manifest.json` and `<locale>.json`).

### Structured error codes

High-frequency user-facing JSON error responses may include an optional
top-level `error_code` field alongside the existing English `detail` string
(for example `{"detail": "Uploaded media exceeds configured storage size limit", "error_code": "upload_too_large"}`,
`unsupported_media`, `invalid_url`, or `not_authorized`). Existing `detail`
strings are preserved for backward compatibility with companion apps and
automation clients.

The `/ui` client checks `payload.error_code`, `payload.error.code`, or
`payload.detail.code` against `errors.<code>` in the active translation catalog
and falls back cleanly to the verbatim `detail` / `message` string or a generic
HTTP failure message when no catalog entry matches.

### Adding a Translation

1. Copy `app/relaytv_app/static/locales/en.json` to
   `app/relaytv_app/static/locales/<locale>.json` (using a canonical BCP-47 tag
   such as `es`, `de`, `pt-BR`, `ja`, or `ar`) and translate the values while
   preserving all `{placeholder}` names verbatim.
2. Register the locale in `app/relaytv_app/static/locales/manifest.json` with
   its `code`, `native_name`, `dir` (`ltr` or `rtl`), and `plural_rule`.
3. Validate key parity, placeholder parity, and fallback behavior with:

```bash
PYTHONPATH=app pytest tests/test_i18n_catalogs.py
```

## Operational notes

- Queue/history/session/settings persistence lives under `/data`.
- Playback/state endpoints are server-authoritative; the web UI should not invent state locally.
- `/ui/ws` is the preferred hot-state delivery path; `/ui/events` and then
  `/status` remain the supported compatibility and reconnect fallbacks.
- Some control endpoints return `400` for invalid user actions such as empty queue or no resumable session.
- Some playback-dependent endpoints return `409` when active playback is required and unavailable, for example `/snapshot`.
- Existing aliases remain active where noted for backward compatibility.
