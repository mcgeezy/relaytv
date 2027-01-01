# SPDX-License-Identifier: GPL-3.0-only
"""Playback controls exercise the service boundary without an HTTP or Qt UI dependency."""

from concurrent.futures import ThreadPoolExecutor
import json
import threading

from fastapi import HTTPException
import pytest

from relaytv_app import mpv_ipc, player, state
from relaytv_app import playback_service as service
from relaytv_app import playback_tracks as tracks
from relaytv_app.integrations import browse_service, jellyfin_receiver, jellyfin_service as jf
from relaytv_app.track_normalization import normalize_tracks
from test_media_language_preferences import _LiveMpv


CATALOG = {
    "audio_streams": [
        {"index": 0, "language": "fra"},
        {"index": 1, "language": "deu", "is_default": True},
        {"index": 4, "language": "eng", "codec": "ac3", "display": "5.1"},
    ],
    "subtitle_streams": [{"index": 3, "language": "eng", "is_forced": True}],
}
ITEM = {
    "url": "http://primary/Videos/same/stream",
    "provider": "jellyfin",
    "jellyfin_item_id": "same",
    "jellyfin_audio_stream_index": 4,
    "jellyfin_subtitle_stream_index": 3,
    "jellyfin_media_source_id": "version",
    "jellyfin_controlling_user_id": "viewer",
    "jellyfin_stream_mode": "transcode",
}
RAW = [
    {"type": "audio", "id": 1, "ff-index": 1, "selected": True},
    {
        "type": "sub",
        "id": 2,
        "ff-index": 3,
        "selected": True,
        "forced": True,
        "lang": "eng",
        "external": True,
        "title": "home.movie.en.srt",
        "codec": "subrip",
    },
]


@pytest.fixture(autouse=True)
def active(monkeypatch):
    monkeypatch.setattr(service, "_pending_next", None)
    snapshot = {"mpv_runtime_playlist_pos": 0, "mpv_runtime_playlist_count": 2}
    monkeypatch.setattr(state, "NOW_PLAYING", {"url": "file:///private", "history_id": "first"})
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(state, "SESSION_POSITION", 27)
    monkeypatch.setattr(state, "SESSION_PAUSE_REASON", None)
    monkeypatch.setattr(state, "SESSION_CONTROL_REVISION", 1)
    monkeypatch.setattr(state, "SESSION_PAUSE_REVISION", 1)
    monkeypatch.setattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0)
    monkeypatch.setattr(state, "QUEUE", [])
    monkeypatch.setattr(state, "HISTORY", [])
    monkeypatch.setattr(state, "get_settings", lambda: {})
    monkeypatch.setattr(state, "_persist_session_payload", lambda *a: True)
    monkeypatch.setattr(state, "_persist_history_payload", lambda *a: True)
    monkeypatch.setattr(state, "persist_queue", lambda: None)
    monkeypatch.setattr(state, "persist_queue_payload", lambda *a: None)
    monkeypatch.setattr(player, "_qt_shell_runtime_snapshot", lambda **kw: dict(snapshot))
    monkeypatch.setattr(player, "_qt_shell_runtime_accepts_mpv_commands", lambda: False)
    monkeypatch.setattr(player, "_PLAYBACK_INTENT", 100)
    monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_ID", "")
    monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_URL", "")
    monkeypatch.setattr(player, "_MPV_UPNEXT_PENDING", False)
    monkeypatch.setattr(player, "_MPV_PROP_CACHE", {})
    monkeypatch.setattr(player, "_MPV_PROP_KEY_TS", {})
    monkeypatch.setattr(player, "_mark_playback_transition", lambda *a: None)
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(player, "mpv_get", lambda prop: None)
    monkeypatch.setattr(player, "mpv_get_many", lambda *a, **kw: {"track-list": RAW})
    monkeypatch.setattr(jellyfin_receiver, "status", lambda: {"server_url": "http://primary"})
    monkeypatch.setattr(jellyfin_receiver, "configured_server_url", lambda: "http://primary")
    monkeypatch.setattr(jf, "emit_progress_hint", lambda: None)
    monkeypatch.setattr(jf, "catalog_token", lambda: "dummy")
    return snapshot


@pytest.mark.parametrize("invalid", [True, False, 0, -1, "0", "1a", 1.5, "", None, {}, []])
def test_invalid_mpv_id(invalid):
    assert not normalize_tracks([{"type": "audio", "id": invalid}], kind="audio")


@pytest.mark.parametrize(
    "sid, visible, expected",
    [
        (False, True, "off"),
        (0, True, "off"),
        ("false", True, "off"),
        ("no", True, "off"),
        (None, False, "off"),
        (2, False, "off"),
        (None, None, "unknown"),
        ("auto", True, "unknown"),
        ("2", True, "active"),
    ],
)
def test_subtitle_selection_and_display(sid, visible, expected, monkeypatch):
    snap = {
        "mpv_runtime_track_list": RAW * 2,
        "mpv_runtime_sid": sid,
        "mpv_runtime_sub_visibility": visible,
        "mpv_runtime_aid": 1,
    }
    result = tracks.cached_track_snapshot({"provider": "plex", "plex_stream_mode": "direct"}, snap)
    assert result["audio_count"] == result["subtitle_count"] == 1
    assert result["subtitle_state"] == expected
    off, sub = result["subtitle_tracks"]
    assert off["is_off"] and off["selected"] == (expected == "off")
    assert sub["external"] and sub["forced"] and sub["codec"] == "subrip"
    assert sub["label"] == "English (Forced)" and sub["selected"] == (expected == "active")
    assert "home.movie" not in repr(result)
    monkeypatch.setattr(player, "mpv_get_many", lambda *a: {"sid": sid, "sub-visibility": visible})
    assert jf.runtime_selected_subtitle_stream([])[2] == (expected == "off")


@pytest.mark.parametrize(
    "unsafe",
    [
        "/home/private",
        r"C:\private\secret",
        "https://example/secret",
        "secret.ass",
        "secret.vtt",
        "secret.mkv",
        "file:secret",
        "a%2Fsecret",
    ],
)
def test_all_label_fields_are_sanitized(unsafe):
    row = {"id": 2, "type": "sub", "title": unsafe, "lang": unsafe, "codec": unsafe}
    normalized = normalize_tracks([row], kind="subtitle")
    assert "secret" not in repr(normalized)
    assert normalized[0]["label"] == "Track #2"


def test_external_filename_never_becomes_a_title():
    from relaytv_app.qt_shell_engine import normalize_track_list

    raw = [
        {
            "id": 2,
            "type": "sub",
            "title": "private",
            "external": True,
            "external-filename": "/home/private",
        }
    ]
    assert "private" not in repr(normalize_tracks(raw, kind="subtitle"))
    assert "private" not in repr(normalize_track_list(raw))


