<p align="center">
  <img src="docs/images/readme/relaytv-banner.png" alt="RelayTV" width="620">
</p>

<h1 align="center">Your media, on your TV.</h1>

<p align="center">
  Turn a Linux box connected to your TV into a self-hosted, local-first media
  hub. Browse your libraries, send videos to the TV, and control playback from
  your phone or desktop browser. When you're watching with family or friends,
  they can scan the TV's QR code to browse and add their picks to the queue too.
</p>

<p align="center">
  <a href="#install-in-minutes"><strong>Install RelayTV</strong></a> ·
  <a href="https://relaytv.app/integrations/"><strong>Explore integrations</strong></a> ·
  <a href="https://relaytv.app/docs/"><strong>Read the docs</strong></a>
</p>

<p align="center">
  <a href="https://github.com/mcgeezy/relaytv/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/mcgeezy/relaytv/ci.yml?branch=main&label=build&logo=github" alt="Build status"></a>
  <a href="https://github.com/mcgeezy/relaytv/pkgs/container/relaytv"><img src="https://img.shields.io/badge/container-GHCR-2496ED?logo=docker&logoColor=white" alt="Published on GitHub Container Registry"></a>
  <a href="https://github.com/mcgeezy/relaytv-ha"><img src="https://img.shields.io/badge/Home%20Assistant-ready-41BDF5?logo=homeassistant&logoColor=white" alt="Home Assistant integration"></a>
  <a href="https://github.com/mcgeezy/relaytv-android"><img src="https://img.shields.io/badge/Android-share%20to%20TV-3DDC84?logo=android&logoColor=white" alt="Android companion app"></a>
</p>

<p align="center">
  <img src="docs/images/readme/hero.png" alt="RelayTV controlling a living-room TV from modern phone interfaces" width="100%">
</p>

<p align="center">
  <strong>Local-first</strong> · No RelayTV account · No app telemetry · No
  cloud dependency for core playback
</p>

## Your libraries, links, and live TV in one place

RelayTV brings Plex, Jellyfin, Emby, Seerr, web videos, and live channels into
one web interface. Pick up a series, queue videos for the evening, or tune in
to a favorite channel from the same remote. Whether you're watching on your
own or choosing something together, your connected media is easy to browse
from a phone or desktop.

1. **Connect your services once.** Set up the libraries, live sources, and
   optional Seerr requests you want to use in RelayTV.
2. **Open your remote.** Scan the TV's QR code or open the Web UI in a browser
   on the same local network. No RelayTV account or companion app is needed.
3. **Choose what happens next.** Browse a library, play something on the TV,
   add a pick to the shared queue, or request a movie or series through Seerr
   when requests are enabled.

For a shared viewing session, family and friends can open the same remote on
their phones to browse, control playback, and add to the queue.

The QR code opens this TV's RelayTV interface. Available media comes from your
configured services and accounts. Seerr can use shared requests or require
individual sign-in, depending on your setup; if you enable RelayTV's optional
API token, anyone using the remote needs that token to control playback.

## Play. Browse. Control. Automate.

### ▶️ Play

