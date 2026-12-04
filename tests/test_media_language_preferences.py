# SPDX-License-Identifier: GPL-3.0-only
"""Tests for unified audio and subtitle language priority lists across sources."""

from __future__ import annotations

from urllib.parse import parse_qsl, urlsplit

import pytest

from relaytv_app import player, routes, state
from relaytv_app.config import normalize_media_lang_list, runtime_config
from relaytv_app.integrations import browse_service, jellyfin_service, plex_auth, plex_service
from relaytv_app.integrations.plex_client import PlexError
from relaytv_app.routes import settings as settings_routes


# ---------------------------------------------------------------------------
# 1. Canonical Priority-List Normalizer
# ---------------------------------------------------------------------------


def test_normalize_media_lang_list_variants() -> None:
    assert normalize_media_lang_list("") == ""
    assert normalize_media_lang_list(None) == ""
    assert normalize_media_lang_list("   ") == ""
    assert normalize_media_lang_list("JA, en_US ; eng") == "ja,en-us,eng"
    assert normalize_media_lang_list("JA, en_US ; invalid!! ; 123 ; a") == "ja,en-us"
    # Deduplicates preserving first-seen priority order.
    assert normalize_media_lang_list("ja, EN, ja, es-419, en") == "ja,en,es-419"
    # Caps at 8 tags.
    assert (
        normalize_media_lang_list("en,es,de,fr,pt,ja,pl,ar,he,ko")
        == "en,es,de,fr,pt,ja,pl,ar"
    )
    # Off spellings only apply when allow_off=True; never accepted as a language tag.
    for spelling in ("off", "OFF", "none", "disabled", "false", "0"):
        assert normalize_media_lang_list(spelling, allow_off=True) == "off"
        assert normalize_media_lang_list(spelling, allow_off=False) == ""
    assert normalize_media_lang_list(False, allow_off=True) == "off"
    assert normalize_media_lang_list(False, allow_off=False) == ""
    # ISO-639-1 Norwegian ("no") must remain a valid language tag, not "off".
    assert normalize_media_lang_list("no,en", allow_off=True) == "no,en"
    assert normalize_media_lang_list("no", allow_off=True) == "no"


# ---------------------------------------------------------------------------
# 2. Direct-Stream mpv --alang / --slang & Live Settings Application
# ---------------------------------------------------------------------------


def test_build_mpv_args_priority_lists_and_provider_precedence(monkeypatch) -> None:
    monkeypatch.setattr(state, "get_now_playing", lambda: None)
    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {
            "audio_lang": "ja,en",
            "sub_lang": "en,es",
            "jellyfin_audio_lang": "fr",
            "jellyfin_sub_lang": "de",
        },
    )
    # Direct HTTP stream uses household audio_lang/sub_lang, NOT jellyfin overrides.
    direct_args = player._build_mpv_args("https://example.com/movie.mkv", None, mode="x11")
    assert "--alang=ja,jpn,en,eng" in direct_args
    assert "--slang=en,eng,es,spa" in direct_args
    assert "--sub-auto=fuzzy" in direct_args

    # Explicit "off" emits --sid=no and omits --slang.
    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {"audio_lang": "he,ar", "sub_lang": "off"},
    )
    off_args = player._build_mpv_args("https://example.com/movie.mkv", None, mode="x11")
    assert "--alang=he,heb,iw,ar,ara" in off_args
    assert "--sid=no" in off_args
    assert not any(a.startswith("--slang=") for a in off_args)

    # Empty audio_lang on direct stream stays unset even if jellyfin_audio_lang is set.
    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {"audio_lang": "", "jellyfin_audio_lang": "ja", "sub_lang": ""},
    )
    unset_direct = player._build_mpv_args("https://example.com/movie.mkv", None, mode="x11")
    assert not any(a.startswith("--alang=") for a in unset_direct)
    assert not any(a.startswith("--slang=") for a in unset_direct)

    # Jellyfin/Emby items honor jellyfin overrides first, falling back to household defaults.
    monkeypatch.setattr(state, "get_now_playing", lambda: {"provider": "jellyfin"})
    jf_override = player._build_mpv_args("https://jf.local/Videos/1/stream", None, mode="x11")
    assert "--alang=ja,jpn" in jf_override

    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {"audio_lang": "pl,pt", "jellyfin_audio_lang": "", "sub_lang": "fr"},
    )
    jf_inherited = player._build_mpv_args("https://jf.local/Videos/1/stream", None, mode="x11")
    assert "--alang=pl,pol,pt,por" in jf_inherited
    assert "--slang=fr,fra,fre" in jf_inherited