def test_cache_only_snapshot_and_conversion_selection(monkeypatch):
    def forbidden(*a, **kw):
        pytest.fail("cached snapshot performed I/O")

    monkeypatch.setattr(jf, "track_detail", forbidden)
    monkeypatch.setattr(jf, "attach_local_thumbnail", forbidden)
    monkeypatch.setattr(player, "mpv_get_many", forbidden)
    monkeypatch.setattr(player, "mpv_get", forbidden)
    snap = {"mpv_runtime_track_list": RAW, "mpv_runtime_aid": 1, "mpv_runtime_sid": False}
    assert tracks.cached_track_snapshot(ITEM, snap)["needs_discovery"]
    now = {**ITEM, **CATALOG, "thumbnail": "http://private/secret"}
    result = tracks.cached_track_snapshot(now, snap)
    assert not result["needs_discovery"] and "secret" not in repr(result)
    assert result["subtitle_tracks"][1]["selected"]
    assert [r["id"] for r in result["audio_tracks"] if r["selected"]] == [4]
    assert result["audio_tracks"][2]["label"] == "English — 5.1 AC3"
    assert result["audio_tracks"][1]["default"]
    direct = tracks.cached_track_snapshot(dict(now, jellyfin_stream_mode="direct"), snap)
    assert direct["audio_tracks"][1]["selected"] and direct["subtitle_tracks"][0]["selected"]
    plex = tracks.cached_track_snapshot({"provider": "plex", "plex_stream_mode": "remux"}, snap)
    assert plex["audio_tracks"] == plex["subtitle_tracks"] == []


@pytest.mark.parametrize("mode", ["transcode", "remux", "burned"])
def test_server_selection_restart_off_and_zero_index(monkeypatch, mode):
    state.NOW_PLAYING = dict(
        ITEM,
        jellyfin_stream_mode="direct" if mode == "burned" else mode,
        jellyfin_stream_reason="image_subtitle_burn_in" if mode == "burned" else "",
    )
    state.QUEUE.append({"url": "keep"})
    state.SESSION_STATE = "paused"
    state.SESSION_PAUSE_REASON = "tv_standby"
    calls = []
    writes = []

    def forbidden(*args, **kwargs):
        pytest.fail("unexpected preference change or mpv track lookup")

    for obj, name in [
        (state, "update_settings"),
        (jf, "retarget_queue_stream_preferences"),
        (jf, "try_set_mpv_subtitle_track"),
        (jf, "try_set_mpv_audio_track"),
        (jf, "runtime_selected_audio_stream"),
        (jf, "runtime_selected_subtitle_stream"),
    ]:
        monkeypatch.setattr(obj, name, forbidden)

    def detail(item, **kwargs):
        assert item == "same" and kwargs["user_id_override"] == "viewer"
        assert kwargs["media_source_id"] == "version"
        return CATALOG

    def resolve(**kw):
        assert kw["user_id_override"] == "viewer" and kw["media_source_id"] == "version"
        calls.append(kw)
        return {"mode": "transcode", "url": "http://primary/master.m3u8", "play_session_id": "new"}

    def restart(payload, **kw):
        assert kw["start_pos"] == 2712 and not kw["clear_queue"] and kw["pause"] is True
        assert payload["jellyfin_controlling_user_id"] == "viewer"
        assert payload["jellyfin_media_source_id"] == "version"
        assert payload["jellyfin_stream_mode"] == "transcode"
        state.update_session(
            now_playing=payload, session_state="playing", pause_reason=None, persist=False
        )
        return payload

    monkeypatch.setattr(jellyfin_receiver, "get_item_detail", detail)
    monkeypatch.setattr(jf, "select_playback_url", resolve)
    monkeypatch.setattr(service, "play_now", restart)
    monkeypatch.setattr(player, "mpv_get_many", lambda *a: {"time-pos": 2712, "pause": True})
    monkeypatch.setattr(player, "mpv_set", lambda k, v: writes.append((k, v)))
    assert jf.stream_options_for_item(kind="audio")["current_audio_stream_index"] == 4
    assert jf.stream_options_for_item(kind="subtitle")["current_subtitle_stream_index"] == 3
    tracks.select_subtitle_track(None, off=True)
    assert calls[0]["audio_stream_index"] == "4" and calls[0]["subtitle_stream_index"] == "-1"
    assert state.NOW_PLAYING["jellyfin_subtitle_stream_index"] == "-1"
    tracks.select_audio_track(0)
    assert calls[1]["audio_stream_index"] == "0" and calls[1]["subtitle_stream_index"] == "-1"
    assert jf.stream_options_for_item(kind="audio")["current_audio_stream_index"] == 0
    assert state.SESSION_STATE == "paused" and state.get_pause_reason() == "tv_standby"
    assert not writes and state.QUEUE == [{"url": "keep"}]


def test_custom_emby_uses_own_catalog_and_negotiation(monkeypatch):
    state.NOW_PLAYING = dict(
        ITEM,
        url="http://custom/Videos/same/stream",
        browse_server_id="other",
        provider="emby",
        browse_server_type="emby",
    )
    server = {"id": "other", "type": "emby", "server_url": "http://custom"}
    monkeypatch.setattr(
        browse_service, "_find_server_by_id", lambda sid: server if sid == "other" else None
    )
    monkeypatch.setattr(
        jellyfin_receiver, "get_item_detail", lambda *a, **kw: pytest.fail("primary")
    )
    monkeypatch.setattr(jf, "select_playback_url", lambda **kw: pytest.fail("primary"))

    def detail(encoded, **kw):
        assert browse_service.decode_item_id(encoded) == ("other", "same")
        return {"audio_streams": [{"index": 8}], "media_sources": [{"id": "version", **CATALOG}]}

    def resolve(origin, item_id, **kw):
        assert origin == server and item_id == "same"
        assert kw["audio_stream_index"] == "0" and kw["media_source_id"] == "version"
        return {"url": "http://custom/master.m3u8", "mode": "transcode"}

    monkeypatch.setattr(browse_service, "get_unified_item_detail", detail)
    monkeypatch.setattr(browse_service, "_resolve_custom_jf_playback_url", resolve)
    monkeypatch.setattr(service, "play_now", lambda item, **kw: item)
    assert jf.stream_options_for_item(kind="audio")["current_audio_stream_index"] == 4
    tracks.select_audio_track(0)
    assert (
        state.NOW_PLAYING["browse_server_id"] == "other" and state.NOW_PLAYING["provider"] == "emby"
    )
    assert state.NOW_PLAYING["url"].startswith("http://custom/")
    state.NOW_PLAYING["browse_server_id"] = "gone"
    with pytest.raises(HTTPException) as err:
        tracks.select_audio_track(1)
    assert err.value.status_code == 409