Paste a media URL or live `rtsp://` / `rtsps://` camera stream into **Link**,
share a link or local audio/video file from
[Android](https://github.com/mcgeezy/relaytv-android), or upload media through
[Home Assistant](https://github.com/mcgeezy/relaytv-ha). Play now, add to the
queue, or resume something from history. Playback runs on the Linux box, so
your phone can leave the remote page while the TV keeps playing. Temporary
playback can interrupt a session — such as a doorbell camera feed — and resume
what was playing afterward.

### 🎬 Browse

Open **Browse** to explore Plex, Jellyfin, and Emby from a responsive library
built for phones and desktops — including unified multi-server browsing that
automatically deduplicates titles across servers and merges watch progress.
Search for a movie, browse seasons and episodes, then play now or add to the
queue. Connect Seerr (**Add**) to discover movies and series, request something
missing, and follow its request status. Add IPTV playlists (**TV**), curate
**My Channels**, and favorite the live sources you use.

### 🎛️ Control

Scan the QR code on the TV's idle screen or open the Web UI from a browser.
Control playback, volume, and the shared queue from your phone. For live streams
with a seekable buffer, rewind within the cached window and jump back to live.

With a mouse connected to the TV host, moving the pointer reveals the cursor
and a top-right red **×** to turn off the idle dashboard (and close active
playback while keeping your queue and resume position). Over a playing or
paused video in the Qt shell, moving the mouse also reveals a bottom playback
bar with seek, 10-second skip, play/pause, next, live jump, and audio/subtitle
track pickers when available. The cursor and controls auto-hide after
inactivity.

With [HDMI-CEC](docs/CEC.md#control-the-tv-from-the-main-remote) enabled and
a compatible adapter, open **TV remote** below the player volume slider to
change TV volume, switch HDMI inputs or control TV power.

The Android app adds separate Play and Queue share targets, native media
controls, mDNS discovery, and profiles for
multiple RelayTV screens. RelayTV devices can also send a queue or active
playback to one another on the local network.

To queue a YouTube playlist, open **Link**, paste its URL, and choose
**Add entire playlist**. Videos are added in playlist order while current
playback continues. A video link with playlist context also offers the usual
**Play** and **Queue** actions for that individual video. Import status and
cancellation stay available in the Link dialog, including after a reload.
Finite playlists support up to 1,000 videos; private lists need configured
YouTube cookies, and unavailable entries are reported when they can be detected.

Sharing a YouTube playlist through Android's **Queue** or **Play** target also
imports it automatically, including video links containing a finite playlist ID
(while video links inside a dynamic YouTube Mix still play or queue that
individual video). Queue appends during playback or paused playback; when idle
it starts the first video and queues the rest. Play starts the first video and
puts the rest ahead of the interrupted video's resume entry and existing queue.
Existing phone builds can use this server behavior without an app update.


### 🏠 Automate

Make every screen a Home Assistant `media_player`, or use the local HTTP API
from scripts, dashboards, services, and agent workflows. Smart play, temporary
media, overlays, snapshots, direct uploads, and synchronized multi-screen starts
all keep the playback engine beside the TV.

## See it in action

<table>
  <tr>
    <td width="50%" valign="top">
      <img src="docs/images/readme/remote-phone.png" alt="RelayTV phone remote with now playing controls and queue" width="100%">
    </td>
    <td width="50%" valign="top">
      <img src="docs/images/readme/library-phone.png" alt="RelayTV Jellyfin series page and season browser on a phone" width="100%">
    </td>
  </tr>
  <tr>
    <td valign="top">
      <h3>Everything you need from the couch</h3>
      Play, pause, seek, change volume, manage the queue, resume history, and
      send something new without taking over the television UI.
    </td>
    <td valign="top">
      <h3>Your library, ready to browse</h3>
      Search your connected library, explore series and seasons, and play or
      queue a pick from the phone. Shown here: the Jellyfin/Emby browser.
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <img src="docs/images/readme/iptv-phone.png" alt="RelayTV My Channels IPTV page with favorites and live channels on a phone" width="100%">
    </td>
    <td valign="middle">
      <h3>Live TV, curated the way you watch</h3>
      Add M3U playlists or pick from the free-provider directory, then build a
      <strong>My Channels</strong> list, pin favorites to the top, and send a
      live channel to the TV — all from the same phone remote. Rewind within
      the available stream buffer, then jump back to live.
    </td>
  </tr>
</table>

### A TV dashboard without a desktop

Connect a Raspberry Pi or mini PC directly to your TV. Between videos,
the dashboard shows the clock, weather and a QR code for the remote.
You can also send [notifications with thumbnails](docs/API.md#drmkms-notifications)
over video.

<p align="center">
  <img src="docs/images/readme/dashboard.webp" alt="Idle dashboard with a seven-day forecast, clock and remote QR code" width="92%">
</p>

RelayTV asks supported Linux desktops to
[keep the display awake](docs/NATIVE_RUNTIME_OPERATIONS.md#screen-sleep-during-video)
during video playback. Pausing, stopping or playing audio alone lets the
normal sleep timer run.

### Find a setting or check playback

Search all six **Settings** sections from your phone or desktop. You can
manage room devices or IPTV playlists without losing unfinished edits.
Open **TV & Idle** to customize the dashboard. During playback, open
**Diagnostics** to see which decoder is active and which formats passed
the startup tests. RelayTV uses those results to select compatible streams,
including
[HEVC on Raspberry Pi 4](docs/JELLYFIN_OPERATIONS.md#hevc-playback-on-raspberry-pi-4).

For Twitch and YouTube, **Auto** on [Raspberry Pi 4](docs/INSTALL.md#raspberry-pi-notes)
can keep a stream in HD by choosing 720p60 over 480p30. On a
[desktop with a 4K display](docs/INSTALL.md#desktop-gpu-decoding), Auto can
select 4K when the source and playback settings allow it.

<p align="center">
  <img src="docs/images/readme/settings.webp" alt="Settings sidebar with TV &amp; Idle selected and controls for weather, notifications and the QR code" width="80%">
</p>

See the [product overview](https://relaytv.app/product/) for the complete system
model and real [cross-device workflows](https://relaytv.app/demo/).

## Install in minutes

RelayTV is built for 64-bit Raspberry Pi-class devices (with dedicated Pi 4 and
Pi 5 hardware profiles), Intel mini PCs, NUCs, HTPCs, and other `amd64` or
`arm64` Linux hosts connected directly to a television. The installer can set up
Docker with your approval when needed.

For a new installation, run these commands on the TV host. Already installed?
[Update RelayTV](#update-relaytv).

```bash
mkdir -p ~/relaytv
cd ~/relaytv
curl -fsSL https://raw.githubusercontent.com/mcgeezy/relaytv/main/install.sh | bash
```

Once RelayTV starts, scan the QR code on the TV's idle screen, or open
`http://YOUR_RELAYTV_HOST:8787/ui` from a phone or desktop browser on the same
network. Connect Plex, Jellyfin, Emby or Seerr under **Settings → Media
Libraries**. For IPTV playlists, open **Settings → Streams & Storage**.

See the [getting-started guide](https://relaytv.app/docs/getting-started/)
for help with your first setup.

### Update RelayTV

Run this command on the TV host to [update an existing installation](docs/INSTALL.md#updating-relaytv).

```bash
curl -fsSL https://raw.githubusercontent.com/mcgeezy/relaytv/main/install.sh | bash -s -- --update
```

The installer keeps your settings, secrets and library data. RelayTV
restarts briefly and rolls back if the startup health check fails.

## Made for the stack you already own

- **[Home Assistant](https://github.com/mcgeezy/relaytv-ha)** — entities,
  services, automations, and dashboard workflows.
- **[RelayTV for Android](https://github.com/mcgeezy/relaytv-android)** — share
  links directly to the TV and control playback from your phone.
- **YouTube and Web Video** — send a video link to the TV, watch live streams,
  and queue videos from supported sites.
- **Plex** — secure account linking and server selection, responsive Home,
  Movies, TV, search, season and episode browsing, media and track choices,
  resume, queue, direct-play, and transcoding workflows.
- **Jellyfin and Emby** — responsive Home, Movies, TV, series, season, episode,
  search, resume, cast-target, and queue workflows, plus unified multi-server
  browsing across connected Plex, Jellyfin, and Emby libraries.
- **Seerr** — discover movies and series, request missing titles, and track
  requests. Play available Jellyfin items when RelayTV can match them to your
  connected library. Choose shared requests or individual sign-in.
- **IPTV / M3U** — opt-in live sources, curated My Channels, favorites, and
  availability checks, with rewind and return-to-live controls when the stream
  has a seekable cache. The rewind window is limited to the buffered media;
  this does not record shows for later.
- **RTSP / RTSPS Cameras** — play live IP camera, doorbell, NVR, and local relay
  feeds (`go2rtc`, Frigate, Scrypted, UniFi Protect) directly in `mpv` with live
  cache rewind, temporary-playback interruptions, and credential redaction.
- **HTTP API** — local automation from shell scripts, dashboards, services, and
  custom applications.

The core server does not require a RelayTV cloud account. It is designed for a
trusted LAN; use a VPN or authenticated reverse proxy rather than exposing the
API directly to the public internet. An optional `RELAYTV_API_TOKEN` can protect
control and mutating requests with bearer authentication on shared networks.

## For operators and developers

See the [operator guide](docs/INSTALL.md#operator-guide) for display modes,
custom installs, version pinning and rollback.

| Start here | Reference |
| --- | --- |
| [Installation](docs/INSTALL.md) | [HTTP API](docs/API.md) |
| [Native runtime operations](docs/NATIVE_RUNTIME_OPERATIONS.md) | [Jellyfin/Emby operations](docs/JELLYFIN_OPERATIONS.md) |
| [Plex operations](docs/PLEX_OPERATIONS.md) | [IPTV operations](docs/IPTV_OPERATIONS.md) |
| [Seerr operations](docs/SEERR_OPERATIONS.md) | [Device sync operations](docs/DEVICE_SYNC_OPERATIONS.md) |
| [Architecture](docs/ARCHITECTURE.md) | [Release process](docs/RELEASE.md) |
| [Public documentation](https://relaytv.app/docs/) | [Documentation map](docs/README.md) |

The documentation map links the remaining runbooks and machine-checked
inventories.

## Project and support

RelayTV is open-source software licensed under the
[GNU General Public License v3.0](LICENSE). RelayTV artwork and marks are
covered by the [asset and trademark policy](ASSETS.md).

If RelayTV makes your living-room setup better, you can help by
[starring the repository](https://github.com/mcgeezy/relaytv), sharing it with
another self-hoster, or [supporting development](https://buymeacoffee.com/relaytv).
