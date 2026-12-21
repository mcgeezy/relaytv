# Core Review: Media Language and Localization

- **Date:** 2026-12-20
- **Baseline:** `main` at `15b96c6` (v0.14.1)
- **Status:** 6 bugs open, 2 minor items open, no fixes applied yet

## Scope

This covers the media-language and localization code added in
[#191](https://github.com/mcgeezy/relaytv/pull/191): language priority lists,
live subtitle and audio settings, Jellyfin track selection, and the Seerr
catalog language.

It is not a whole-repository audit. The resolver, queue, device sync, IPTV,
upload, auth and installer code were not reviewed.

The findings came from a review of an older working tree. Each one was then
checked again on the baseline above, and only those that still apply are listed
as open. File and line references are to the baseline commit.

## Summary

| ID | Priority | Finding | Location |
|---|---|---|---|
| CR-1 | High | Subtitles stay off after "Always off" is undone | `routes/settings.py:765`, `:824` |
| CR-2 | High | Picking a Jellyfin track can select a different one | `integrations/jellyfin_service.py:2840` |
| CR-8 | High | Running the test suite can overwrite a live install | `tests/test_installer_portability.py:1611` |
| CR-3 | Medium | Seerr detail panel sticks on "Loading…" after a locale change | `static/ui/seerr.js:762` |
| CR-4 | Medium | Qt shell launch treats Norwegian (`no`) as "off" | `player.py:1076` |
| CR-5 | Medium | `no` changed meaning from "off" to Norwegian without notice | `config.py:44` |
| CR-6 | Low | Many languages do not match their three-letter codes | `config.py:50` |
| CR-7 | Low | Empty Seerr language caches English as the server default | `integrations/seerr_service.py:867` |

## Open findings

### CR-1: Subtitles stay off after "Always off" is undone

**Problem.** The live settings handler sets mpv's `sid`, `sub-auto` and `slang`
directly. It never updates `player._LAST_MPV_SUB_FORCED_OFF` or
`_ACTIVE_LANG_OVERRIDES`, which the loader uses to decide whether subtitles need
to be turned back on.

**Reproduced.** The real handler and loader were driven against a real mpv
process (classic backend). The next file had a default English subtitle track.

| Setting changes during playback | Next item, classic mpv | Next item, Qt shell |
|---|---|---|
| unset → off → Auto | Subtitles off | No reset sent |
| `en` → off → Auto | Subtitles off | Reset sent |
| unset → off → `en` | Subtitles off | Reset sent |

The Qt column was checked from the options the player sends and the properties
the shell derives from them, not on a running Qt shell.

**Fix.** Send live subtitle changes through one player function that also
updates the bookkeeping. `_sync_mpv_language_preferences` is close, but both the
household and `jellyfin_sub_lang` branches need to use it. Leaving "off" must
restore `sid=auto` and `sub-auto`.

**Test.** Cover all three sequences and assert that the next load restores
`sid`. The existing live-settings test stops before the next load.

### CR-2: Picking a Jellyfin track can select a different one

**Problem.** `_try_set_mpv_track` adds up to about 40 points for a language
match, but only 20 (`ff-index`) or 18 (`src-id`) for the exact stream the user
picked. Before #191 the language bonus was 6, so the picked stream won.

**Reproduced.** The user picks stream 2, which Jellyfin labels `eng`. mpv
reports stream 1 as `eng`.

| mpv language tag on stream 2 | Track selected |
|---|---|
| `eng` | 2 (correct) |
| `und` | 1 (wrong), reported as success |
| empty | 1 (wrong), reported as success |

It only happens when Jellyfin and mpv disagree about the picked track's
language. Audio and subtitles share this code.

**Fix.** Make an exact stream match outrank any language score. Use the language
score only to break ties or when no stream index matches. The confirmation step
should also stop accepting a language match when an index was requested.

**Test.** Use a track list where the picked stream is untagged and another
stream carries the requested language.

### CR-3: Seerr detail panel sticks on "Loading…" after a locale change

**Problem.** `_seerrRerenderOnLocaleChange` treats the detail panel as open only
when `__seerrDetailItem` is set, which is not true during the first fetch. It
then calls `_seerrInvalidateCachedCatalog`, which aborts that fetch.
`openSeerrDetail` ignores the abort, and nothing requests the item again.

**Reproduced.** With the `seerr_ui.test.js` fixture, a locale change during the
first detail request leaves the panel open on "Loading Dune…" with no second
request. Closing and reopening the panel recovers it.

**Fix.** Remember the media type and ID when the panel opens, and use those to
re-request the item after a locale change.

**Test.** Hold the first detail response, change the locale, then assert that a
request goes out in the new language and the panel renders.

### CR-4: Qt shell launch treats Norwegian (`no`) as "off"

**Problem.** `_start_qt_shell` still uses the old list of "off" spellings, which
includes `no`. `_build_mpv_args` compares against `"off"` only.

**Reproduced.** Launching with `sub_lang=no` passes no `--sub-lang`. Launching
with `nb` passes `--sub-lang=nb,nob,nor`.

**Impact.** The startup sync sets `slang` once mpv is ready, so later items
should be unaffected. The risk is the first item after a cold start, if mpv
picks its tracks before the sync runs. That timing was not tested. `nb` is a
workaround.

**Fix.** Use `sub_lang == "off"`, as `_build_mpv_args` does.

**Test.** Assert that the launch arguments for `no` include `--sub-lang`.

### CR-5: `no` changed meaning from "off" to Norwegian without notice

**Problem.** Up to v0.13, `sub_lang`, `jellyfin_sub_lang` and their environment
variables accepted `no` as "off". Since v0.14.0 it means Norwegian. The change
is not in the changelog, the release highlights or the operator docs.

**Reproduced.** `normalize_media_lang_list("no", allow_off=True)` returns `no`,
not `off`.

**Impact.** Anyone who disabled subtitles with `no` may see them again after
upgrading. The settings UI offers `off`, so this mostly affects
`RELAYTV_SUB_LANG`, `RELAYTV_JELLYFIN_SUB_LANG` and API clients.

**Decision needed.** An automatic migration is no longer safe, because a `no`
saved since v0.14.0 may really mean Norwegian. The recommended fix is to keep
the new meaning, document it in `API.md` and `JELLYFIN_OPERATIONS.md`, and log a
startup warning when the value is exactly `no`.

### CR-6: Many languages do not match their three-letter codes

**Problem.** `MEDIA_LANG_ISO_MAP` covers the shipped locales and some common
extras, but the setting accepts any language code. A preference for `vi` never
matches a track tagged `vie`.

**Reproduced.** No match for `vi`, `hi`, `th`, `id`, `ms`, `fa`, `bg`, `hr`,
`sr`, `sk`, `sl`, `ca`, `ta`, `te`, `bn`, `et`, `lv`, `lt` or `is` against their
three-letter codes.

**Fix.** Replace the hand-written map with a complete ISO 639-1 to 639-2 table.

### CR-7: Empty Seerr language caches English as the server default

**Problem.** `_enrich_request_metadata` files an empty `language` under the
`__default__` cache key, but `_fetch_request_metadata` turns the same empty
value into `en`.

**Impact.** None today. The HTTP route never passes an empty string, so only a
future internal caller could trigger it. Found by reading the code.

**Fix.** Pass `None` to the fetch when the language is empty.

### CR-8: Running the test suite can overwrite a live install

**Problem.** `test_bootstrap_discovers_existing_install_from_outside_dir_and_supports_update_flag`
puts a fake `docker` on `PATH` but not a fake `sudo`. In its second half the
fake reports no container, so `install.sh` falls back to
`sudo -n docker inspect relaytv`. With passwordless sudo that reaches the real
Docker, finds the real install, and `--update --yes` updates it.

**Reproduced.** This happened during this review, on a host running RelayTV from
`/opt/relaytv`. The test failed, and the run rewrote `docker-compose.yml`,
`.env`, `docker-compose.override.yml`, `install.sh` and three files in
`scripts/`. The checkout and the install were both v0.14.1, so the only content
changes were a `# discovered v2` line in the compose file and a new timestamp
in `.env`. The container was not restarted. From a different branch, that
branch's installer files would have been written instead.

**Impact.** Affects any development machine that also runs RelayTV and has
passwordless sudo. CI is unaffected because it has no `relaytv` container.

**Fix.** Add a failing `sudo` stub to the test's `fake_bin`. With such a stub on
`PATH`, the test passed and the live files were untouched. Check the other
installer tests for the same gap.

## Closed during verification

- **Jellyfin language preference lost on an idle Qt shell.** Not present on the
  baseline. The loader now sends language options with the load request. With a
  household preference of `en` and a Jellyfin preference of `ja`, the shell
  receives `ja,jpn`.
- **Stale inventory docs and tests.** This affected one local working tree, not
  `main`.

## Baseline checks

Run on an unmodified checkout of the baseline:

| Check | Result |
|---|---|
| `pytest` | 2341 passed, 1 failed (CR-8, caused by the host) |
| `node --test` | 164 passed |
| `ruff check`, `node --check`, overlay script check | Passed |
| CI on `main` | Passed |

The local run used Python 3.14 with system packages, not the pinned CI
environment.

## Suggested order

1. CR-8 first, so the suite is safe to run on a RelayTV host.
2. CR-1, CR-4 and CR-5 in one `fix:` pull request, since all three concern how
   "off" is handled.
3. CR-2 on its own, because it changes track selection.
4. CR-3 on its own, as it is UI only.
5. CR-6 and CR-7 as follow-ups.

Each fix needs the revert proof described in `AGENTS.md`. CR-1, CR-2 and CR-4
change playback, so they also need a check on a real device.