def test_discovery_single_flight_and_timeout(monkeypatch):
    entered, release = threading.Event(), threading.Event()
    calls = []

    def fetch(now):
        calls.append(now)
        entered.set()
        assert release.wait(4)
        return CATALOG

    waiting = threading.Event()

    class ObservedFuture(tracks.Future):
        def result(self, timeout=None):
            waiting.set()
            return super().result(timeout=timeout)

    monkeypatch.setattr(tracks, "Future", ObservedFuture)
    monkeypatch.setattr(jf, "track_detail", fetch)
    state.NOW_PLAYING = dict(ITEM)
    with ThreadPoolExecutor() as pool:
        first = pool.submit(tracks.discover_tracks_coalesced, state.NOW_PLAYING)
        assert entered.wait(2) and waiting.wait(2)
        monkeypatch.setattr(tracks, "_DISCOVERY_TIMEOUT", 0.02)
        try:
            with pytest.raises(HTTPException) as err:
                tracks.discover_tracks_coalesced(state.NOW_PLAYING)
            assert err.value.status_code == 504
        finally:
            release.set()
        assert first.result()["audio_count"] == 3
        assert not tracks.discover_tracks_coalesced(state.NOW_PLAYING)["needs_discovery"]
    assert len(calls) == 1


@pytest.mark.parametrize("key", ["aid", "sid", "sub-visibility", "sub-auto"])
def test_mpv_property_cache_invalidation(key, monkeypatch):
    assert {"aid", "sid", "sub-visibility", "seekable", "track-list"} <= set(
        mpv_ipc.MPV_MEDIA_PROP_KEYS
    )
    monkeypatch.setattr(player, "mpv_command", lambda cmd: {"error": "success"})
    player._mpv_cache_update({"track-list": RAW, "playlist-pos": 0, "path": "same"})
    player.mpv_set_result(key, 1)
    assert (
        "track-list" not in player._MPV_PROP_CACHE and "track-list" not in player._MPV_PROP_KEY_TS
    )
    player._mpv_cache_update({"track-list": RAW, "sid": False, "aid": 2, "sub-visibility": False})
    player._mpv_cache_update({"playlist-pos": 1, "path": "same"})
    assert not {"track-list", "aid", "sid", "sub-visibility"} & player._MPV_PROP_CACHE.keys()


@pytest.mark.parametrize("backend", ["classic", "qt"])
def test_generic_off_then_seamless_replace(monkeypatch, tmp_path, backend):
    mpv = _LiveMpv(monkeypatch, tmp_path, backend=backend)
    mpv.settings.update(sub_lang="", audio_lang="")
    mpv.load("first")
    tracks.select_subtitle_track(None, off=True)
    assert player._LAST_MPV_SUB_FORCED_OFF and player._LAST_MPV_SUB_HIDDEN
    assert mpv.props["sid"] == "no" and not mpv.props["sub-visibility"]
    started = mpv.load("second")
    assert started["sid"] == "auto" and started["sub-visibility"]
    assert not player._LAST_MPV_SUB_FORCED_OFF and not player._LAST_MPV_SUB_HIDDEN
    assert "sid" not in player._MPV_PROP_CACHE


def test_generic_off_on_then_independent_next(monkeypatch, active):
    writes, samples = [], []

    def command(cmd):
        writes.append(cmd)
        return {"error": "success"}

    monkeypatch.setattr(player, "mpv_command", command)
    tracks.select_subtitle_track(None, off=True)
    tracks.select_subtitle_track(2)
    assert not player._LAST_MPV_SUB_FORCED_OFF and not player._LAST_MPV_SUB_HIDDEN
    assert writes[-2:] == [["set_property", "sid", 2], ["set_property", "sub-visibility", True]]

    def read(keys, **kw):
        samples.append(keys)
        return {
            "playlist-pos": int(len(samples) >= 3),
            "playlist-count": 2,
            "time-pos": 0,
            "path": "file:///second" if len(samples) >= 3 else "file:///private",
            "pause": False,
        }

    monkeypatch.setattr(player, "mpv_get_many", read)
    assert service.has_next_item(active)
    before = service.playback_generation()
    result = service.advance_queue(
        mode="next", expected_generation=before, poll_sleep=lambda _: None
    )
    assert result["method"] == "mpv_playlist_next" and len(samples) == 3
    assert writes[-1] == ["playlist-next", "weak"]
    assert state.SESSION_POSITION == 0 and state.NOW_PLAYING["playlist_pos"] == 1
    assert state.HISTORY[0]["history_id"] == state.NOW_PLAYING["history_id"] != "first"
    assert not service.playback_generation_matches(before)
    active["mpv_runtime_playlist_pos"] = 1
    assert not service.has_next_item(active)


def test_playlist_next_requires_confirmation(monkeypatch):
    old = state.NOW_PLAYING
    monkeypatch.setattr(player, "mpv_command", lambda cmd: {"error": "success"})
    monkeypatch.setattr(
        player,
        "mpv_get_many",
        lambda *a, **kw: {
            "playlist-count": 2,
            "playlist-pos": 0,
            "path": "outgoing",
            "time-pos": 1,
        },
    )
    sleeps = []
    result = service.advance_queue(mode="next", expected_generation=service.playback_generation(), poll_sleep=sleeps.append)
    assert result["status"] == "pending" and result["ack_reason"] == "control_pending"
    assert result["ack_observed"] is False and sum(sleeps) == pytest.approx(3)
    assert state.NOW_PLAYING is old and not state.HISTORY


def test_queue_preload_wins(monkeypatch, active):
    state.QUEUE.append({"url": "https://host/queue"})
    monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_ID", "armed")
    monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_URL", "https://host/queue")
    monkeypatch.setattr(player, "_is_playing", lambda: True)
    monkeypatch.setattr(player, "prime_mpv_up_next_from_queue", lambda **kw: True)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda **kw: False)
    writes = []
    monkeypatch.setattr(
        player, "mpv_command", lambda cmd: writes.append(cmd) or {"error": "success"}
    )
    monkeypatch.setattr(player, "mpv_get_many", lambda *a, **kw: {"playlist-pos": 1, "time-pos": 0})
    assert service.has_next_item({})
    service.advance_queue(
        mode="next", prefer_playlist_next=True, expected_generation=service.playback_generation()
    )
    assert state.NOW_PLAYING["url"] == "https://host/queue" and not state.QUEUE
    assert writes == [["playlist-next", "force"]]


