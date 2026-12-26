# Plex Integration Operations

RelayTV's Plex integration provides account linking, direct server discovery,
server selection, connection testing, personal-library browsing, and direct
playback of movie and episode media that the selected server exposes.

## Set up Plex

1. Open **Settings → Media Libraries → Plex Integration** and enable Plex.
2. Choose **Link Plex account**, then open **Continue on Plex**.
3. Approve RelayTV on Plex's site and return to RelayTV.
4. Choose **Check link**.
5. Select a library server and choose **Apply Plex**.
6. Choose **Test saved server** to confirm the saved connection and PMS version.
7. Choose a playback mode. **Automatic** prefers the original file and uses
   Plex conversion when necessary. **Direct play** always requests the original
   file. **Always transcode** makes Plex convert video and audio for RelayTV.
8. Optionally choose a maximum video bitrate. Automatic mode converts a file
   when PMS determines it exceeds the cap. Original quality removes the cap.
   Direct play ignores it. Choose **Apply Plex** to save your playback choices.
9. Close Settings and choose **Browse** in the RelayTV header to explore Home,
   Movies, TV series, seasons, episodes, search, and details. **Browse** includes
   enabled Plex and Jellyfin/Emby integrations automatically. Add secondary
   servers under **Settings → Media Libraries → Additional Browse Servers**.
   RelayTV merges duplicate titles and preserves Plex version and track choices.
10. Open a movie or episode and choose **Play now**, **Resume**, **Play next**,
   or **Add to queue**. Resume appears when Plex reports saved progress; Play
   now starts over.
11. If Plex exposes more than one media version, choose the intended resolution
   and container before starting or queueing it. RelayTV remembers that
   encrypted version reference with the item.
12. When a version exposes multiple audio tracks or subtitles, choose the
    intended audio language and optional subtitle before starting or queueing.
    **Plex default** leaves audio selection to the server; **Off** requests no
    subtitles. Changing the version refreshes its available track choices.

RelayTV uses Plex's Ed25519 device-key and PIN flow. It does not collect a Plex
password. Server discovery prefers direct local connections, with verified
HTTPS connections preferred when a server advertises more than one local
address. Relay connections are not supported.

Catalog responses expose authenticated encrypted IDs tied to the linked
account and selected server. Artwork is fetched by RelayTV with the saved
server token and returned through a private no-store image route. Plex tokens
and upstream paths are not sent to the browser. Changing the account or
selected server invalidates an in-flight browse result and all older item IDs.

Playback resolves the selected Plex item immediately before it starts. The
player reads it through a private loopback relay that forwards byte ranges for
the original file or a session-bound Matroska stream for Plex conversion, so
neither the browser nor persisted queue/history state receives a Plex token,
raw media-part path, or transcode session. Automatic and Always-transcode modes
require a successful PMS decision before RelayTV changes active playback.
Direct-play mode bypasses that decision and requests the selected original
file. The optional 4, 8, 12, or 20 Mbps maximum is sent to PMS with Automatic
and Always-transcode decisions. Automatic also requests conversion when the
source exceeds the active display height or RelayTV's measured AV1, bit-depth,
software-decoder, or high-bitrate limits. RelayTV sends resume
offsets to the transcoder in seconds and reports playing, paused, and stopped
positions to Plex in milliseconds. Stop, replacement, natural end, HTTP close,
and process shutdown all retire the transient PMS session. Explicit audio or
subtitle selection uses Plex conversion in Automatic and Always transcode
modes, and burned subtitles provide the same result on every RelayTV player
backend. Direct play rejects an explicit track choice because it bypasses
conversion. When no explicit per-play audio or subtitle track is picked, Plex
automatically inherits the household **Default audio language** (`audio_lang`)
and **Default subtitles** (`sub_lang`) priority lists from **Settings →
Playback & Device**: in **Automatic** mode, compatible containers continue to
Direct Play so `mpv` selects the preferred embedded audio/subtitle tracks via
`--alang`/`--slang` without server transcoding or burned-in subtitles, while
server conversions (when required by codec/bitrate profile or **Always
transcode** mode) attach non-default matching Plex stream IDs in priority
order; in **Direct play** mode, RelayTV never attaches transcode-only track IDs
(so direct play never fails with `plex_track_requires_transcode`) and lets
`mpv` apply `--alang`/`--slang` directly to the stream. Explicit per-play track
references are encrypted, version-scoped, and persisted with
the item so queued and interrupted playback keeps the requested choice.
Seeking a Plex conversion replaces its non-byte-seekable stream with a new PMS
session at the requested second, keeps the current queue, and restores pause
when the session was paused. PMS starts the replacement stream's local clock at
zero, so RelayTV maps it back to the absolute movie or episode position shown
in the remote and reported to Plex. Direct files continue to seek in place.