def test_live_settings_apply_updates_mpv_and_jellyfin_tracks(monkeypatch) -> None:
    mpv_calls: list[tuple[str, object]] = []
    jf_audio_calls: list[str] = []
    jf_sub_calls: list[tuple[str, bool]] = []
    stored = {
        "audio_lang": "",
        "sub_lang": "",
        "jellyfin_audio_lang": "",
        "jellyfin_sub_lang": "",
    }

    monkeypatch.setattr(routes.state, "get_settings", lambda: dict(stored))

    def _fake_update(patch: dict) -> dict:
        stored.update(patch)
        return dict(stored)

    monkeypatch.setattr(routes.state, "update_settings", _fake_update)
    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(routes.player, "mpv_set", lambda k, v: mpv_calls.append((k, v)))
    monkeypatch.setattr(
        jellyfin_service,
        "try_set_mpv_audio_track",
        lambda **kwargs: jf_audio_calls.append(str(kwargs.get("language") or "")) or True,
    )
    monkeypatch.setattr(
        jellyfin_service,
        "try_set_mpv_subtitle_track",
        lambda **kwargs: jf_sub_calls.append(
            (str(kwargs.get("language") or ""), bool(kwargs.get("off")))
        )
        or True,
    )

    # 1. Direct stream: live-updates expanded alang/slang and syncs runtime_config.
    monkeypatch.setattr(state, "NOW_PLAYING", {"provider": "youtube"})
    res = settings_routes.update_settings(
        settings_routes.SettingsReq(audio_lang="JA, en_US ; bad!!", sub_lang="en,es")
    )
    assert res["settings"]["audio_lang"] == "ja,en-us"
    assert res["settings"]["sub_lang"] == "en,es"
    assert runtime_config.snapshot().raw("RELAYTV_AUDIO_LANG") == "ja,en-us"
    assert runtime_config.snapshot().raw("RELAYTV_SUB_LANG") == "en,es"
    assert ("alang", "ja,jpn,en-us,en,eng") in mpv_calls
    assert ("slang", "en,eng,es,spa") in mpv_calls
    assert "audio_lang" in res["live_applied"]
    assert "sub_lang" in res["live_applied"]
    assert jf_audio_calls == []

    # 2. Disabling subtitles on direct stream turns sid off.
    mpv_calls.clear()
    settings_routes.update_settings(settings_routes.SettingsReq(sub_lang="off"))
    assert ("sub-auto", "no") in mpv_calls
    assert ("slang", "") in mpv_calls
    assert ("sid", "no") in mpv_calls

    # 3. Active Jellyfin playback without source override inherits live household updates.
    mpv_calls.clear()
    monkeypatch.setattr(state, "NOW_PLAYING", {"provider": "jellyfin"})
    settings_routes.update_settings(
        settings_routes.SettingsReq(audio_lang="es,en", sub_lang="fr,en")
    )
    assert jf_audio_calls == ["es,en"]
    assert jf_sub_calls == [("fr,en", False)]

    # 4. When Jellyfin has an explicit override, updating household audio_lang does not clobber it.
    jf_audio_calls.clear()
    stored["jellyfin_audio_lang"] = "ja"
    settings_routes.update_settings(settings_routes.SettingsReq(audio_lang="de"))
    assert jf_audio_calls == []


# ---------------------------------------------------------------------------
# 3. Jellyfin/Emby & Unified Browse Priority-List Inheritance
# ---------------------------------------------------------------------------