def test_seek_capability_and_execution(monkeypatch):
    sample = {"mpv_runtime_time_pos": 12, "mpv_runtime_duration": 60, "mpv_runtime_seekable": True}
    assert service.playback_seek_capabilities({}, sample)["can_skip_relative"]
    assert not service.playback_seek_capabilities({"provider": "iptv"}, sample)["seekable"]
    cache = {"seekable-ranges": [{"start": 10, "end": 110}]}
    sample["mpv_runtime_demuxer_cache_state"] = cache
    live = {"provider": "iptv"}
    assert service.playback_seek_capabilities(live, sample)["dvr"]["delay_sec"] == 98
    writes = []
    monkeypatch.setattr(
        player, "mpv_command", lambda cmd: writes.append(cmd) or {"error": "success"}
    )
    monkeypatch.setattr(
        player, "mpv_get_many", lambda *a, **kw: {"demuxer-cache-state": cache, "time-pos": 12}
    )
    state.NOW_PLAYING = live
    assert (
        service.seek_absolute(108, expected_generation=service.playback_generation())["action"]
        == "live"
    )
    assert writes == [["seek", 109.5, "absolute+exact"]]
    cache["seekable-ranges"][0]["end"] = 130
    assert service.playback_seek_capabilities(live, sample)["dvr"]["live_edge"] == 130
    relay = {
        "stream": "http://localhost/postlive/token.mkv",
        "provider": "youtube",
        "live_status": "post_live",
    }
    for item in ({"provider": "rtsp"}, {"url": "rtsps://camera"}, relay):
        state.NOW_PLAYING = item
        assert not service.playback_seek_capabilities(item, sample)["seekable"]
        with pytest.raises(HTTPException):
            service.seek_relative(10, expected_generation=service.playback_generation())
    assert len(writes) == 1
    relay["_postlive_spool_path"] = "/local/spool"
    assert service.playback_seek_capabilities(relay, sample)["seekable"]
    service.seek_relative(10)
    assert writes[-1] == ["seek", 10, "relative"]
    plex = {
        "provider": "plex",
        "plex_stream_mode": "transcode",
        "plex_item_id": "abc",
        "_playback_started_pos": 2700,
        "duration_sec": 5400,
    }
    sample["mpv_runtime_seekable"] = False
    assert not service.playback_seek_capabilities({}, sample)["seekable"]
    caps = service.playback_seek_capabilities(plex, sample)
    assert caps["position"] == 2712 and caps["duration"] == 5400 and caps["clock_offset"] == 2700
    assert caps["can_skip_relative"] and not caps["live"]


@pytest.mark.parametrize(
    "operation",
    [
        "catalog",
        "restart",
        "direct",
        "generic",
        "seek",
        "plex",
        "next",
        "preload",
        "trim",
        "dequeue",
        "queue_clear",
        "discovery",
    ],
)
@pytest.mark.parametrize("replacement", ["play", "stop", "dismiss", "identical"])
def test_delayed_control_cannot_touch_successor(monkeypatch, active, operation, replacement):
    entered, release = threading.Event(), threading.Event()
    writes = []

    def delay(*a, **kw):
        entered.set()
        assert release.wait(5)
        return {
            "playlist-pos": 0,
            "playlist-count": 2,
            "track-list": RAW,
            "time-pos": 1,
            "url": "http://primary/master.m3u8",
            "mode": "transcode",
            **CATALOG,
        }

    monkeypatch.setattr(
        player, "mpv_command", lambda cmd: writes.append(cmd) or {"error": "success"}
    )
    monkeypatch.setattr(service, "play_now", lambda item, **kw: writes.append(item) or item)
    if operation in {"catalog", "restart", "direct", "discovery"}:
        state.NOW_PLAYING = dict(ITEM)
        if operation == "direct":
            state.NOW_PLAYING["jellyfin_stream_mode"] = "direct"
            monkeypatch.setattr(player, "mpv_get", delay)
        monkeypatch.setattr(
            jf,
            "track_detail",
            delay if operation in {"catalog", "discovery"} else lambda *a, **kw: CATALOG,
        )
        monkeypatch.setattr(
            jf,
            "select_playback_url",
            delay
            if operation == "restart"
            else lambda **kw: {"url": "http://primary/master", "mode": "transcode"},
        )
    elif operation in {"dequeue", "queue_clear"}:
        if operation == "queue_clear":
            monkeypatch.setattr(state, "_QUEUE_REVISION", 0)
            state.QUEUE = state._RevisionedQueue()
        state.QUEUE.append({"url": "queued", "resume_pos": 7})
        monkeypatch.setattr(
            player,
            "_emit_plex_timeline_from_now",
            lambda *a, **kw: (
                delay() if threading.current_thread() is not threading.main_thread() else None
            ),
        )
        monkeypatch.setattr(player, "play_item", lambda *a, **kw: writes.append(a))
    elif operation == "trim":
        state.QUEUE.append({"url": "queued"})
        active["control_file"] = "control"
        monkeypatch.setattr(player, "_is_playing", lambda: True)
        monkeypatch.setattr(
            player,
            "_mpv_up_next_load_target",
            lambda item: (["loadfile", "queued", "append"], "queued"),
        )
        monkeypatch.setattr(player, "mpv_get_many", delay)
    elif operation == "preload":
        state.QUEUE.append({"url": "queued"})
        monkeypatch.setattr(player, "prime_mpv_up_next_from_queue", delay)
    else:
        if operation == "plex":
            state.NOW_PLAYING = {
                "provider": "plex",
                "plex_item_id": "id",
                "plex_stream_mode": "transcode",
            }
        monkeypatch.setattr(player, "mpv_get_many", delay)

    token = service.playback_generation()

    def control():
        if operation == "discovery":
            return tracks.discover_tracks_coalesced(state.NOW_PLAYING)
        if operation in {"catalog", "restart", "generic", "direct"}:
            return tracks.select_audio_track(1, expected_generation=token)
        if operation in {"seek", "plex"}:
            return service.seek_absolute(10, expected_generation=token)
        return service.advance_queue(
            mode="next", prefer_playlist_next=True, expected_generation=token
        )

    with ThreadPoolExecutor() as pool:
        future = pool.submit(control)
        try:
            assert entered.wait(2)
            if replacement == "identical":
                active["mpv_runtime_playlist_pos"] = 1
            elif replacement == "play":
                player.claim_playback_intent()
                state.update_session(now_playing={"url": "new"}, persist=False)
            elif replacement == "stop":
                monkeypatch.setattr(player, "stop_mpv", lambda **kw: None)
                service.stop_all()
            else:
                monkeypatch.setattr(player, "stop_mpv", lambda **kw: None)
                monkeypatch.setattr(player, "stop_splash_screen", lambda: None)
                monkeypatch.setattr(player, "native_qt_playback_explicitly_ended", lambda: False)
                monkeypatch.setattr(
                    service, "_sample_active_pos_and_duration", lambda *a, **kw: (27, 60)
                )
                service.close_current(
                    idle_surface_enabled=False,
                    keep_shell_allowed=False,
                    expected_intent=player.current_playback_intent(),
                )
            if operation == "queue_clear":
                with state.QUEUE_LOCK:
                    assert not state.QUEUE
                    state.QUEUE.clear()
            winner = state.NOW_PLAYING
        finally:
            release.set()
        with pytest.raises(HTTPException) as err:
            future.result()
    assert err.value.status_code == 409 and err.value.detail == "superseded"
    assert state.NOW_PLAYING is winner and not writes
    if operation == "queue_clear":
        assert not state.QUEUE
    if operation == "dequeue":
        assert state.QUEUE == [{"url": "queued", "resume_pos": 7}]