## Queue, history and playback quality

The queue, Now Playing and History show the Plex badge and available
catalog details, such as the year, runtime and source resolution. A
1080p label describes the selected file even if Plex converts it to 720p.
Older entries may have fewer details. Use the History playback or queue
actions to keep the saved version and track choices.

For conversions on primary and additional Plex servers, RelayTV requests
the detected display height when available. Pi 4 requests at most
1920×1080 at 30 fps. On desktop, a failed H.264 hardware decode check
limits the requested height to 1080p. Lower display caps still apply.
**Original quality** removes the bitrate cap. These display and decoder
limits can still require conversion in **Automatic** mode.

## Browser validation

From a host with Playwright installed, run the checked-in Plex browser matrix
against a configured RelayTV server:

```bash
node scripts/plex-ui-smoke.js \
  --ws=launch \
  --base=http://RELAYTV_HOST:8787 \
  --screenshots=/tmp/relaytv-plex-ui
```

Use `--ws=ws://PLAYWRIGHT_HOST:3000/` when connecting to a Playwright browser
server instead of launching a local headless browser. The browser itself must
be able to reach the RelayTV base URL.

The matrix covers phone-dark and desktop-light layouts, Home and library data,
bounded paging, search, vertical card geometry, arrow-key navigation, detail
focus and viewport bounds, action-error feedback, viewport overflow, and
nested interactive controls. It intercepts the detail playback action with a
simulated upstream error, so it does not change active playback or the queue.

## Credential storage and backup

Plex private state is stored in `/data/plex_auth.json` with mode `0600`. The
file contains the device private key, renewable account token, and selected
server-scoped token. Current Plex account linking returns a renewable JWT;
RelayTV resolves the separate PMS token by selected machine identifier and
upgrades earlier JWT-backed server records automatically. Treat backups of this
file as secrets. The ordinary
`/data/settings.json` file contains the enable switch, selected server machine
identifier, playback mode, and bitrate preference.

Unlinking removes the linked account and server credentials from RelayTV. It
does not currently revoke the device through Plex's account service. You can
remove an authorization separately from the Plex account's authorized-device
controls. Stop active Plex playback before disabling the integration,
unlinking the account, or changing the selected server. RelayTV returns `409`
for those lifecycle changes while a Plex title is playing or paused so it does
not invalidate the active loopback stream.

When cloning a RelayTV data directory for another physical device, remove both
`plex_auth.json` and `device_id` from the clone before startup. Each TV should
create its own device identity and Plex authorization.

## Troubleshooting

- **No servers appear:** confirm the linked Plex account can see a Plex Media
  Server and that Remote Access or a local connection is available. Relays are
  intentionally omitted.
- **Server selection fails:** open Plex once, confirm the server reports
  online, then reload RelayTV settings. Stop active Plex playback before
  switching servers. RelayTV rejects a connection whose reported machine
  identifier does not match the selected server.
- **Playback reports a Plex upstream error while browsing still works:** test
  the selected server, then retry the title. RelayTV automatically replaces an
  older JWT-backed server record with the machine-matched PMS token needed by
  the universal transcoder. If it persists, reselect the server so Plex can
  return a current server credential.
- **Authorization expires:** link the account again. RelayTV renews current
  JWT credentials within 24 hours of their expiry and serializes concurrent
  refresh attempts.
- **A timeout occurs during link or refresh:** retry without deleting the
  private state file. Network failures do not erase credentials.
- **Browse does not appear in the header (or omits Plex titles):** finish all
  three setup steps. Enable Plex, link an account and select a server. Use
  **Test saved server** to check the connection. The **Browse** launcher remains
  hidden until at least one media library integration is ready.
- **An item becomes unavailable after changing servers:** reload the Plex
  browser. Item and artwork references are intentionally scoped to the server
  that returned them.
- **Playback says no media part is available:** try another advertised media
  version or choose **Always transcode**. RelayTV still requires PMS to expose
  an accessible part for the selected version.
- **Previous Plex playback stop is still in flight** (HTTP 503) means
  RelayTV is still waiting for an earlier stop report. The new stream
  has not loaded. Wait briefly and retry the selection.
- **Transcoding fails before playback starts:** confirm the Plex server can run
  a transcode and has free temporary storage, then retry. Choosing **Direct
  play** is useful when RelayTV can decode the original file itself.
- **A track choice requires conversion:** switch from **Direct play** to
  **Automatic** or **Always transcode**. RelayTV asks Plex to produce the
  selected audio and burn the selected subtitle into the video.
