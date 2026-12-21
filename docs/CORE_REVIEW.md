# RelayTV Core & Full-Repository Code Review

- **Date:** 2026-12-20
- **Baseline:** `main` at `15b96c6` (`v0.14.1`)
- **Sources merged:**
  1. Media-language & localization review (`CR-1`–`CR-8`, originally scoped to PR [#191](https://github.com/mcgeezy/relaytv/pull/191)).
  2. Full-repository audit (~96.6k LOC across `app/`, `docker-compose*.yml`, `app/Dockerfile`, `install.sh`, `scripts/`, and `tests/`).
- **Status:** **1 Critical**, **27 High**, **37 Medium**, and additional **Low / Maintainability** open findings verified against `main` (`15b96c6`).

All file and line references below target the `15b96c6` baseline. Findings that only affected an older local working tree are recorded as closed in [Closed / Verified Non-Issues](#closed--verified-non-issues-on-main-15b96c6).

---

## Executive Summary

RelayTV has a strong architectural and security baseline: machine-checked boundary inventories (`test_route_inventory.py`, `test_env_inventory.py`, `test_transition_inventory.py`, `test_jellyfin_inventory.py`, `test_plex_inventory.py`, `test_i18n_catalogs.py`), connect-time DNS-rebinding guards (`url_boundary._safe_create_connection`), AEAD (`AES-GCM-SIV`) Plex references, Ed25519 device JWTs, strict Jellyfin cast caller provenance, zero exploitable XSS across static `/ui`, `/idle`, and `/x11/overlay` surfaces, and data-only `.env` parsing in shell scripts.

Open risks on `main` (`15b96c6`):

| Domain | Critical | High | Medium | Top Headline Risks |
| --- | :---: | :---: | :---: | --- |
| **Test Hermeticity & CI Safety** | 1 | — | — | **CR-8:** `test_installer_portability.py` escapes fake `docker` via `sudo -n docker` and overwrites live host `/opt/relaytv` install |
| **Security & Trust Boundaries** | — | 6 | 5 | IPTV DNS-rebinding SSRF; thumbnail SSRF + `ACAO: *` exfil; peer token leaked on `/peers/identity`; `youtube_id_from_url` injection; upload MIME bypass; `RELAYTV_RENDER_GID=0` & overbroad `/run/user` mount |
| **Core Playback, Concurrency, State & Language** | — | 7 | 9 | **CR-1** subtitles stuck off after undoing "Always off"; `mpv_ipc` event-framing positional shift; `GET /status` rewriting `session.json` under `MPV_LOCK`; cold-start clearing `_ACTIVE_HTTP_HEADERS`; Qt shell race; `update_settings` divergence; **CR-4/CR-5** Norwegian `no` handling |
| **Qt Native Shell, Overlays, Hardware & Ops** | — | 4 | 6 | Signal-handler self-deadlock & OpenGL teardown without `makeCurrent()`; unbounded `cursor_widgets` memory/CPU leak; HiDPI `paintGL()` 1/4-screen crop; broken GTK3/Qt X11 click-through; `host-ops.sh` curl-config injection & dead flags |
| **Integrations, Media Pipeline & Routes** | — | 7 | 11 | **CR-2** Jellyfin track pick overridden by language score; `IptvStore` SQLite FD leak; Jellyfin `2**1024` `OverflowError` after ~17h; post-`play_now` clobbering `NOW_PLAYING`; unbounded `resp.read()` OOM; unshielded upload cleanup; X11 SSE 15s ping churn |
| **Frontend Web UI & TV Surfaces** | — | 3 | 6 | `jellyfin.js` `__jfBusy` deadlock & infinite timer loops; `x11_overlay.js` reconnect stale-watchdog thrash; `app.js` `loadSettingsUi()` clobbering saved settings on non-OK HTTP; **CR-3** Seerr detail stuck on "Loading…" after locale change; `plex.js`/`jellyfin.js` history stack corruption |

---

## Baseline Checks (`main` at `15b96c6`)

Run on an unmodified checkout of `15b96c6`:

| Check | Result |
| --- | --- |
| `ruff check app tests` | Passed |
| `node --check` (UI/idle/overlay JS + generated X11 overlay script) | Passed |
| `node --test tests/js/*.test.js` | 164 passed, 0 failed |
| `PYTHONPATH=app pytest -q` | 2,341 passed, 1 failed (**CR-8**, triggered on hosts running RelayTV with passwordless `sudo`) |
| GitHub Actions CI on `main` | Passed |

---

## Critical Findings

### CR-8: Running the test suite can overwrite a live host install

- **Location:** `tests/test_installer_portability.py:1611-1725`, `install.sh:394-400`
- **Problem:** `test_bootstrap_discovers_existing_install_from_outside_dir_and_supports_update_flag` puts a fake `docker` on `PATH` without a fake `sudo`. In its second half, the fake `docker` reports no container, so `install.sh:398` falls back to `sudo -n docker inspect relaytv`. With passwordless `sudo`, `secure_path` invokes the real host `/usr/bin/docker`, discovers the live `/opt/relaytv` container working directory, and runs `--update --yes` against `/opt/relaytv`, overwriting `docker-compose.yml`, `.env`, `docker-compose.override.yml`, `install.sh`, and `scripts/{install,doctor,host-ops}.sh`.
- **Reproduced:** Independently reproduced twice on a host running RelayTV from `/opt/relaytv`. CI is unaffected because it has no `relaytv` container.
- **Fix:** Add a failing `sudo` stub to `fake_bin` in `test_installer_portability.py` and audit all sibling installer tests for the same gap.

---

## Security & Trust Boundary Findings

### High Severity

1. **SEC-1: DNS-rebinding bypass of open-LAN IPTV SSRF guard**
   - **Location:** `app/relaytv_app/integrations/iptv_service.py:525-566`, `app/relaytv_app/url_boundary.py:318-329`
   - **Problem:** On default token-less deployments, `_assert_fetch_target_allowed()` resolves DNS to require public addresses, but `_FETCH_OPENER` uses `safe_http_opener(_PublicOnlyRedirectHandler())` with default `allow_private=True`. Connect-time dialing performs a second lookup allowing `127.0.0.1`, RFC1918, and CGNAT.
   - **Fix:** Maintain `_PUBLIC_FETCH_OPENER` (`allow_private=False`) and `_PRIVATE_FETCH_OPENER` (`allow_private=True`), selecting by `bool(configured_api_token())`.

2. **SEC-2: SSRF to loopback & LAN via thumbnail fetcher + cross-origin exfiltration**
   - **Location:** `app/relaytv_app/thumb_cache.py:263-340`, `app/relaytv_app/routes/assets.py:16-21`
   - **Problem:** `_is_allowed_thumb_url()` and `_download_to()` default to `allow_private=True`. Untrusted remote pages resolved by `yt-dlp` (e.g., `og:image: http://127.0.0.1:8087/snapshot` or LAN cameras) trigger loopback/LAN `GET`s, hit `/snapshot` side effects when token-less, and cache internal images at deterministic `/thumbs/<sha1(url)[:20]>.jpg` served with `Access-Control-Allow-Origin: *`. `_normalize_to_jpg()` also invokes `ffmpeg` without `-protocol_whitelist file` or pixel caps.
   - **Fix:** Always forbid loopback in `thumb_cache`; enforce `allow_private=False` for external/yt-dlp providers (restricting private fetches strictly to configured local server origins); pass `-protocol_whitelist file` and pixel/dimension caps to `ffmpeg`.

3. **SEC-3: Peer bearer token sent on anonymous `/peers/identity` probe + silent `device_id` overwrite**
   - **Location:** `app/relaytv_app/peers.py:410-433`, `507-538`
   - **Problem:** `probe_identity()` and `probe_peer()` send `Authorization: Bearer <token>` on anonymous `GET /peers/identity` before verifying remote identity, and `_record_contact()` unconditionally overwrites `record["device_id"]`. DHCP reassignment or a mistyped IP leaks `RELAYTV_API_TOKEN` and silently rebinds the peer.
   - **Fix:** Never send `Authorization` on `GET /peers/identity` (`token=""`); verify `identity["device_id"]` matches pinned `record["device_id"]` before transmitting tokens on write calls.

4. **SEC-4: Unvalidated & unencoded `youtube_id_from_url()` enables path/query/fragment injection**
   - **Location:** `app/relaytv_app/media_identity.py:412-434`, `app/relaytv_app/resolver.py:1715, 1998, 2514`
   - **Problem:** `youtube_id_from_url()` returns percent-decoded `v` values without validating `^[A-Za-z0-9_-]{11}$` (e.g., `watch?v=..%2F..%2Fsecret%3Fa%3D1%23` → `../../../secret?a=1#`). Callers interpolate it directly into Invidious URLs, `i.ytimg.com` URLs, and cache keys.
   - **Fix:** Validate `^[A-Za-z0-9_-]{11}$` in `youtube_id_from_url()` and `urllib.parse.quote(vid, safe="")` at interpolation sites.

5. **SEC-5: Uploaded media MIME allowlist bypass & unsanitized `Content-Type` serving**
   - **Location:** `app/relaytv_app/routes/uploads.py:92-97, 222`, `app/relaytv_app/upload_store.py:246-256`
   - **Problem:** `is_allowed_upload()` falls back to extension matching while `ingest_media`/`ingest_media_play` persist raw client `content_type` verbatim and `get_uploaded_media` serves it without `X-Content-Type-Options: nosniff`. Uploading `evil.mp4` with `Content-Type: text/html` returns `200 OK` and serves `text/html; charset=utf-8` (or `application/javascript`).
   - **Fix:** Canonicalize `mime_type` on ingest (allowlisted MIME matching extension, else canonical extension MIME or `application/octet-stream`), re-validate on serve, and add `X-Content-Type-Options: nosniff`.

6. **SEC-6: Container host-privilege surface & `detect_render_gid` allowing `GID 0` (`root`)**
   - **Location:** `scripts/install.sh:1070-1085, 1317-1324`, `docker-compose.yml:19-67`, `app/Dockerfile:215-218`
   - **Problem:** `detect_render_gid()` matches `^[0-9]+$` instead of `^[1-9][0-9]*$`, emitting `RELAYTV_RENDER_GID=0` when `/dev/dri/renderD128` is owned by `root:root`. Compose also mounts `/run/user` read-write alongside `apparmor:unconfined`, `network_mode: host`, no `cap_drop: [ALL]`, no `no-new-privileges: true`, and no default non-root `USER` in `app/Dockerfile`.
   - **Fix:** Require `^[1-9][0-9]*$` in `detect_render_gid()`; harden container defaults (`no-new-privileges:true`, `cap_drop: [ALL]`, narrower `/run/user/${PUID}` mount, default non-root `USER`).

### Medium Severity

- **SEC-7: URL boundary parser confusion & IPv6 embedding gaps** (`app/relaytv_app/url_boundary.py:75-295`): `http://169.254.169.254\@example.com/` passes `parse_url()` / `validate_user_url()` due to RFC 3986 vs WHATWG backslash authority parsing; `[::ffff:0:169.254.169.254]` and `255.255.255.255` bypass `is_forbidden_ip_literal(allow_private=True)`; `has_forbidden_resolved_address()` fails open on `OSError`; `SafeHttpRedirectHandler` forwards `Authorization`/`Cookie` on cross-origin redirects.
- **SEC-8: Secret & capability URL redaction gaps** (`app/relaytv_app/public_media.py:29-88, 189-233`): Omits `/youtube-stream` capability URLs, misses `x-mediabrowser-token`/`expire`/`x-expires`/`x-signature`/`x-goog-*`, and does not recursively sanitize nested dicts/lists.
- **SEC-9: `ytdlp_update.py` env secret inheritance & unpinned nightly `pip`** (`app/relaytv_app/ytdlp_update.py:49-119`, `app/relaytv_app/container_entrypoint.py:761-835`): Passes full `os.environ` (including `RELAYTV_API_TOKEN`) to `pip install --pre yt-dlp[default,curl-cffi]` without `--only-binary :all:`; `_run_oneshot` ignores `stop_worker()`.
- **SEC-10: Auth/CSRF/loopback edge cases** (`app/relaytv_app/api_auth.py:130-169`, `app/relaytv_app/routes/overlay.py:687-714`, `app/relaytv_app/routes/browse.py:304-311`, `app/relaytv_app/routes/plex.py:55-61`): `_is_cross_site()` accepts cross-scheme `Origin`/`Referer` when `Host` omits port; `GET /x11/overlay` embeds `_OVERLAY_CLIENT_TOKEN` for non-loopback callers; `browse.py` and `plex.py` accept `host == "testclient"` outside test mode.
- **SEC-11: Media upload `/tmp` DoS, aggregate quota bypass & orphan directories** (`app/relaytv_app/routes/uploads.py:214-534`, `app/relaytv_app/upload_store.py:657-796`): FastAPI `UploadFile` spools unbounded multipart bodies to `/tmp` before size/MIME checks; concurrent uploads bypass aggregate disk headroom; post-crash directories missing `meta.json` are permanently ignored by `cleanup_uploads()`.

---

## Core Playback, Concurrency, State & Language Policy Findings

### High Severity

1. **CR-1: Subtitles stay off after "Always off" is undone**
   - **Location:** `app/relaytv_app/routes/settings.py:765, 824`
   - **Problem:** The live settings handler sets mpv's `sid`, `sub-auto`, and `slang` directly without updating `player._LAST_MPV_SUB_FORCED_OFF` or `_ACTIVE_LANG_OVERRIDES`, which the loader uses to decide whether subtitles must be turned back on.
   - **Reproduced:** Against a real classic `mpv` process, all three live sequences (`unset → off → Auto`, `en → off → Auto`, `unset → off → en`) leave subtitles off on the next file (and Qt shell sends no reset for `unset → off → Auto`).
   - **Fix:** Route both household `sub_lang` and `jellyfin_sub_lang` live changes through one player function (`_sync_mpv_language_preferences`) that updates the bookkeeping and restores `sid=auto` + `sub-auto` when leaving `"off"`. Test all three sequences through the next load.

2. **CORE-1: mpv IPC framing desync on unsolicited async events**
   - **Location:** `app/relaytv_app/mpv_ipc.py:382-484, 739-747`
   - **Problem:** Neither `mpv_ipc_request()` nor `mpv_ipc_request_many()` sends `request_id` or filters mpv's asynchronous `{"event": ...}` lines. One event during `get_properties_many()` shifts every subsequent response in `zip(normalized, resps)` by 1 slot (e.g., `pause` reads `duration`, `eof-reached` reads `pause`), producing false pause/EOF/auto-next transitions.
   - **Fix:** Attach monotonically increasing `request_id`s (and/or send `disable_event all` on connect), skip `"event"` lines and non-matching IDs, and match replies by `request_id`.

3. **CORE-2: Every `GET /status` poll unconditionally rewrites `session.json` while holding `MPV_LOCK`**
   - **Location:** `app/relaytv_app/playback_service.py:1494-1607`, `app/relaytv_app/state.py:1106-1137`
   - **Problem:** `reconcile_status_session()` acquires `MPV_LOCK` and unconditionally calls `state.set_session_state(sess)`, performing atomic JSON disk writes on every status poll even when nothing changed, amplifying Raspberry Pi SD-card wear and blocking playback controls on disk I/O.
   - **Fix:** Add a dirty check before calling `set_session_state()` (and inside `state.update_session()`), and defer `persist_session()` until after `MPV_LOCK` is released.

4. **CORE-3: Cold-start `start_mpv` immediately clears `_ACTIVE_HTTP_HEADERS`**
   - **Location:** `app/relaytv_app/player.py:3973-3988, 2887, 999`
   - **Problem:** `start_mpv()` assigns `_ACTIVE_HTTP_HEADERS = dict(http_headers or {})` then immediately calls `stop_mpv()` (which clears it). Subsequent seamless-replaced streams with no custom headers skip header reset and inherit the previous provider's `User-Agent` and `Referer`.
   - **Fix:** Record `_ACTIVE_HTTP_HEADERS` *after* `stop_mpv()` / `_stop_qt_shell()` completes.

5. **CORE-4: Unsynchronized `_start_qt_shell` / `ensure_qt_shell_idle` process race**
   - **Location:** `app/relaytv_app/player.py:973-1002, 1098-1105, 1371-1394`
   - **Problem:** `_start_qt_shell` drops `QT_SHELL_LOCK` between `_stop_qt_shell()` and spawning; `ensure_qt_shell_idle()` checks `_qt_shell_running()` unlocked and without `MPV_LOCK`, allowing duplicate `qt_shell_app` processes or idle teardown killing a freshly started playback shell.
   - **Fix:** Hold `QT_SHELL_LOCK` continuously across stop + spawn + assignment and coordinate `ensure_qt_shell_idle()` with `MPV_LOCK`.

6. **CORE-5: `state.update_settings` mutates in-memory `SETTINGS` before disk persistence**
   - **Location:** `app/relaytv_app/state.py:1687-1708`
   - **Problem:** `SETTINGS.update(clean)` executes before `_SETTINGS_PUBLISHER.publish()`. On disk write failure (`ENOSPC`/ROFS), in-memory state permanently diverges from disk.
   - **Fix:** Persist before committing (or roll back / re-sync on publish failure when not superseded).

7. **CORE-6: Playback generation-fencing & resource-cleanup gaps**
   - **Location:** `app/relaytv_app/playback_service.py:170-189, 1148-1212`, `app/relaytv_app/player.py:7027-7615`
   - **Problem:** `resume_session()` publishes and unpauses after releasing `MPV_LOCK` with no claimed intent; `clear_session()` does not synchronize with an in-flight `start_mpv`; `seek_plex_conversion()` can pause a superseding item; `_play_item_owned()` `_run_owned()` supersession paths skip closing `prepared_plex_stream`/`relay_stream`.
   - **Fix:** Claim/fence intents in `resume_session` and `seek_plex_conversion`, synchronize `clear_session` with `MPV_LOCK`, and unify `_run_owned` supersession cleanup with `_require_owned`.

### Medium Severity

- **CR-4: Qt shell launch treats Norwegian (`no`) as `"off"`** (`app/relaytv_app/player.py:1076`): `_start_qt_shell` still uses `{"off", "none", "disabled", "no", "false", "0"}`, dropping `--sub-lang` on cold start for `sub_lang=no`. Fix by comparing `sub_lang == "off"` (matching `_build_mpv_args`) and adding a launch-arg test for `no`.
- **CR-5: `no` changed meaning from `"off"` to Norwegian without notice** (`app/relaytv_app/config.py:44`): Prior to `v0.14.0`, `no` meant `"off"`; `normalize_media_lang_list("no", allow_off=True)` now returns `"no"` (Norwegian). Keep the new meaning (automatic migration is unsafe), document it in `docs/API.md` and `docs/JELLYFIN_OPERATIONS.md`, and log a startup warning when the value is exactly `"no"`.
- **CORE-7: Live `NOW_PLAYING` mutated in place during unlocked JSON serialization** (`app/relaytv_app/state.py:1046-1094`, `app/relaytv_app/player.py:5484-5501`).
- **CORE-8: Disk I/O & IPC under global locks** (`app/relaytv_app/player.py:2851-2879, 4780-4838, 7592-7615, 9463-9482`, `app/relaytv_app/playback_service.py:875-895`).
- **CORE-9: Uncoordinated `_prime_mpv_up_next_from_queue` races** (`app/relaytv_app/player.py:5073-5146`).
- **CORE-10: Shutdown ordering bugs, uncancelled `_NATURAL_IDLE_ENSURE_TIMER` & CEC teardown/startup races** (`app/relaytv_app/main.py:137-151`, `app/relaytv_app/player.py:7850-7875`, `app/relaytv_app/cec_controller.py:644-718`).
- **CORE-11: `restart_current` ignores `apply_mode`, loses paused state & leaves unprotected stop-to-play gap** (`app/relaytv_app/player.py:9768-9960, 4002-4007`).
- **CORE-12: Five non-atomic multi-write session updates in `player.py`** (`app/relaytv_app/player.py:6274-6281, 7830-7832, 8814-8818, 8919-8927, 9478-9481`).
- **CORE-13: Partial-patch settings normalization drift & unnormalized CEC/TV flags** (`app/relaytv_app/settings_registry.py:504-510, 729-752`).

### Low Severity

- **CR-6: Many languages do not match their three-letter codes** (`app/relaytv_app/config.py:50`): `MEDIA_LANG_ISO_MAP` omits `vi`/`vie`, `hi`/`hin`, `th`/`tha`, `id`/`ind`, `ms`/`msa`, `fa`/`fas`, `bg`, `hr`, `sr`, `sk`, `sl`, `ca`, `ta`, `te`, `bn`, `et`, `lv`, `lt`, `is`, etc. Replace with a complete ISO 639-1 ↔ 639-2/B/T table.

---

## Qt Native Shell, Overlays, Hardware & Ops Findings

### High Severity

1. **QT-1: Signal-handler self-deadlock & OpenGL context teardown violation in `libmpv` Qt shell**
   - **Location:** `app/relaytv_app/qt_shell_app.py:2299-2319`, `app/relaytv_app/qt_shell_widgets.py:1043-1078`, `app/relaytv_app/qt_shell_engine.py:1246-1359`
   - **Problem:** `_shutdown()` is installed directly as the `SIGTERM`/`SIGINT` handler (self-deadlock on `QtControlSocketServer._queue_lock`; use-after-free if interrupted mid-`paintGL()`). `mpv_render_context_free()` is called without `makeCurrent()` or `context().aboutToBeDestroyed`, and `initializeGL()` re-entry skips re-init on `_have_render`.
   - **Fix:** Use `socket.socketpair()` + `signal.set_wakeup_fd()` + `QSocketNotifier` to schedule `_shutdown()` on the Qt event loop; connect `aboutToBeDestroyed` and call `makeCurrent()` before `mpv_render_context_free()`.

2. **QT-2: Unbounded memory & CPU leak in `_setup_cursor_management`**
   - **Location:** `app/relaytv_app/qt_shell_app.py:1439-1495, 1594-1637, 1719-1723`
   - **Problem:** The 1s `cursor_sweep_timer` appends strong references of every `QApplication.allWidgets()` instance to `cursor_widgets` and never prunes deleted toast/weather widgets, permanently accumulating wrappers and catching `RuntimeError` every second forever.
   - **Fix:** Iterate `QApplication.allWidgets()` directly or prune via `WeakSet`/`destroyed` signal + `shiboken6.isValid()`.

3. **QT-3: HiDPI / `devicePixelRatio` crop bug in `_LibMpvVideoWidget.paintGL()`**
   - **Location:** `app/relaytv_app/qt_shell_widgets.py:1054-1067`
   - **Problem:** Passes logical `width()`/`height()` instead of physical framebuffer pixels (`round(w * devicePixelRatioF())`) to `glViewport()` and `libmpv_player.render()`, cropping video to a corner on scaled 4K displays.
   - **Fix:** Scale dimensions by `float(self.devicePixelRatioF() or 1.0)`.

4. **QT-4: X11 click-through silently fails in both GTK3 and Qt overlay windows**
   - **Location:** `app/relaytv_app/overlay_app.py:72-86, 210-221`, `app/relaytv_app/qt_shell_app.py:1192-1206`
   - **Problem:** GTK3 calls removed `Gdk.Region()` (`AttributeError` swallowed by `except Exception: pass`); Qt top-level overlays only set `Qt.WA_TransparentForMouseEvents` instead of `Qt.WindowTransparentForInput`.
   - **Fix:** Use `cairo.Region()` in GTK3 and add `Qt.WindowTransparentForInput` for click-through top-level Qt windows.

### Medium Severity

- **QT-5: Missing `LC_NUMERIC=C` reset before `libmpv` init & leaked `mpv_handle*`** (`app/relaytv_app/qt_shell_app.py:1877-1927`, `app/relaytv_app/qt_shell_engine.py:1138-1244`).
- **QT-6: `QtControlSocketServer` blocking 0.5s ack, unbounded clients/queues & `/tmp` fallback** (`app/relaytv_app/qt_control_ipc.py:41-49, 134-391`).
- **QT-7: `_NativeIdleLayer` HTTP replies lack timeouts & poll while hidden** (`app/relaytv_app/qt_shell_widgets.py:521-596`).
- **OPS-1: `container_entrypoint.py` headless & slot-promotion gaps** (`app/relaytv_app/container_entrypoint.py:224-625, 845-1244`, `app/Dockerfile:63-65`): Unbounded `xdpyinfo`, missing `x11-utils` in headless image, leaked `Xvfb`, unhardened `/tmp/{xvfb,x11vnc}.log`, non-atomic `_write_json_file()`, missing `flock` on `run_yt_dlp_update()`.
- **QT-8: `SubprocessMpvEngine.runtime_snapshot()` unhandled IPC exception & `last_ts` reset** (`app/relaytv_app/qt_shell_engine.py:1572-1580, 1919-1966`).
- **OPS-2: Shell bugs in `scripts/host-ops.sh` & `scripts/validate-native-qt-telemetry.sh`** (`scripts/host-ops.sh:111-155, 318-375, 905-1082`, `scripts/validate-native-qt-telemetry.sh:104-127`): Curl-config `\r\n` injection, ignored `--native-playback`/`--stable-playback` flags, leaked soak temp files, unescaped JSON, hardcoded `/usr/bin/python3`, `bash -lc` quoting hazard.

---

## Integrations, Streaming Proxies & Route Layer Findings

### High Severity

1. **CR-2: Picking a Jellyfin track can select a different one**
   - **Location:** `app/relaytv_app/integrations/jellyfin_service.py:2830-2875`
   - **Problem:** `_try_set_mpv_track()` awards up to ~40 points for a language match vs 20 (`ff-index`) or 18 (`src-id`) for the exact stream picked. When Jellyfin and mpv disagree on the picked track's language tag (`und` or empty on stream 2 while stream 1 is `eng`), stream 1 wins and reports success for both audio and subtitles.
   - **Fix:** Make exact stream-index matches strictly outrank any language score (language only breaks ties or applies when no index matches), and stop accepting language-only matches during confirmation when an index was requested.

2. **INT-1: SQLite connection / file-descriptor leak on every `IptvStore` call**
   - **Location:** `app/relaytv_app/integrations/iptv_store.py:34-39, 173-633`
   - **Problem:** Every method uses `with self._lock, self._connect() as conn:`. In Python `sqlite3`, `Connection.__exit__` commits/rolls back but never closes the connection/FD. `list_sources()` runs on every status/SSE update; also lacks WAL mode and creates DB before `chmod 0o600`.
   - **Fix:** Close connections via `contextlib.closing(self._connect())` (or `@contextmanager`), enable `PRAGMA journal_mode = WAL`, and pre-create with `0o600`.

3. **INT-2: Jellyfin unclamped backoff `OverflowError` breaks heartbeat & control socket after ~17h outage**
   - **Location:** `app/relaytv_app/integrations/jellyfin_receiver.py:4304-4308, 4786-4796`
   - **Problem:** `_register_backoff_sec(failures)` computes `base * (2 ** (f - 1))` without clamping. At `failures = 1025`, `3.0 * (2 ** 1024)` raises `OverflowError` inside `_heartbeat_worker()`, permanently skipping `_ensure_control_socket()` and hammering registration every 5s.
   - **Fix:** Clamp exponent `steps = max(0, min(f - 1, 32))`.

4. **INT-3: Post-`play_now` network call in `jellyfin_service` clobbers `NOW_PLAYING` & watch attribution**
   - **Location:** `app/relaytv_app/integrations/jellyfin_service.py:5384-5485`
   - **Problem:** After `play_now()`, `handle_command()` runs a blocking HTTP GET (`_get_item_detail_for_source`, up to 5s) with no intent guard and unconditionally calls `playback_service.update_now_playing(now)` + `emit_playback_start_hint()`, overwriting any concurrent stop or competing play.
   - **Fix:** Reuse already-fetched detail (or fetch before `play_now`) and gate post-play updates with `player.apply_playback_intent(...)`.

5. **INT-4: Unbounded upstream HTTP reads (`resp.read()`) in Jellyfin & custom browse clients (OOM risk)**
   - **Location:** `app/relaytv_app/integrations/browse_service.py:663-778`, `app/relaytv_app/integrations/jellyfin_receiver.py:664-4023`
   - **Problem:** Unlike `plex_client.py` (8 MiB) and `seerr_client.py` (4 MiB), Jellyfin/Emby JSON calls (including `Limit=5000` catalog reads and `_format_http_error`) call unbounded `resp.read()`.
   - **Fix:** Add a shared bounded read helper (`max_bytes + 1` cap).

6. **API-1: Unshielded `finally:` cleanup in async upload handlers leaks FDs & partial files on cancellation**
   - **Location:** `app/relaytv_app/routes/uploads.py:296-318, 380-383, 515-534`
   - **Problem:** `finally:` runs `await run_in_threadpool(...)` without `anyio.CancelScope(shield=True)` and catches only `Exception`. Client disconnect/shutdown cancels the first `await`, skipping close and cleanup.
   - **Fix:** Wrap cleanup inside `anyio.CancelScope(shield=True)` (or run a single shielded sync cleanup helper).

7. **API-2: Event-loop blocking (`postlive_stream`, `ingest_media_play`) & X11 overlay SSE 15s ping churn**
   - **Location:** `app/relaytv_app/routes/postlive.py:30-38`, `app/relaytv_app/postlive_relay.py:451-475`, `app/relaytv_app/routes/uploads.py:462-474`, `app/relaytv_app/routes/realtime.py:70-117`
   - **Problem:** `postlive_stream` performs sync disk reads on the asyncio loop and `ingest_media_play` runs blocking Qt IPC/subprocess toast fallback on the loop; `_x11_overlay_sse` pings every `15.0s` (matching `x11_overlay.js:615`'s 15s stale threshold) and omits `Cache-Control: no-cache`, `X-Accel-Buffering: no`, and `request.is_disconnected()`.
   - **Fix:** Offload blocking I/O to worker threads; lower `_x11_overlay_sse` ping to `5.0s` with anti-buffering headers and disconnect check.

### Medium Severity

- **API-3:** `debug_log()` silently drops all messages under `RELAYTV_DEBUG=1` (inherits `INFO`) & lacks URL/token redaction (`app/relaytv_app/debug.py:70-168`).
- **API-4:** `POST /play_at` unbounded sleeping threads & `NaN`/`Infinity` float 500s / `POST /volume {"set": NaN}` → `200.0` (`app/relaytv_app/routes/playback.py:52-668`, `app/relaytv_app/routes/overlay.py:49-552`).
- **API-5:** Unauthenticated GET DoS vectors on `/idle/weather`, `/qr/connect.svg`, and `i18n.negotiate_accept_language` (`app/relaytv_app/routes/idle.py:232-268`, `app/relaytv_app/i18n.py:412-463`).
- **API-6:** WebSocket missing send timeouts & subscriber caps (`app/relaytv_app/routes/realtime.py:178-210, 538-573`).
- **API-7:** Plex/Browse upstream socket & transcode leak when stream never iterates (`app/relaytv_app/routes/plex.py:258-276`, `app/relaytv_app/routes/browse.py:314-339`).
- **API-8:** `POST /ingest/media/play` leaks raw internal `now_playing` including server path (`app/relaytv_app/routes/uploads.py:450-508`).
- **INT-5:** `jellyfin_ws.py` partial thread death (`ensure_running()` ignores `worker.is_alive()`) & `jellyfin_receiver.py` premature stopped-dedupe / per-request opener rebuild (`app/relaytv_app/integrations/jellyfin_ws.py:516-545`, `app/relaytv_app/integrations/jellyfin_receiver.py:121-139, 4726-4779`).
- **INT-6:** `browse_service.py` raw error leakage, slow-server head-of-line blocking, O(N²) dedupe bugs (conflicting `tmdb_id` / same `source_id`), and custom Plex ignoring `audio_id`/`subtitle_id`/`max_bitrate` (`app/relaytv_app/integrations/browse_service.py:868-1285, 3667-3755`).
- **INT-7:** IPTV parse-time DNS DoS (up to 100k channels), `logo_url` credential leak, unsanitized `#EXTVLCOPT` headers, and concurrent delete `AssertionError` (`app/relaytv_app/integrations/iptv_service.py:308-395, 791-830`).
- **PIPE-1:** Lifecycle & DoS defects across `seerr_sessions.py:47-146` (128-flow lockout, duplicate cookie bug, cross-user 401 cache poisoning), `seerr_client.py:148-169` / `plex_client.py:130-151` (malformed redirect port `ValueError`), `plex_auth.py:204-605` / `plex_service.py:1328-1535` (unbounded `_flows`, unrefreshed shared JWTs, non-expiring direct-stream refs, suppressed `"stopped"` retries), `discovery_mdns.py:44,339-487` (unbounded `_DISCOVERED`), `youtube_playlist.py:26-309` (64-job 1h lockout & uninterruptible `subprocess.run`), `postlive_relay.py:323-677` (`/tmp` workdirs bypassing disk cap, zombies, spool-prune race), and `resolver.py:1948-2257` (`_RESOLVE_INFLIGHT` / `_YTDLP_INFO_INFLIGHT` races).
- **API-9:** Route consistency bugs in `routes/queue.py:841-878` (unlocked `queue_dedupe`), `routes/overlay.py:581-656` (double Qt toast fallback), and `routes/settings.py:466-484` (repointing `jellyfin_server_url` leaves `jellyfin_username`/`jellyfin_user_id`).

### Low Severity

- **CR-7: Empty Seerr language caches English as server default** (`app/relaytv_app/integrations/seerr_service.py:867`): `_enrich_request_metadata()` keys empty `language=""` under `"__default__"` while `_fetch_request_metadata()` turns `""` into `"en"`. No current HTTP caller passes `""`; pass `None` when empty.

---

## Frontend Web UI & TV Surface Findings

### High Severity

1. **UI-1: `jellyfin.js` `__jfBusy` permanently stuck `true` on aborted series load (deadlock + infinite timer loops)**
   - **Location:** `app/relaytv_app/static/ui/jellyfin.js:2071-2180, 582-590, 2219-2220`, `app/relaytv_app/static/ui/app.js:2258-2270`
   - **Problem:** `loadJellyfinTvSeriesDetail()` sets `__jfBusy = true`, but `finally` only clears it if `_jfBrowseRequestIsCurrent(request)` is true. Aborting via tab switch/search leaves `__jfBusy === true` forever, disabling `reconnectJellyfin()` and starting infinite 150ms/700ms retry loops.
   - **Fix:** Track the active series-detail request explicitly or clear `__jfBusy` in `_jfAbortBrowseRequest()`.

2. **UI-2: `x11_overlay.js` stale watchdog kills freshly reconnected WebSockets immediately**
   - **Location:** `app/relaytv_app/static/overlay/x11_overlay.js:30, 539-625`
   - **Problem:** `_overlayLastEventTs` is never reset on reconnect and there is no transport-birth grace window (unlike `app.js:2426`). After a >15s outage, the 10s watchdog immediately retires a freshly opened WS as `stream_stale`, triggering a 60s WS cooldown and SSE fallback thrash.
   - **Fix:** Track `_overlayTransportBornTs = Date.now()` on connect and skip stale retirement within 15s.

3. **UI-3: `app.js` `loadSettingsUi()` ignores non-OK `/settings` responses and overwrites form with empty defaults**
   - **Location:** `app/relaytv_app/static/ui/app.js:4638-4655`
   - **Problem:** Calls `await setRes.json()` without checking `setRes.ok`. On HTTP 401/500 JSON errors, form inputs and `__settingsBaseline` reset to blank/default values — clicking Save overwrites real server configuration.
   - **Fix:** Check `setRes.ok`, show `#settingsErrorBanner`, and disable Save until a valid snapshot loads.

### Medium Severity

- **CR-3: Seerr detail panel sticks on "Loading…" after a locale change** (`app/relaytv_app/static/ui/seerr.js:762-777`): `_seerrRerenderOnLocaleChange()` only treats the detail panel as open once `__seerrDetailItem` is set (false during initial fetch). `_seerrInvalidateCachedCatalog()` aborts the in-flight fetch, `openSeerrDetail()` ignores the abort, and nothing re-requests the item. Remember `(media_type, media_id)` on open and re-request on locale change.
- **UI-4: History stack corruption on force-close in `plex.js` & `jellyfin.js`** (`app/relaytv_app/static/ui/plex.js:816-826`, `app/relaytv_app/static/ui/jellyfin.js:197-207`, `app/relaytv_app/static/ui/app.js:5221-6246`): Unlike `seerr.js`/`iptv.js` (fixed & tested in `tests/js/api_client_and_nav.test.js:604`), `closePlexShell({force: true})` and `closeJellyfinShell({force: true})` omit `__uiNavPendingForcePops += 1`.
- **UI-5: Out-of-order async UI races** (`plex.js:727-793`, `seerr.js:649-688`, `iptv.js:907-918`, `app.js:2712-2877`).
- **UI-6: `api_client.js` capture-phase `Enter` hijacks Cancel button** (`app/relaytv_app/static/ui/api_client.js:334-347`).
- **UI-7: Offline weather/settings save unhandled rejections & duplicate submit** (`app/relaytv_app/static/ui/app.js:3436-3513, 6015-6159`).
- **UI-8: Scrubber window listener leak & hardcoded English link tip** (`app/relaytv_app/static/ui/app.js:1398-1413, 278-297`, `app/relaytv_app/static/ui/index.html:87`).

---

## Closed / Verified Non-Issues on `main` (`15b96c6`)

- **Jellyfin language preference lost on an idle Qt shell:** Not present on `15b96c6`; the loader sends language options with the load request (`ja,jpn`).
- **`api_client.js` unit coverage & `scripts/core-ui-smoke.js` token modal:** Already present on `15b96c6` (`tests/js/api_client_and_nav.test.js` adds 10 tests; `core-ui-smoke.js` drives `#relaytvApiTokenModal`).
- **Stale inventory docs & local hybrid-checkout test failures:** Affected one local working tree only, not `main`.

---

## Maintainability & Test-Suite Hygiene

- **God modules:** `app/relaytv_app/player.py` (9,978 LOC, 363 top-level defs, 22 module-level locks); `app/relaytv_app/static/ui/app.js` (6,533 LOC) and `jellyfin.js` (3,045 LOC) forcing ~19 JS test files into regex/indexOf source-slicing into `vm.runInNewContext`.
- **Route shim drift:** `app/relaytv_app/routes/__init__.py:201-250` duplicates and shadows `_ui_event_push_jellyfin` and `_jellyfin_integration_command_impl` from `routes/jellyfin.py`.
- **Test polish:** `tests/test_jellyfin_ws.py` has 10 real `time.sleep(1.0–5.0)` calls; `tests/test_plex_inventory.py:90-98` does not assert `glob("plex_*.py")` is non-empty.

---

## Prioritized Fix Plan (Parallel PR Tracks)

Each fix requires the revert proof from `AGENTS.md`; playback changes (`CR-1`, `CR-2`, `CR-4`, `CORE-1`–`CORE-6`, `QT-1`–`QT-4`) also require real-device playback verification before release.

1. **Track A (`fix/installer-test-hermeticity`):** `CR-8` (failing `sudo` stub in `test_installer_portability.py` + sibling audit) + `SEC-6` (`detect_render_gid` `^[1-9][0-9]*$`).
2. **Track B (`fix/media-language-and-track-selection`):** `CR-1`, `CR-4`, `CR-5` (live subtitle `"off"` bookkeeping + Qt shell `no` + docs/startup warning) and `CR-2` (Jellyfin exact stream-index precedence).
3. **Track C (`fix/p0-security-boundaries`):** `SEC-1` (IPTV public-only opener), `SEC-2` (thumbnail SSRF + ffmpeg whitelist), `SEC-3` (peer `/peers/identity` token leak + `device_id` pinning), `SEC-4` (`youtube_id_from_url` validation), `SEC-5` + `API-1` (upload MIME canonicalization + `nosniff` + shielded `finally:` cleanup), `SEC-7` (URL boundary backslash/IPv6).
4. **Track D (`fix/p0-playback-ipc-and-integrations`):** `CORE-1` (`mpv_ipc` `request_id`/event filtering), `CORE-2` (`reconcile_status_session` dirty check + unlock persist), `CORE-3` (`_ACTIVE_HTTP_HEADERS` after `stop_mpv`), `CORE-5` (`update_settings` persist-first/rollback), `INT-1` (`IptvStore` `closing` + WAL + `0600`), `INT-2` (`jellyfin_receiver` backoff clamp).
5. **Track E (`fix/p0-qt-shell-and-ui-stability`):** `QT-1` (self-pipe shutdown + OpenGL `makeCurrent()`/`aboutToBeDestroyed`), `QT-2` (`cursor_widgets` leak), `QT-3` (HiDPI `paintGL`), `QT-4` (`cairo.Region` + `WindowTransparentForInput`), `API-2` (`_x11_overlay_sse` 5s ping/headers), `UI-1` (`jellyfin.js` `__jfBusy`), `UI-2` (`x11_overlay.js` reconnect grace), `UI-3` (`loadSettingsUi` `!setRes.ok`), `CR-3` (`seerr.js` locale-change detail reload), `UI-4` (`plex.js`/`jellyfin.js` force-pop), `UI-6` (`api_client.js` Enter on Cancel).
6. **Follow-ups (P1/P2):** `CR-6`, `CR-7`, remaining P1 reliability/DoS fixes (`INT-3`, `INT-4`, `API-3`–`API-9`, `CORE-4`, `CORE-6`–`CORE-13`, `OPS-1`/`OPS-2`, `PIPE-1`), and structural decomposition.