def test_direct_source_index_zero_verified_and_item_scoped(monkeypatch):
    state.NOW_PLAYING = dict(ITEM, jellyfin_stream_mode="direct")
    rows = [*RAW, {"type": "audio", "id": 9, "ff-index": 0}]
    monkeypatch.setattr(jf, "track_detail", lambda *a, **kw: CATALOG)
    monkeypatch.setattr(player, "mpv_get", lambda key: rows)
    monkeypatch.setattr(player, "mpv_get_many", lambda *a, **kw: {"track-list": rows})
    monkeypatch.setattr(state, "update_settings", lambda *a: pytest.fail("preferences"))
    monkeypatch.setattr(jf, "retarget_queue_stream_preferences", lambda: pytest.fail("queue"))
    monkeypatch.setattr(service, "play_now", lambda *a, **kw: pytest.fail("restart"))

    def change(key, value):
        assert (key, value) == ("aid", 9)
        for row in rows:
            if row["type"] == "audio":
                row["selected"] = row["id"] == value

    monkeypatch.setattr(player, "mpv_set", change)
    assert tracks.select_audio_track(0)["method"] == "mpv_runtime_aid"
    assert state.NOW_PLAYING["jellyfin_audio_stream_index"] == "0"
    assert state.NOW_PLAYING["audio_language"] == "fra"


def test_stale_commands_are_rejected_before_lookup(monkeypatch):
    state.NOW_PLAYING = dict(ITEM)
    generation = service.playback_generation()
    player.claim_playback_intent()

    def forbidden(*a, **kw):
        pytest.fail("stale operation reached the provider or player")

    monkeypatch.setattr(jf, "track_detail", forbidden)
    monkeypatch.setattr(player, "mpv_get_many", forbidden)
    monkeypatch.setattr(player, "mpv_command", forbidden)
    for command in (
        lambda: tracks.select_audio_track(1, expected_generation=generation),
        lambda: tracks.select_subtitle_track(None, off=True, expected_generation=generation),
        lambda: service.advance_queue(mode="next", expected_generation=generation),
        lambda: service.seek_to_live(expected_generation=generation),
        lambda: service.seek_relative(10, expected_generation=generation),
    ):
        with pytest.raises(HTTPException) as error:
            command()
        assert error.value.status_code == 409 and error.value.detail == "superseded"


@pytest.mark.parametrize("pos,count", [(-1, 2), (False, 2), (1, 2), (0, 1), (None, 3)])
def test_invalid_playlist_bounds(pos, count):
    assert not service.has_next_item(
        {"mpv_runtime_playlist_pos": pos, "mpv_runtime_playlist_count": count}
    )


@pytest.mark.parametrize(
    "title", ["5.1 + 7.1", "Director's Commentary: Pt. 1", "English / Spanish", "R&B"]
)
def test_safe_track_punctuation(title):
    row = {"id": 2, "type": "sub", "title": title}
    assert normalize_tracks([row], kind="subtitle")[0]["label"] == title


@pytest.mark.parametrize(
    "title", ["../private", r"\\nas\secret", "private.SRT", "film.webm", "file:///private"]
)
def test_unsafe_track_punctuation(title):
    row = {"id": 2, "type": "sub", "title": title}
    assert normalize_tracks([row], kind="subtitle")[0]["label"] == "Track #2"


def test_generation_normalizes_absent_playlist_and_survives_remote_pause(active, monkeypatch):
    monkeypatch.setattr(player, "_emit_plex_timeline_from_now", lambda *a: None)
    initial = service.playback_generation()
    del active["mpv_runtime_playlist_pos"]
    service.mark_paused(True)
    assert service.playback_generation() == initial
    active["mpv_runtime_playlist_pos"] = None
    service.mark_paused(False)
    assert service.playback_generation() == initial
    active["mpv_runtime_playlist_pos"] = 1
    assert service.playback_generation() != initial
    active["mpv_runtime_playlist_pos"] = 0
    state.SESSION_STATE = "closed"
    assert service.playback_generation() != initial


@pytest.mark.parametrize("source", ["qt", "cache"])
@pytest.mark.parametrize("pos,count", [(None, 0), (0, 1), (3, 4)])
def test_empty_next_skips_ipc_and_player_lock(active, monkeypatch, source, pos, count):
    active.clear()
    if source == "qt":
        active.update(mpv_runtime_playlist_pos=pos, mpv_runtime_playlist_count=count)
    else:
        player._mpv_cache_update({"playlist-pos": pos, "playlist-count": count})
    monkeypatch.setattr(player, "mpv_get_many", lambda *a, **kw: pytest.fail("unexpected IPC"))
    with ThreadPoolExecutor() as pool, player.MPV_LOCK:
        with pytest.raises(service.QueueAdvanceEmptyError):
            pool.submit(service.advance_queue, mode="next").result(timeout=1)


@pytest.mark.parametrize("proof", ["playlist-pos", "path", "iptv"])
def test_slow_playlist_next_without_clock_is_credential_safe(monkeypatch, proof):
    sleeps, commands, persisted = [], [], []
    raw = "https://alice:password@media.test/stream?api_key=private&token=secret"
    if proof == "iptv":
        state.NOW_PLAYING["provider"] = "iptv"
        raw = "https://media.test/live/alice/password/42.ts"

    def read(keys, **kw):
        result = {"playlist-pos": 0, "playlist-count": 2, "path": "old", "time-pos": None}
        if len(sleeps) >= 30:
            result.update(path=raw)
            if proof == "playlist-pos":
                result.update({"playlist-pos": 1, "path": None})
        return result

    monkeypatch.setattr(player, "mpv_get_many", read)
    monkeypatch.setattr(
        player, "mpv_command", lambda cmd: commands.append(cmd) or {"error": "success"}
    )
    monkeypatch.setattr(state, "_persist_session_payload", lambda data, *a: persisted.append(data))
    monkeypatch.setattr(state, "_persist_history_payload", lambda data, *a: persisted.append(data))
    result = service.advance_queue(mode="next", expected_generation=service.playback_generation(), poll_sleep=sleeps.append)
    assert commands == [["playlist-next", "weak"]]
    assert result["status"] == "playing_next" and 30 <= len(sleeps) <= 60
    assert state.NOW_PLAYING["playlist_pos"] == 1 and state.SESSION_POSITION == 0
    assert state.HISTORY[0]["url"] == state.NOW_PLAYING["url"]
    assert state.NOW_PLAYING["url"].startswith("playlist://item/")
    assert len(persisted) >= 2
    for credential in ("alice", "password", "private", "secret"):
        assert credential not in repr([persisted, result, state.HISTORY, state.NOW_PLAYING])