def test_jellyfin_priority_fallback_and_source_override(monkeypatch) -> None:
    detail = {
        "audio_streams": [
            {"index": 1, "language": "eng"},
            {"index": 2, "language": "spa"},
        ],
        "subtitle_streams": [
            {"index": 5, "language": "eng"},
            {"index": 6, "language": "spa"},
        ],
    }
    monkeypatch.setattr(
        jellyfin_service, "_get_item_detail_for_source", lambda *args, **kwargs: detail
    )

    # Household audio_lang="ja,es,en" skips missing ja and picks spa (index 2) over eng (index 1).
    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {
            "audio_lang": "ja,es,en",
            "sub_lang": "fr,es,en",
            "jellyfin_audio_lang": "",
            "jellyfin_sub_lang": "",
        },
    )
    audio_idx, sub_idx = jellyfin_service.preferred_stream_indices("item-42")
    assert audio_idx == "2"
    assert sub_idx == "6"

    # Explicit jellyfin_audio_lang="en" overrides household audio_lang="ja,es,en".
    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {
            "audio_lang": "ja,es,en",
            "sub_lang": "off",
            "jellyfin_audio_lang": "en",
            "jellyfin_sub_lang": "",
        },
    )
    audio_idx2, sub_idx2 = jellyfin_service.preferred_stream_indices("item-42")
    assert audio_idx2 == "1"
    assert sub_idx2 == "-1"


def test_jellyfin_try_set_mpv_track_respects_priority_order(monkeypatch) -> None:
    tracks = [
        {"id": 1, "type": "audio", "lang": "eng", "selected": True},
        {"id": 2, "type": "audio", "lang": "spa", "selected": False},
        {"id": 3, "type": "sub", "lang": "eng", "selected": False},
        {"id": 4, "type": "sub", "lang": "heb", "selected": False},
    ]
    selected: dict[str, object] = {}

    def _mpv_set(prop: str, val: object) -> None:
        selected[prop] = val
        if prop == "aid":
            for tr in tracks:
                if tr["type"] == "audio":
                    tr["selected"] = tr["id"] == val
        elif prop == "sid":
            for tr in tracks:
                if tr["type"] == "sub":
                    tr["selected"] = tr["id"] == val

    monkeypatch.setattr(player, "mpv_get", lambda prop: list(tracks) if prop == "track-list" else None)
    monkeypatch.setattr(player, "mpv_set", _mpv_set)

    assert jellyfin_service.try_set_mpv_audio_track(language="ja,es,en") is True
    assert selected["aid"] == 2

    assert jellyfin_service.try_set_mpv_subtitle_track(language="ar,he,en") is True
    assert selected["sid"] == 4


def test_unified_browse_custom_jellyfin_inherits_household_priority(monkeypatch) -> None:
    server = {
        "id": "custom_jf",
        "name": "Anime JF",
        "type": "jellyfin",
        "url": "http://jf-custom.local",
        "api_key": "tok",
    }
    detail = {
        "id": browse_service.encode_item_id("custom_jf", "item-9"),
        "title": "Spirited Away",
        "type": "movie",
        "audio_streams": [
            {"index": 1, "language": "eng"},
            {"index": 2, "language": "spa"},
        ],
        "subtitle_streams": [
            {"index": 3, "language": "eng"},
            {"index": 4, "language": "spa"},
        ],
    }
    captured: list[dict] = []

    monkeypatch.setattr(browse_service, "_find_server_by_id", lambda sid: server if sid == "custom_jf" else None)
    monkeypatch.setattr(browse_service, "_resolve_custom_jf_auth", lambda _s: ("http://jf-custom.local", "tok", "u1"))
    monkeypatch.setattr(browse_service, "get_unified_item_detail", lambda _id, refresh=False: dict(detail))
    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {
            "audio_lang": "ja,es,en",
            "sub_lang": "en,es",
            "jellyfin_audio_lang": "",
            "jellyfin_sub_lang": "",
        },
    )
    monkeypatch.setattr(
        browse_service.playback_service,
        "play_now",
        lambda item, **kwargs: captured.append(dict(item)) or item,
    )

    browse_service.perform_unified_action(detail["id"], "play_now")
    assert len(captured) == 1
    assert captured[0]["jellyfin_audio_stream_index"] == "2"
    assert captured[0]["jellyfin_subtitle_stream_index"] == "3"
    q = dict(parse_qsl(urlsplit(captured[0]["url"]).query))
    assert q["audioStreamIndex"] == "2"
    assert q["subtitleStreamIndex"] == "3"