def test_external_subtitles_do_not_use_file_local_stream_index():
    subtitles = [
        {"index": 0, "language": "fra"},
        {"index": 3, "language": "eng", "is_external": True},
    ]
    now = dict(ITEM, jellyfin_stream_mode="direct", subtitle_streams=subtitles)
    sub = dict(RAW[1], **{"ff-index": 0, "src-id": 1})
    snapshot = tracks.cached_track_snapshot(
        now, {"mpv_runtime_sid": 2, "mpv_runtime_track_list": [sub]}
    )
    assert [r["id"] for r in snapshot["subtitle_tracks"] if r["selected"]] == [3]
    del now["jellyfin_subtitle_stream_index"]
    snapshot = tracks.cached_track_snapshot(
        now, {"mpv_runtime_sid": 2, "mpv_runtime_track_list": [sub]}
    )
    assert [r["id"] for r in snapshot["subtitle_tracks"] if r["selected"]] == [3]


def test_subtitle_visibility_is_best_effort_after_sid(monkeypatch):
    state.NOW_PLAYING = dict(ITEM, jellyfin_stream_mode="direct")
    player._LAST_MPV_SUB_HIDDEN = player._LAST_MPV_SUB_FORCED_OFF = True
    rows = [dict(RAW[1], external=False)]
    writes = []

    def write(key, val):
        writes.append((key, val))
        if key == "sub-visibility":
            raise RuntimeError("unavailable")

    monkeypatch.setattr(player, "mpv_set", write)
    monkeypatch.setattr(player, "mpv_get", lambda key: rows)
    monkeypatch.setattr(player, "mpv_get_many", lambda *a, **kw: {"track-list": rows})
    monkeypatch.setattr(jf, "track_detail", lambda *a, **kw: CATALOG)
    monkeypatch.setattr(jf, "select_playback_url", lambda **kw: pytest.fail("unexpected restart"))
    assert tracks.select_subtitle_track(3)["method"] == "mpv_runtime_sid"
    assert writes == [("sid", 2), ("sub-visibility", True)]
    assert not player._LAST_MPV_SUB_HIDDEN and not player._LAST_MPV_SUB_FORCED_OFF


@pytest.mark.parametrize("operation", ["burn_off", "remux_audio", "burn_on"])
def test_restart_renegotiates_mode_and_burn_flag(operation, monkeypatch):
    state.NOW_PLAYING = dict(
        ITEM,
        jellyfin_stream_mode="remux" if operation == "remux_audio" else "transcode",
        jellyfin_subtitle_burned_in=operation == "burn_off",
    )
    calls = []

    def negotiate(**kwargs):
        calls.append(kwargs["settings"].get("jellyfin_playback_mode", "auto"))
        if operation == "burn_on":
            return {
                "mode": "transcode",
                "reason": "image_subtitle_burn_in",
                "url": "http://primary/master.m3u8",
            }
        return {"mode": "direct", "url": "http://primary/Videos/same/stream?static=true"}

    monkeypatch.setattr(state, "get_settings", lambda: {"jellyfin_playback_mode": "auto"})
    monkeypatch.setattr(jf, "select_playback_url", negotiate)
    monkeypatch.setattr(jf, "track_detail", lambda *a, **kw: CATALOG)
    monkeypatch.setattr(jf, "try_set_mpv_audio_track", lambda **kw: True)
    monkeypatch.setattr(jf, "try_set_mpv_subtitle_track", lambda **kw: True)
    monkeypatch.setattr(service, "play_now", lambda item, **kw: item)
    if operation == "remux_audio":
        tracks.select_audio_track(1)
    else:
        tracks.select_subtitle_track(3, off=operation == "burn_off")
    assert calls == ["auto"]
    assert state.NOW_PLAYING["jellyfin_subtitle_burned_in"] is (operation == "burn_on")
    assert jf.server_selects_tracks(state.NOW_PLAYING) is (operation == "burn_on")


@pytest.mark.parametrize(
    "operation",
    [
        "qt_seek",
        "pause",
        "generic",
        "direct",
        "direct_disk",
        "restart",
        "restart_disk",
        "playlist_edit",
        "queue_disk",
        "queue_reconcile",
        "independent_next",
        "subtitle",
        "off",
    ],
)
def test_slow_control_does_not_block_replacement(operation, monkeypatch, tmp_path):
    entered, release = threading.Event(), threading.Event()
    changes, baselines = [], []

    def block(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return {"error": "success"}

    monkeypatch.setattr(player, "_emit_plex_timeline_from_now", lambda *a: None)
    monkeypatch.setattr(player, "note_playback_seek", baselines.append)
    monkeypatch.setattr(player, "mpv_command", lambda cmd: {"error": "success"})
    monkeypatch.setattr(state, "update_settings", changes.append)
    monkeypatch.setattr(jf.runtime_config, "set_value", lambda *a: changes.append(a))
    monkeypatch.setattr(jf, "retarget_queue_stream_preferences", lambda: changes.append("retarget"))
    if operation.startswith(("direct", "restart")):
        direct = operation.startswith("direct")
        state.NOW_PLAYING = dict(ITEM, jellyfin_stream_mode="direct" if direct else "remux")
        monkeypatch.setattr(jf, "track_detail", lambda *a, **kw: CATALOG)
        monkeypatch.setattr(
            jf,
            "select_playback_url",
            lambda **kw: {
                "url": "http://primary/Videos/same/stream",
                "mode": "direct",
            },
        )
        monkeypatch.setattr(service, "play_now", lambda item, **kw: item)
        monkeypatch.setattr(jf, "try_set_mpv_audio_track", block)
        if operation.endswith("_disk"):
            monkeypatch.setattr(jf, "try_set_mpv_audio_track", lambda **kw: True)
            monkeypatch.setattr(state, "_persist_session_payload", block)
    elif operation.startswith("queue_"):
        item = {"url": "https://host/queue"}
        state.QUEUE.append(item)
        monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_ID", player._queue_item_identity(item))
        monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_URL", item["url"])
        monkeypatch.setattr(player, "_is_playing", lambda: True)
        monkeypatch.setattr(player, "prime_mpv_up_next_from_queue", lambda **kw: True)
        monkeypatch.setattr(player, "mpv_get_many", lambda *a, **kw: {"playlist-pos": 1})
        if operation == "queue_disk":
            queue_path, history_path = tmp_path / "queue.json", tmp_path / "history.json"
            queue = state._Publisher("queue", lambda: str(queue_path))
            history = state._Publisher("history", lambda: str(history_path))

            def save_queue(payload, version):
                block()
                return queue.publish(version, payload)

            monkeypatch.setattr(state, "persist_queue", state._persist_queue)
            monkeypatch.setattr(state, "_persist_queue_payload", save_queue)
            monkeypatch.setattr(state, "_persist_history_payload", lambda p, v: history.publish(v, p))
        else:
            monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", block)
    elif operation == "independent_next":
        monkeypatch.setattr(
            player, "mpv_get_many", lambda *a, **kw: {"playlist-pos": 0, "playlist-count": 2}
        )
        monkeypatch.setattr(player, "mpv_command", block)
    elif operation == "playlist_edit":
        monkeypatch.setattr(player, "mpv_command", block)
    elif operation in ("generic", "subtitle", "off"):

        def set_property(key, value):
            if key == "sub-visibility":
                changes.append((key, value))
            else:
                block()

        monkeypatch.setattr(player, "mpv_set", set_property)
    else:
        monkeypatch.setattr(player, "_qt_shell_runtime_accepts_mpv_commands", lambda: True)
        monkeypatch.setattr(player, "mpv_set_result", block)

    token = service.playback_generation()

    def execute():
        if operation == "qt_seek":
            return service.seek_absolute(22, expected_generation=token)
        if operation == "pause":
            return service.set_paused(True, expected_generation=token)
        if operation in ("subtitle", "off"):
            return tracks.select_subtitle_track(
                2, off=operation == "off", expected_generation=token
            )
        if operation == "playlist_edit":
            return player._playlist_edit(["playlist-remove", 1], token)
        if operation.startswith("queue_") or operation == "independent_next":
            return service.advance_queue(
                mode="next",
                expected_generation=token,
                prefer_playlist_next=True,
                poll_sleep=lambda _: None,
            )
        return tracks.select_audio_track(1, expected_generation=token, persist_preference=True)

    winner = {"url": "replacement"}

    def replace():
        player.claim_playback_intent()
        with player.MPV_LOCK:
            state.update_session(now_playing=winner, persist=False)

    with ThreadPoolExecutor() as pool:
        pending = pool.submit(execute)
        try:
            assert entered.wait(2)
            if operation == "queue_disk":
                assert state.NOW_PLAYING["url"] == item["url"] and not state.QUEUE
                assert state.HISTORY[0]["history_id"] == state.NOW_PLAYING["history_id"]
            pool.submit(replace).result(timeout=1)
        finally:
            release.set()
        with pytest.raises(HTTPException) as error:
            pending.result(timeout=2)
        assert error.value.status_code == 409 and error.value.detail == "superseded"
    assert state.NOW_PLAYING is winner and not changes and not baselines
    if operation == "queue_disk":
        assert state.QUEUE == [] and json.loads(queue_path.read_text())["queue"] == []
        assert [row["url"] for row in state.HISTORY] == [item["url"]]
        assert json.loads(history_path.read_text())["history"][0]["url"] == item["url"]


def test_independent_next_position_leads_path_and_clock(monkeypatch):
    old = {"playlist-pos": 0, "playlist-count": 2, "path": "old", "time-pos": 89}
    samples = iter([old, {**old, "playlist-pos": 1}, {"playlist-pos": 1, "path": "new"}])
    monkeypatch.setattr(player, "mpv_get_many", lambda *a, **kw: next(samples))
    monkeypatch.setattr(player, "mpv_command", lambda cmd: {"error": "success"})
    service.advance_queue(mode="next", expected_generation=service.playback_generation(), poll_sleep=lambda _: None)
    assert state.NOW_PLAYING["url"] == state.HISTORY[0]["url"]
    assert state.NOW_PLAYING["url"].startswith("playlist://item/")
    assert state.SESSION_POSITION == 0


def test_legacy_switch_superseded_during_negotiation_cannot_retarget(monkeypatch):
    state.NOW_PLAYING = dict(ITEM)
    monkeypatch.setattr(jf, "track_detail", lambda *a, **kw: CATALOG)
    entered, release = threading.Event(), threading.Event()
    changes = []

    def negotiate(**params):
        entered.set()
        assert release.wait(5)
        return {"mode": "transcode", "url": "http://primary/master.m3u8"}

    monkeypatch.setattr(jf, "select_playback_url", negotiate)
    monkeypatch.setattr(state, "update_settings", changes.append)
    monkeypatch.setattr(jf.runtime_config, "set_value", lambda *a: changes.append(a))
    monkeypatch.setattr(jf, "retarget_queue_stream_preferences", lambda: changes.append("retarget"))
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(
            jf.switch_subtitle_track, -1, server_status={"server_url": "http://primary"}
        )
        try:
            assert entered.wait(2)
            player.claim_playback_intent()
        finally:
            release.set()
        with pytest.raises(HTTPException) as error:
            pending.result(timeout=2)
    assert error.value.status_code == 409 and not changes


@pytest.mark.parametrize("operation", ["enrich", "clear", "fail"])
def test_seamless_publication_owns_queue_and_session(monkeypatch, operation):
    state.NOW_PLAYING = dict(ITEM, history_id="A")
    state.QUEUE = state._RevisionedQueue([{"url": "B"}, {"url": "C"}])
    item = state.QUEUE[0]
    monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_ID", player._queue_item_identity(item))
    monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_URL", "B")
    monkeypatch.setattr(player, "_is_playing", lambda: True)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda **kw: True)
    monkeypatch.setattr(player, "_emit_jellyfin_stopped_from_now", lambda *a: None)
    monkeypatch.setattr(player, "_emit_plex_timeline_from_now", lambda *a: None)
    monkeypatch.setattr(player, "mpv_command", lambda cmd: {"error": "success"})
    monkeypatch.setattr(player, "mpv_get_many", lambda *a, **kw: {"playlist-pos": 1, "time-pos": 0})
    monkeypatch.setattr(jf, "track_detail", lambda now: CATALOG)
    monkeypatch.setattr(state, "persist_queue", state._persist_queue)
    queued, history = [], []
    monkeypatch.setattr(state, "_persist_queue_payload", lambda p, v: queued.append(p["queue"]))
    monkeypatch.setattr(state, "_persist_history_payload", lambda p, v: history.append(p["history"]))
    entered, release = threading.Event(), threading.Event()

    def preparing(now):
        entered.set()
        assert release.wait(5)
        return False

    monkeypatch.setattr(player, "_history_item_completed", preparing)
    if operation == "fail":
        def fail(*args, **kwargs):
            raise HTTPException(500, "publication failed")
        monkeypatch.setattr(player, "_add_history_entry", fail)
    with ThreadPoolExecutor() as pool:
        future = pool.submit(
            service.advance_queue, mode="next", prefer_playlist_next=True,
            expected_generation=service.playback_generation(), poll_sleep=lambda _: None,
        )
        try:
            assert entered.wait(3)
            if operation == "enrich":
                original = state.NOW_PLAYING
                tracks.discover_tracks_coalesced(original)
                assert state.NOW_PLAYING is not original and state.NOW_PLAYING["audio_streams"]
            elif operation == "clear":
                service.clear_queue()
                state.persist_queue()
        finally:
            release.set()
        if operation == "enrich":
            assert future.result(3)["method"] == "mpv_playlist_next"
            assert state.NOW_PLAYING["url"] == "B"
            assert [q["url"] for q in queued[-1]] == [q["url"] for q in state.QUEUE] == ["C"]
            assert [h["url"] for h in history[-1]] == [h["url"] for h in state.HISTORY] == ["B"]
        else:
            with pytest.raises(HTTPException):
                future.result(3)
            assert state.NOW_PLAYING["history_id"] == "A" and not state.HISTORY
            if operation == "clear":
                assert queued[-1] == state.QUEUE == []
            else:
                assert not queued and [q["url"] for q in state.QUEUE] == ["B", "C"]