# ---------------------------------------------------------------------------
# 4. Plex Priority-List Inheritance & Direct-Mode Safety Guard
# ---------------------------------------------------------------------------


class _FakePlexClient:
    def __init__(self, metadata_record: dict) -> None:
        self._record = metadata_record
        self.calls: list[tuple[str, dict]] = []

    def get(self, path: str, *, query: dict | None = None) -> dict:
        self.calls.append((path, dict(query or {})))
        if path == plex_service.TRANSCODE_DECISION_PATH:
            return {
                "MediaContainer": {
                    "directPlayDecisionCode": 2000,
                    "Metadata": [
                        {
                            "Media": [
                                {
                                    "Part": [
                                        {
                                            "decision": "transcode",
                                            "Stream": [
                                                {"streamType": 1, "decision": "copy"},
                                                {"streamType": 2, "decision": "transcode"},
                                            ],
                                        }
                                    ]
                                }
                            ]
                        }
                    ],
                }
            }
        return {"MediaContainer": {"Metadata": [self._record]}}


def _make_plex_catalog() -> tuple[plex_service.PlexCatalogService, plex_auth.PlexServerSession, _FakePlexClient]:
    record = {
        "type": "movie",
        "key": "/library/metadata/10",
        "title": "Dual Audio Movie",
        "year": 2024,
        "duration": 5400000,
        "Media": [
            {
                "container": "mkv",
                "videoCodec": "h264",
                "audioCodec": "aac",
                "Part": [
                    {
                        "id": "55",
                        "key": "/library/parts/55/movie.mkv",
                        "accessible": True,
                        "exists": True,
                        "Stream": [
                            {"id": "101", "streamType": 1, "codec": "h264"},
                            {
                                "id": "201",
                                "streamType": 2,
                                "codec": "aac",
                                "language": "English",
                                "languageCode": "eng",
                                "default": True,
                            },
                            {
                                "id": "202",
                                "streamType": 2,
                                "codec": "ac3",
                                "language": "Spanish",
                                "languageCode": "spa",
                            },
                            {
                                "id": "301",
                                "streamType": 3,
                                "codec": "srt",
                                "language": "English",
                                "languageCode": "eng",
                            },
                            {
                                "id": "302",
                                "streamType": 3,
                                "codec": "srt",
                                "language": "Spanish",
                                "languageCode": "spa",
                            },
                        ],
                    }
                ],
            }
        ],
    }
    client = _FakePlexClient(record)
    session = plex_auth.PlexServerSession(
        client=client,
        account_id="acct-1",
        machine_id="machine-1",
        generation=1,
        reference_key=b"\x01" * 32,
    )

    class _FakeAuth:
        def selected_server_session(self):
            return session

        def assert_server_session_current(self, _session):
            return None

    return plex_service.PlexCatalogService(_FakeAuth()), session, client