def test_discovery_revalidates_playlist_at_publication(monkeypatch, active):
    state.NOW_PLAYING = dict(ITEM)
    monkeypatch.setattr(jf, "track_detail", lambda now: CATALOG)
    entered, release = threading.Event(), threading.Event()
    apply = player.apply_playback_intent

    def before_publish(*args):
        entered.set()
        assert release.wait(5)
        return apply(*args)

    monkeypatch.setattr(player, "apply_playback_intent", before_publish)
    with ThreadPoolExecutor() as pool:
        future = pool.submit(tracks.discover_tracks_coalesced, state.NOW_PLAYING)
        try:
            assert entered.wait(3)
            active["mpv_runtime_playlist_pos"] = 1
        finally:
            release.set()
        with pytest.raises(HTTPException) as exc:
            future.result(3)
    assert exc.value.status_code == 409
    assert "audio_streams" not in state.NOW_PLAYING


@pytest.mark.parametrize("resume", [False, True])
def test_track_restart_refreshes_controls_after_negotiation(monkeypatch, resume):
    state.NOW_PLAYING = dict(ITEM)
    state.SESSION_STATE = "paused" if resume else "playing"
    entered, release = threading.Event(), threading.Event()
    starts = []

    def negotiate(**kwargs):
        entered.set()
        assert release.wait(5)
        return {"mode": "transcode", "url": "http://primary/master.m3u8"}

    def restart(item, **kwargs):
        starts.append(kwargs)
        return item

    monkeypatch.setattr(jf, "track_detail", lambda *a, **kw: CATALOG)
    monkeypatch.setattr(jf, "select_playback_url", negotiate)
    monkeypatch.setattr(service, "play_now", restart)
    monkeypatch.setattr(player, "mpv_get_many", lambda *a, **kw: {"time-pos": 10, "pause": resume})
    monkeypatch.setattr(player, "mpv_command", lambda cmd: {"error": "success"})
    monkeypatch.setattr(player, "_emit_plex_timeline_from_now", lambda *a: None)
    monkeypatch.setattr(player, "_PLAYBACK_SEEK_STATE", {})
    with ThreadPoolExecutor() as pool:
        future = pool.submit(tracks.select_audio_track, 1)
        try:
            assert entered.wait(3)
            service.seek_absolute(123)
            service.mark_paused(not resume, reason="tv_standby")
        finally:
            release.set()
        assert future.result(3)["ok"]
    assert starts[0]["start_pos"] == 123 and starts[0]["pause"] is not resume
    assert state.get_pause_reason() == (None if resume else "tv_standby")


@pytest.mark.parametrize("kind", ["audio", "subtitle"])
def test_direct_retry_requires_confirmation(monkeypatch, kind):
    state.NOW_PLAYING = dict(ITEM)
    changes, attempts = [], []
    monkeypatch.setattr(jf, "track_detail", lambda *a, **kw: CATALOG)
    monkeypatch.setattr(jf, "select_playback_url", lambda **kw: {"mode": "direct", "url": ITEM["url"]})
    monkeypatch.setattr(service, "play_now", lambda item, **kw: item)
    monkeypatch.setattr(jf, f"try_set_mpv_{kind}_track", lambda **kw: attempts.append(kw) or False)
    monkeypatch.setattr(state, "update_settings", changes.append)
    monkeypatch.setattr(jf.runtime_config, "set_value", lambda *a: changes.append(a))
    monkeypatch.setattr(jf, "retarget_queue_stream_preferences", lambda: changes.append("queue"))
    with pytest.raises(HTTPException) as exc:
        if kind == "audio":
            tracks.select_audio_track(1, persist_preference=True)
        else:
            tracks.select_subtitle_track(None, off=True, persist_preference=True)
    assert exc.value.status_code == 502 and len(attempts) == 1
    assert not changes and state.NOW_PLAYING == ITEM


def test_tracker_reconciles_late_independent_next_once(monkeypatch, active):
    props = {"playlist-count": 3, "playlist-pos": 0, "path": "old"}
    active["mpv_runtime_playlist_count"] = 3
    writes = []
    monkeypatch.setattr(player, "_is_playing", lambda: True)
    monkeypatch.setattr(player, "mpv_get_many", lambda *a, **kw: dict(props))
    monkeypatch.setattr(player, "mpv_command", lambda cmd: writes.append(cmd) or {"error": "success"})
    generation = service.playback_generation()
    for _ in range(2):
        response = service.advance_queue(
            mode="next", expected_generation=generation, poll_sleep=lambda _: None,
        )
        assert response["ack_reason"] == "control_pending"
    assert not service.has_next_item(active) and writes == [["playlist-next", "weak"]]
    props.update({"playlist-pos": 1, "path": "/private/file", "time-pos": 3})
    active["mpv_runtime_playlist_pos"] = 1
    player._session_tracker_tick()
    assert state.NOW_PLAYING["playlist_pos"] == 1 and state.SESSION_POSITION == 3
    assert len(state.HISTORY) == 1 and service.has_next_item(active)
    assert not service.reconcile_playlist_next(props)