def test_plex_auto_mode_inherits_priority_list_and_direct_mode_never_raises(monkeypatch) -> None:
    catalog, session, client = _make_plex_catalog()
    item_id = catalog._reference(session, "item", "/library/metadata/10", "movie")

    # 1. Auto mode: audio_lang="ja,es,en" picks Spanish (202) over English (201),
    #    and sub_lang="fr,en,es" picks English (301) over Spanish (302).
    settings = {
        "plex_playback_mode": "auto",
        "audio_lang": "ja,es,en",
        "sub_lang": "fr,en,es",
    }
    monkeypatch.setattr(plex_service.state, "get_settings", lambda: dict(settings))
    monkeypatch.setattr(plex_service.video_profile, "get_profile", lambda: {"decode_profile": "direct"})

    durable_auto = catalog.durable_item(item_id)
    assert durable_auto["audio_language"] == "spa"
    assert durable_auto["subtitle_language"] == "eng"
    assert durable_auto.get("plex_audio_id")
    assert durable_auto.get("plex_subtitle_id")

    resolved_auto = catalog.resolve_playback_item(durable_auto)
    decision_call = next(c for c in client.calls if c[0] == plex_service.TRANSCODE_DECISION_PATH)
    assert decision_call[1]["audioStreamID"] == "202"
    assert decision_call[1]["subtitleStreamID"] == "301"
    assert resolved_auto["audio_language"] == "spa"
    assert resolved_auto["subtitle_language"] == "eng"

    # 2. Direct mode: household preferences MUST NOT raise plex_track_requires_transcode,
    #    MUST NOT set transcode-only plex_audio_id / plex_subtitle_id, and still record metadata.
    settings["plex_playback_mode"] = "direct"
    durable_direct = catalog.durable_item(item_id)
    assert "plex_audio_id" not in durable_direct
    assert "plex_subtitle_id" not in durable_direct
    assert durable_direct["audio_language"] == "spa"
    assert durable_direct["subtitle_language"] == "eng"

    resolved_direct = catalog.resolve_playback_item(durable_direct)
    assert resolved_direct["plex_stream_mode"] == "direct"
    assert resolved_direct["audio_language"] == "spa"
    assert resolved_direct["subtitle_language"] == "eng"

    # 3. Switching a queued auto-preferred item to direct mode also must not fail,
    #    while an explicit per-play audio_id still raises plex_track_requires_transcode.
    resolved_switched = catalog.resolve_playback_item(durable_auto)
    assert resolved_switched["plex_stream_mode"] == "direct"

    explicit_audio_ref = catalog._reference(session, "audio_track", "/library/streams/202", "audio")
    with pytest.raises(PlexError) as exc_info:
        catalog.durable_item(item_id, audio_id=explicit_audio_ref)
    assert exc_info.value.code == "plex_track_requires_transcode"


def test_custom_plex_inherits_household_language_priority_and_sub_off(monkeypatch) -> None:
    puts: list[tuple[str, dict]] = []
    record = {
        "type": "movie",
        "key": "/library/metadata/10",
        "duration": 1000000,
        "Media": [
            {
                "container": "mkv",
                "videoCodec": "h264",
                "audioCodec": "aac",
                "Part": [
                    {
                        "id": "77",
                        "key": "/library/parts/77/movie.mkv",
                        "Stream": [
                            {"id": "201", "streamType": 2, "languageCode": "eng"},
                            {"id": "202", "streamType": 2, "languageCode": "spa"},
                            {"id": "301", "streamType": 3, "languageCode": "eng"},
                        ],
                    }
                ],
            }
        ],
    }

    class _CustomClient:
        def get(self, _path: str, *, query: dict | None = None) -> dict:
            return {"MediaContainer": {"Metadata": [record]}}

        def request_no_content(self, method: str, path: str, *, query: dict | None = None) -> None:
            puts.append((f"{method} {path}", dict(query or {})))

    monkeypatch.setattr(
        browse_service,
        "_custom_plex_item_source",
        lambda _iid: ({"id": "p_custom", "type": "plex"}, "/library/metadata/10"),
    )
    monkeypatch.setattr(browse_service, "_custom_plex_client", lambda _srv: _CustomClient())
    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {"audio_lang": "ja,es,en", "sub_lang": "off"},
    )

    resolved = browse_service.resolve_custom_plex_playback_item(
        {"plex_item_id": "ms~p_custom~/library/metadata/10"}
    )
    assert resolved["audio_language"] == "spa"
    assert resolved["subtitle_language"] == "off"
    assert puts == [
        ("PUT /library/parts/77", {"allParts": 1, "audioStreamID": "202", "subtitleStreamID": 0})
    ]
