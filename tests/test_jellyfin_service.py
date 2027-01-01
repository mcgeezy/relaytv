# SPDX-License-Identifier: GPL-3.0-only
"""Service-level Jellyfin behavior tests (docs/ARCHITECTURE.md).

These exercise integrations/jellyfin_service.py directly with fake receiver
and player adapters — no FastAPI route context. Route-level contract tests
for the same behavior live in tests/test_jellyfin_routes.py.
"""

import pytest
import threading

from relaytv_app import playback_service, player, state, video_profile
from relaytv_app.integrations import jellyfin_receiver, jellyfin_service


class FakeCommandReq:
    """Duck-typed stand-in for the routes JellyfinCommandReq model."""

    def __init__(self, action=None, url=None, start_pos=None, use_ytdlp=True, payload=None):
        self.action = action
        self.url = url
        self.start_pos = start_pos
        self.use_ytdlp = use_ytdlp
        self.payload = payload


def _noop_ui() -> dict:
    return {
        "toast": lambda **kw: None,
        "notification_display_sec": lambda: 4.0,
        "queue_event": lambda event, **kw: None,
        "jellyfin_event": lambda event, **kw: None,
    }


def test_catalog_token_uses_receiver_selected_identity(monkeypatch) -> None:
    monkeypatch.setattr(jellyfin_receiver, "catalog_token", lambda: "selected-token")

    assert jellyfin_service.catalog_token() == "selected-token"


@pytest.mark.parametrize("mutation", ["replace", "reorder", "retarget"])
def test_preference_lookup_preserves_newer_queue_decisions(monkeypatch, mutation):
    old = {
        "url": "http://jellyfin.example/Videos/old/stream",
        "provider": "jellyfin",
        "jellyfin_item_id": "old",
        "title": "Old",
    }
    monkeypatch.setattr(state, "QUEUE", state._RevisionedQueue([old]))
    old_id = state.queue_item_id(old)
    monkeypatch.setattr(state, "persist_queue", lambda: True)
    monkeypatch.setattr(player, "prime_mpv_up_next_from_queue", lambda **kw: None)
    entered, release = threading.Event(), threading.Event()

    def lookup(item_id):
        entered.set()
        assert release.wait(5)
        return "1", ""

    monkeypatch.setattr(jellyfin_service, "preferred_stream_indices", lookup)
    results = []
    worker = threading.Thread(
        target=lambda: results.append(jellyfin_service.retarget_queue_stream_preferences()),
        daemon=True,
    )
    worker.start()
    try:
        assert entered.wait(5)
        with state.QUEUE_LOCK:
            if mutation == "replace":
                state.QUEUE.clear()
            elif mutation == "retarget":
                state.QUEUE[0]["url"] += "?AudioStreamIndex=2"
            else:
                state.QUEUE[0]["thumbnail"] = "https://example.com/new-art.jpg"
            state.QUEUE.insert(0, {"url": "https://example.com/new", "title": "New"})
        new_id = state.queue_item_id(state.QUEUE[0])
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert state.queue_item_id(state.QUEUE[0]) == new_id
    if mutation == "replace":
        assert [item["title"] for item in state.QUEUE] == ["New"]
        assert results == [0]
    else:
        assert [item["title"] for item in state.QUEUE] == ["New", "Old"]
        assert state.queue_item_id(state.QUEUE[1]) == old_id
        if mutation == "retarget":
            assert "AudioStreamIndex=2" in state.QUEUE[1]["url"]
            assert results == [0]
        else:
            assert "audioStreamIndex=1" in state.QUEUE[1]["url"]
            assert state.QUEUE[1]["thumbnail"] == "https://example.com/new-art.jpg"
            assert results == [1]


# --- command normalization -------------------------------------------------


def test_normalize_action_maps_receiver_aliases() -> None:
    assert jellyfin_service.normalize_action("PlayNow", None) == "play"
    assert jellyfin_service.normalize_action("NextTrack", None) == "next"
    assert jellyfin_service.normalize_action("Unpauseplayback", None) == "resume"
    assert jellyfin_service.normalize_action("SetVolume", None) == "set_volume"
    assert jellyfin_service.normalize_action(None, {"Command": "MuteAudio"}) == "mute"


def test_extract_seek_seconds_converts_ticks_and_ms() -> None:
    ticks = FakeCommandReq(payload={"SeekPositionTicks": 90_000_000})
    assert jellyfin_service.extract_seek_seconds(ticks) == pytest.approx(9.0)
    ms = FakeCommandReq(payload={"PositionMs": 5500})
    assert jellyfin_service.extract_seek_seconds(ms) == pytest.approx(5.5)
    explicit = FakeCommandReq(start_pos=12.5, payload={"PositionTicks": 90_000_000})
    assert jellyfin_service.extract_seek_seconds(explicit) == pytest.approx(12.5)


def test_extract_playlist_items_prefers_rich_entries() -> None:
    payload = {
        "Items": [
            {"Id": "a1", "Name": "Pilot", "MediaSourceId": "ms-1"},
            {"Id": "a2", "Name": "Episode 2"},
        ],
        "ItemIds": ["ignored"],
    }
    items = jellyfin_service.extract_playlist_items(payload)
    assert [it["id"] for it in items] == ["a1", "a2"]
    assert items[0]["media_source_id"] == "ms-1"


def test_external_item_validation_requires_exact_type_and_tmdb_id(monkeypatch) -> None:
    generation = [7]
    monkeypatch.setattr(
        jellyfin_receiver,
        "status",
        lambda: {"enabled": True, "running": True, "server_url": "http://jf.example"},
    )
    monkeypatch.setattr(jellyfin_receiver, "config_generation", lambda: generation[0])
    monkeypatch.setattr(
        jellyfin_receiver,
        "get_item_detail",
        lambda item_id, refresh=False: {
            "item_id": item_id,
            "type": "movie",
            "tmdb_id": 329865,
        },
    )

    validated = jellyfin_service.validate_external_item(
        "jellyfin-item-1", media_type="movie", tmdb_id=329865
    )

    assert validated == {
        "item_id": "jellyfin-item-1",
        "media_type": "movie",
        "tmdb_id": 329865,
        "generation": 7,
    }
    assert (
        jellyfin_service.validate_external_item("jellyfin-item-1", media_type="tv", tmdb_id=329865)
        == {}
    )
    assert (
        jellyfin_service.validate_external_item("jellyfin-item-1", media_type="movie", tmdb_id=11)
        == {}
    )


def test_external_item_dispatch_is_guarded_against_server_switch(monkeypatch) -> None:
    generation = [7]
    calls = []
    monkeypatch.setattr(jellyfin_receiver, "config_generation", lambda: generation[0])

    def dispatch(action, payload, *, guard=None):
        calls.append((action, payload, guard))
        return {"ok": bool(guard()), "action": "queue_only"}

    monkeypatch.setattr(jellyfin_receiver, "dispatch_command", dispatch)
    validated = {
        "item_id": "jellyfin-item-1",
        "media_type": "movie",
        "tmdb_id": 329865,
        "generation": 7,
    }

    result = jellyfin_service.dispatch_external_item(validated, command="play_last")

    assert result == {"ok": True, "action": "queue_only"}
    assert calls[0][0:2] == (
        "Play",
        {"ItemId": "jellyfin-item-1", "PlayCommand": "PlayLast"},
    )
    generation[0] = 8
    assert jellyfin_service.dispatch_external_item(validated, command="play_now") == {
        "ok": False,
        "reason": "config_changed",
    }
    assert len(calls) == 1


def test_external_item_dispatch_combines_caller_and_server_guards(monkeypatch) -> None:
    generation = [7]
    caller_current = [True]
    observed = []
    monkeypatch.setattr(jellyfin_receiver, "config_generation", lambda: generation[0])

    def dispatch(action, payload, *, guard=None):
        caller_current[0] = False
        observed.append(bool(guard()))
        return {"ok": bool(observed[-1]), "reason": "config_changed"}

    monkeypatch.setattr(jellyfin_receiver, "dispatch_command", dispatch)
    result = jellyfin_service.dispatch_external_item(
        {"item_id": "item-1", "generation": 7},
        command="play_now",
        guard=lambda: caller_current[0],
    )

    assert result["ok"] is False
    assert observed == [False]


# --- stream selection policy -----------------------------------------------


def _detail(**overrides) -> dict:
    base = {
        "item_id": "item-1",
        "video_codec": "h264",
        "video_height": 1080,
        "video_bit_depth": 8,
        "video_bitrate": 8_000_000,
        "audio_streams": [],
        "subtitle_streams": [],
    }
    base.update(overrides)
    return base


def test_select_playback_url_direct_when_profile_is_healthy(monkeypatch) -> None:
    monkeypatch.setattr(
        jellyfin_receiver,
        "get_item_detail",
        lambda iid, refresh=False, user_id_override="": _detail(),
    )
    monkeypatch.setattr(
        video_profile,
        "get_profile",
        lambda: {"decode_profile": "intel_amd64_qsv", "av1_allowed": True},
    )
    monkeypatch.setattr(player, "native_qt_runtime_active", lambda: False)

    selected = jellyfin_service.select_playback_url(
        item_id="item-1",
        source_url="http://jf.example/Videos/item-1/stream?static=true",
        server_url="http://jf.example",
        api_key="tok",
        settings={"jellyfin_playback_mode": "auto"},
    )
    assert selected["mode"] == "direct"
    assert selected["reason"] == "direct_ok"
    assert selected["url"] == "http://jf.example/Videos/item-1/stream?static=true"


def test_select_playback_url_transcodes_av1_when_not_allowed(monkeypatch) -> None:
    monkeypatch.setattr(
        jellyfin_receiver, "get_item_detail", lambda iid, refresh=False: _detail(video_codec="av1")
    )
    monkeypatch.setattr(
        video_profile,
        "get_profile",
        lambda: {"decode_profile": "intel_amd64_qsv", "av1_allowed": False},
    )
    monkeypatch.setattr(player, "native_qt_runtime_active", lambda: False)
    resolved: dict[str, object] = {}

    def fake_resolve(iid, **kwargs):
        resolved.update({"item_id": iid, **kwargs})
        return {
            "url": "http://jf.example/Videos/item-1/master.m3u8?api_key=tok",
            "method": "server",
            "media_source_id": "ms-9",
        }

    monkeypatch.setattr(jellyfin_receiver, "resolve_playback_url", fake_resolve)

    selected = jellyfin_service.select_playback_url(
        item_id="item-1",
        source_url="",
        server_url="http://jf.example",
        api_key="tok",
        settings={"jellyfin_playback_mode": "auto"},
    )
    assert selected["mode"] == "transcode"
    assert selected["reason"] == "av1_not_allowed"
    assert selected["media_source_id"] == "ms-9"
    assert resolved["prefer_transcode"] is True


def test_select_playback_url_builds_fallback_master_url(monkeypatch) -> None:
    monkeypatch.setattr(jellyfin_receiver, "get_item_detail", lambda iid, refresh=False: {})
    monkeypatch.setattr(video_profile, "get_profile", lambda: {})
    monkeypatch.setattr(player, "native_qt_runtime_active", lambda: False)
    monkeypatch.setattr(jellyfin_receiver, "resolve_playback_url", lambda iid, **kw: {})

    selected = jellyfin_service.select_playback_url(
        item_id="item-1",
        source_url="",
        server_url="http://jf.example",
        api_key="tok",
        settings={"jellyfin_playback_mode": "auto"},
    )
    # Detail lookup failed -> compatibility-first transcode via built master URL.
    assert selected["mode"] == "transcode"
    assert selected["reason"] == "auto_no_detail"
    assert selected["method"] == "fallback_master"
    assert "/Videos/item-1/master.m3u8" in selected["url"]


def test_forced_transcode_mode_overrides_healthy_direct(monkeypatch) -> None:
    monkeypatch.setattr(jellyfin_receiver, "get_item_detail", lambda iid, refresh=False: _detail())
    monkeypatch.setattr(
        video_profile,
        "get_profile",
        lambda: {"decode_profile": "intel_amd64_qsv", "av1_allowed": True},
    )
    monkeypatch.setattr(player, "native_qt_runtime_active", lambda: False)
    monkeypatch.setattr(
        jellyfin_receiver,
        "resolve_playback_url",
        lambda iid, **kw: {
            "url": "http://jf.example/t.m3u8",
            "method": "server",
            "media_source_id": "",
        },
    )

    selected = jellyfin_service.select_playback_url(
        item_id="item-1",
        source_url="http://jf.example/Videos/item-1/stream?static=true",
        server_url="http://jf.example",
        api_key="tok",
        settings={"jellyfin_playback_mode": "transcode"},
    )
    assert selected["mode"] == "transcode"
    assert selected["reason"] == "forced_transcode_mode"


# --- track preference ------------------------------------------------------


def test_preferred_stream_indices_match_language_settings(monkeypatch) -> None:
    monkeypatch.setattr(
        state, "get_settings", lambda: {"jellyfin_audio_lang": "jpn", "jellyfin_sub_lang": "en"}
    )
    monkeypatch.setattr(
        jellyfin_receiver,
        "get_item_detail",
        lambda iid, refresh=False: {
            "audio_streams": [
                {"index": 0, "language": "eng"},
                {"index": 1, "language": "jpn"},
            ],
            "subtitle_streams": [
                {"index": 2, "language": "eng"},
            ],
        },
    )
    audio_idx, sub_idx = jellyfin_service.preferred_stream_indices("item-1")
    assert audio_idx == "1"
    assert sub_idx == "2"


def test_preferred_stream_indices_subtitles_off(monkeypatch) -> None:
    monkeypatch.setattr(
        state, "get_settings", lambda: {"jellyfin_audio_lang": "", "jellyfin_sub_lang": "off"}
    )
    monkeypatch.setattr(
        jellyfin_receiver,
        "get_item_detail",
        lambda iid, refresh=False: {"audio_streams": [], "subtitle_streams": []},
    )
    audio_idx, sub_idx = jellyfin_service.preferred_stream_indices("item-1")
    assert audio_idx == ""
    assert sub_idx == "-1"


def test_try_set_mpv_audio_track_picks_language_match(monkeypatch) -> None:
    track_list = [
        {"type": "audio", "id": 1, "lang": "eng", "ff-index": 0},
        {"type": "audio", "id": 2, "lang": "jpn", "ff-index": 1, "selected": True},
    ]
    sets: list[tuple[str, object]] = []
    monkeypatch.setattr(player, "mpv_get", lambda prop: list(track_list))
    monkeypatch.setattr(player, "mpv_get_many", lambda keys, *, fresh: {"track-list": track_list})
    monkeypatch.setattr(player, "mpv_set", lambda prop, val: sets.append((prop, val)))

    assert jellyfin_service.try_set_mpv_audio_track(language="jpn") is True
    assert ("aid", 2) in sets


# --- stopped/progress payloads ----------------------------------------------


def test_stopped_snapshot_from_now_snaps_near_complete_to_runtime() -> None:
    now = {
        "jellyfin_item_id": "item-1",
        "jellyfin_media_source_id": "ms-1",
        "url": "http://jf.example/Videos/item-1/stream",
    }
    payload = jellyfin_service.stopped_snapshot_from_now(
        now, position_sec=995.0, duration_sec=1000.0
    )
    assert payload["ItemId"] == "item-1"
    assert payload["MediaSourceId"] == "ms-1"
    # 99.5% > default 98% complete ratio -> snapped to full runtime.
    assert payload["PositionTicks"] == payload["RunTimeTicks"]
    assert payload["PlayedPercentage"] == 100.0


def test_progress_snapshot_reads_player_props(monkeypatch) -> None:
    monkeypatch.setattr(
        state,
        "NOW_PLAYING",
        {"jellyfin_item_id": "item-1", "url": "http://jf.example/v"},
        raising=False,
    )
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(
        player,
        "mpv_get_many",
        lambda props: {
            "pause": True,
            "time-pos": 30.0,
            "duration": 300.0,
            "mute": False,
            "volume": 80.0,
        },
    )
    payload = jellyfin_service.progress_snapshot()
    assert payload["ItemId"] == "item-1"
    assert payload["IsPaused"] is True
    assert payload["PositionTicks"] == 300_000_000
    assert payload["RunTimeTicks"] == 3_000_000_000
    assert payload["VolumeLevel"] == 80


# --- command ingress with fake adapters --------------------------------------


def test_handle_command_dispatches_pause_through_controls(monkeypatch) -> None:
    jellyfin_service.reset_command_state()
    monkeypatch.setattr(jellyfin_receiver, "status", lambda: {"enabled": True})
    marks: list[str] = []
    monkeypatch.setattr(jellyfin_receiver, "mark_command", lambda action: marks.append(action))
    monkeypatch.setattr(jellyfin_receiver, "mark_heartbeat", lambda: None)
    hints: list[bool] = []
    monkeypatch.setattr(jellyfin_service, "emit_progress_hint", lambda: hints.append(True))
    controls = {"pause": lambda: {"paused": True}}

    out = jellyfin_service.handle_command(
        FakeCommandReq(action="Pause"), controls=controls, ui=_noop_ui()
    )

    assert out == {"ok": True, "action": "pause", "result": {"paused": True}}
    assert marks == ["pause"]
    assert hints == [True]


def test_handle_command_suppresses_duplicate_command_ids(monkeypatch) -> None:
    jellyfin_service.reset_command_state()
    monkeypatch.setattr(jellyfin_receiver, "status", lambda: {"enabled": True})
    monkeypatch.setattr(jellyfin_receiver, "mark_command", lambda action: None)
    monkeypatch.setattr(jellyfin_receiver, "mark_heartbeat", lambda: None)
    monkeypatch.setattr(jellyfin_service, "emit_progress_hint", lambda: None)
    pauses: list[bool] = []
    controls = {"pause": lambda: pauses.append(True) or {"paused": True}}
    req = FakeCommandReq(action="Pause", payload={"CommandId": "cmd-1"})

    first = jellyfin_service.handle_command(req, controls=controls, ui=_noop_ui())
    second = jellyfin_service.handle_command(req, controls=controls, ui=_noop_ui())

    assert first["ok"] is True and "suppressed_duplicate_command" not in first
    assert second == {"ok": True, "action": "pause", "suppressed_duplicate_command": True}
    assert pauses == [True]
    jellyfin_service.reset_command_state()


def test_handle_command_play_uses_playback_service(monkeypatch) -> None:
    jellyfin_service.reset_command_state()
    monkeypatch.setattr(
        jellyfin_receiver, "status", lambda: {"enabled": True, "server_url": "http://jf.example"}
    )
    monkeypatch.setattr(jellyfin_receiver, "mark_command", lambda action: None)
    monkeypatch.setattr(jellyfin_receiver, "mark_heartbeat", lambda: None)
    monkeypatch.setattr(jellyfin_receiver, "get_item_detail", lambda iid, refresh=False: _detail())
    monkeypatch.setattr(jellyfin_receiver, "session_token", lambda: "tok")
    monkeypatch.setattr(jellyfin_receiver, "api_key", lambda: "")
    monkeypatch.setattr(
        video_profile,
        "get_profile",
        lambda: {"decode_profile": "intel_amd64_qsv", "av1_allowed": True},
    )
    monkeypatch.setattr(player, "native_qt_runtime_active", lambda: False)
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(player, "recent_jellyfin_stop_matches", lambda **kw: False)
    monkeypatch.setattr(state, "get_settings", lambda: {"jellyfin_playback_mode": "direct"})
    monkeypatch.setattr(jellyfin_service, "emit_progress_hint", lambda: None)
    monkeypatch.setattr(
        jellyfin_service,
        "smart_item_from_url",
        lambda url, start_pos=None: {"url": url, "title": "Movie"},
    )
    monkeypatch.setattr(jellyfin_service, "preferred_stream_indices", lambda iid: ("", ""))

    suppressed: list[float] = []
    played: list[dict] = []
    now_updates: list[dict] = []
    monkeypatch.setattr(
        playback_service, "suppress_auto_next", lambda sec, **kw: suppressed.append(sec)
    )
    monkeypatch.setattr(
        playback_service,
        "play_now",
        lambda item, **kw: played.append({"item": item, **kw}) or dict(item),
    )
    monkeypatch.setattr(
        playback_service, "update_now_playing", lambda now: now_updates.append(dict(now))
    )

    events: list[str] = []
    ui = _noop_ui()
    ui["jellyfin_event"] = lambda event, **kw: events.append(event)

    out = jellyfin_service.handle_command(
        FakeCommandReq(action="Play", payload={"ItemId": "item-1"}),
        controls={},
        ui=ui,
    )

    assert out["ok"] is True and out["action"] == "play"
    assert suppressed == [2.0]
    assert len(played) == 1
    assert played[0]["mode"] == "jellyfin_play"
    assert played[0]["clear_queue"] is False
    assert now_updates and now_updates[-1]["jellyfin_item_id"] == "item-1"
    assert events == ["play"]
    jellyfin_service.reset_command_state()


def test_handle_command_playlist_enriches_queue_metadata(monkeypatch) -> None:
    jellyfin_service.reset_command_state()
    monkeypatch.setattr(
        jellyfin_receiver, "status", lambda: {"enabled": True, "server_url": "http://jf.example"}
    )
    monkeypatch.setattr(jellyfin_receiver, "mark_command", lambda action: None)
    monkeypatch.setattr(jellyfin_receiver, "mark_heartbeat", lambda: None)
    monkeypatch.setattr(jellyfin_receiver, "get_item_detail", lambda iid, refresh=False: _detail())
    monkeypatch.setattr(jellyfin_receiver, "session_token", lambda: "tok")
    monkeypatch.setattr(jellyfin_receiver, "api_key", lambda: "")

    metadata_calls: list[tuple[str, str]] = []

    def fake_metadata(iid, *, token_override="", server_url_override="", user_id_override=""):
        metadata_calls.append((iid, user_id_override))
        return {
            "title": f"Episode {iid}",
            "channel": "Series · S01",
            "thumbnail": f"http://jf.example/Items/{iid}/Images/Primary",
        }

    monkeypatch.setattr(jellyfin_receiver, "get_item_metadata", fake_metadata)
    monkeypatch.setattr(
        video_profile,
        "get_profile",
        lambda: {"decode_profile": "intel_amd64_qsv", "av1_allowed": True},
    )
    monkeypatch.setattr(player, "native_qt_runtime_active", lambda: False)
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(player, "recent_jellyfin_stop_matches", lambda **kw: False)
    monkeypatch.setattr(player, "prime_mpv_up_next_from_queue", lambda force=False: None)
    monkeypatch.setattr(state, "get_settings", lambda: {"jellyfin_playback_mode": "direct"})
    monkeypatch.setattr(state, "QUEUE", [])
    monkeypatch.setattr(state, "NOW_PLAYING", {})
    monkeypatch.setattr(state, "persist_queue", lambda: None)
    monkeypatch.setattr(jellyfin_service, "emit_progress_hint", lambda: None)
    smart_item_users: list[str] = []

    def fake_smart_item(url, start_pos=None, user_id_override=""):
        smart_item_users.append(user_id_override)
        return {"url": url, "title": "Episode ep-1"}

    monkeypatch.setattr(
        jellyfin_service,
        "smart_item_from_url",
        fake_smart_item,
    )
    monkeypatch.setattr(
        jellyfin_service,
        "preferred_stream_indices",
        lambda iid, user_id_override="": ("", ""),
    )
    monkeypatch.setattr(playback_service, "suppress_auto_next", lambda sec, **kw: None)
    monkeypatch.setattr(playback_service, "play_now", lambda item, **kw: dict(item))
    monkeypatch.setattr(playback_service, "update_now_playing", lambda now: None)
    gavin_uid = "0123456789abcdef0123456789abcdef"
    monkeypatch.setattr(
        jellyfin_receiver, "verify_server_user_active", lambda uid: uid == gavin_uid
    )

    out = jellyfin_service.handle_command(
        FakeCommandReq(
            action="Play",
            payload={
                "ItemIds": ["ep-1", "ep-2", "ep-3"],
                "PlayCommand": "PlayNow",
                "ControllingUserId": gavin_uid,
            },
        ),
        controls={},
        ui=_noop_ui(),
        command_source="server_ws",
    )

    assert out["ok"] is True and out["action"] == "play"
    assert metadata_calls == [
        ("ep-2", gavin_uid),
        ("ep-3", gavin_uid),
    ]
    assert smart_item_users == [gavin_uid]
    assert [q["jellyfin_item_id"] for q in state.QUEUE] == ["ep-2", "ep-3"]
    assert [q["jellyfin_controlling_user_id"] for q in state.QUEUE] == [gavin_uid, gavin_uid]
    assert [q["title"] for q in state.QUEUE] == ["Episode ep-2", "Episode ep-3"]
    assert state.QUEUE[0]["channel"] == "Series · S01"
    assert state.QUEUE[0]["thumbnail"] == "http://jf.example/Items/ep-2/Images/Primary"
    jellyfin_service.reset_command_state()


# --- server-type detection (Emby support) ----------------------------------


class _FakeSystemInfoResp:
    def __init__(self, body: bytes):
        self._body = body

    def read(self, _limit: int = -1) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _fake_system_info(monkeypatch, payload) -> None:
    import json as _json

    def fake_urlopen(req, timeout=None):
        if isinstance(payload, Exception):
            raise payload
        return _FakeSystemInfoResp(_json.dumps(payload).encode("utf-8"))

    monkeypatch.setattr(jellyfin_receiver._urlrequest, "urlopen", fake_urlopen)


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"ProductName": "Jellyfin Server", "Version": "10.9.0", "Id": "j1"}, "jellyfin"),
        ({"ProductName": "Emby Server", "Version": "4.8.0", "Id": "e1"}, "emby"),
        # Emby 3.5.x omits ProductName from the public system info entirely.
        ({"Version": "3.5.3", "Id": "e2"}, "emby"),
    ],
)
def test_detect_server_type_classifies_products(monkeypatch, payload, expected) -> None:
    _fake_system_info(monkeypatch, payload)

    result = jellyfin_receiver.detect_server_type("http://media.example:8096/")

    assert result["ok"] is True
    assert result["server_type"] == expected


def test_detect_server_type_rejects_unrecognizable_and_unreachable(monkeypatch) -> None:
    _fake_system_info(monkeypatch, {"hello": "world"})
    result = jellyfin_receiver.detect_server_type("http://media.example:8096")
    assert result["ok"] is False and result["server_type"] == ""

    _fake_system_info(monkeypatch, OSError("connection refused"))
    result = jellyfin_receiver.detect_server_type("http://media.example:8096")
    assert result["ok"] is False and result["server_type"] == ""
    assert result["error"]

    result = jellyfin_receiver.detect_server_type("")
    assert result["ok"] is False and result["error"] == "no_server_url"


def test_run_detection_persists_detected_server_type(monkeypatch) -> None:
    updates: list[dict[str, object]] = []
    monkeypatch.setitem(jellyfin_receiver._STATUS, "server_type", "jellyfin")
    monkeypatch.setitem(jellyfin_receiver._STATUS, "server_product_name", "")
    monkeypatch.setitem(jellyfin_receiver._STATUS, "last_detect_ok", None)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "last_detect_ts", None)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "last_detect_error", None)
    monkeypatch.setattr(
        state, "update_settings", lambda patch: updates.append(dict(patch)) or dict(patch)
    )
    _fake_system_info(monkeypatch, {"ProductName": "Emby Server", "Version": "4.8.0", "Id": "e1"})

    result = jellyfin_receiver._run_detection("http://emby.example:8096")

    assert result["ok"] is True
    status = jellyfin_receiver.status()
    assert status["server_type"] == "emby"
    assert status["server_product_name"] == "Emby Server"
    assert status["last_detect_ok"] is True
    assert updates == [{"jellyfin_server_type": "emby"}]


def test_run_detection_failure_keeps_existing_server_type(monkeypatch) -> None:
    updates: list[dict[str, object]] = []
    monkeypatch.setitem(jellyfin_receiver._STATUS, "server_type", "jellyfin")
    monkeypatch.setitem(jellyfin_receiver._STATUS, "last_detect_ok", None)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "last_detect_ts", None)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "last_detect_error", None)
    monkeypatch.setattr(
        state, "update_settings", lambda patch: updates.append(dict(patch)) or dict(patch)
    )
    _fake_system_info(monkeypatch, OSError("connection refused"))

    result = jellyfin_receiver._run_detection("http://emby.example:8096")

    assert result["ok"] is False
    status = jellyfin_receiver.status()
    assert status["server_type"] == "jellyfin"
    assert status["last_detect_ok"] is False
    assert status["last_detect_error"]
    assert updates == []


@pytest.mark.parametrize(
    ("server_type", "expected_row_ids"),
    [
        ("jellyfin", ["continue_watching", "next_up", "movies", "shows", "recently_added"]),
        ("emby", ["movies", "shows", "recently_added"]),
    ],
)
def test_home_rows_match_server_capabilities(monkeypatch, server_type, expected_row_ids) -> None:
    requested_urls: list[str] = []

    monkeypatch.setitem(jellyfin_receiver._STATUS, "server_type", server_type)
    monkeypatch.setattr(
        jellyfin_receiver,
        "_catalog_request_inputs",
        lambda: ("http://media.example", "token", "user-1", jellyfin_receiver.config_generation()),
    )

    def fake_get_json(url, *, timeout, token, generation):
        requested_urls.append(url)
        return {"Items": [{"Id": "item-1"}]}

    monkeypatch.setattr(jellyfin_receiver, "_get_json", fake_get_json)
    monkeypatch.setattr(
        jellyfin_receiver,
        "_normalize_catalog_item",
        lambda item, *, base, token: {"item_id": item["Id"]},
    )

    payload = jellyfin_receiver.get_home_rows(limit=5, refresh=True)

    assert [row["id"] for row in payload["rows"]] == expected_row_ids
    if server_type == "emby":
        assert not any("/Items/Resume" in url or "/Shows/NextUp" in url for url in requested_urls)


def test_normalize_catalog_item_exposes_image_roles_and_progress(monkeypatch) -> None:
    def attach(item):
        item["thumbnail_local"] = "/thumbs/cached.jpg"
        return item

    monkeypatch.setattr(jellyfin_receiver, "_attach_thumb", attach)

    item = jellyfin_receiver._normalize_catalog_item(
        {
            "Id": "movie 1",
            "Name": "Movie",
            "Type": "Movie",
            "ImageTags": {"Primary": "primary-tag"},
            "BackdropImageTags": ["backdrop-tag"],
            "RunTimeTicks": 1_000_000_000,
            "ProviderIds": {"Tmdb": "329865", "Imdb": "tt0000001"},
            "UserData": {
                "PlaybackPositionTicks": 250_000_000,
                "Played": False,
                "IsFavorite": True,
            },
        },
        base="http://media.example",
        token="secret token",
    )

    assert item["poster"] == item["thumbnail"]
    assert item["poster_local"] == "/thumbs/cached.jpg"
    assert item["backdrop"] == (
        "http://media.example/Items/movie%201/Images/Backdrop/0?tag=backdrop-tag&api_key=secret+token"
    )
    assert item["progress_percent"] == 25.0
    assert item["is_played"] is False
    assert item["is_favorite"] is True
    assert item["tmdb_id"] == 329865
    assert "provider_ids" not in item


def test_normalize_catalog_item_derives_library_hint_from_path(monkeypatch) -> None:
    monkeypatch.setattr(jellyfin_receiver, "_attach_thumb", lambda item: item)

    item = jellyfin_receiver._normalize_catalog_item(
        {
            "Id": "series-1",
            "Name": "Silo",
            "Type": "Series",
            "ProductionYear": 2023,
            "Path": "/mnt/media/TV Shows 4K/Silo",
        },
        base="http://media.example",
        token="",
    )

    assert item["library_name"] == "TV Shows 4K"
    assert "Path" not in item


def test_library_label_from_path_variants() -> None:
    label = jellyfin_receiver._library_label_from_path

    # Series folder directly under the library root.
    assert label("/mnt/media/TV Shows/Silo", title="Silo") == "TV Shows"
    # Windows separators and a year-suffixed folder still resolve.
    assert label("D:\\media\\TV 4K\\Silo (2023)", title="Silo") == "TV 4K"
    # Episodes resolve through the series folder.
    assert (
        label("/mnt/media/TV Shows/Silo/Season 1/ep.mkv", title="Machines", series_name="Silo")
        == "TV Shows"
    )
    # Movie files fall back to the parent directory.
    assert label("/mnt/media/Movies/Silo (2023).mkv", title="Silo") == "Movies"
    # Junk stays quiet.
    assert label("", title="Silo") == ""
    assert label("movie.mkv", title="Movie") == ""
    # Nothing matched the title, so the depth under the library is unknown.
    # Guessing the parent would name the item's own folder as its library.
    assert label("/mnt/media/Movies/Unmatched Folder/file.mkv", title="Silo") == ""
    assert label("/mnt/media/Movies/Silo/Extras/behind.mkv", title="Nothing") == ""


def test_item_detail_requests_tmdb_provider_identity(monkeypatch) -> None:
    urls = []
    monkeypatch.setattr(
        jellyfin_receiver,
        "_catalog_request_inputs",
        lambda: ("http://media.example", "token", "user-1", jellyfin_receiver.config_generation()),
    )
    monkeypatch.setattr(jellyfin_receiver, "_catalog_cache_get", lambda key: None)
    monkeypatch.setattr(jellyfin_receiver, "_catalog_cache_set", lambda *args, **kwargs: None)
    monkeypatch.setattr(jellyfin_receiver, "_mark_catalog_ok", lambda: None)

    def get_json(url, *, timeout, token, generation):
        urls.append(url)
        return {
            "Id": "item-1",
            "Name": "Movie",
            "Type": "Movie",
            "ProviderIds": {"Tmdb": "329865"},
        }

    monkeypatch.setattr(jellyfin_receiver, "_get_json", get_json)

    item = jellyfin_receiver.get_item_detail("item-1", refresh=True)

    assert item["tmdb_id"] == 329865
    assert urls and "ProviderIds" in urls[0]


def test_persist_server_type_writes_only_on_change(monkeypatch) -> None:
    updates: list[dict[str, object]] = []
    monkeypatch.setitem(jellyfin_receiver._STATUS, "server_type", "emby")
    monkeypatch.setattr(
        state, "update_settings", lambda patch: updates.append(dict(patch)) or dict(patch)
    )

    jellyfin_receiver._persist_server_type("emby", "Emby Server")

    assert updates == []
    assert jellyfin_receiver._STATUS["server_product_name"] == "Emby Server"


def test_set_server_type_updates_live_status_and_clears_stale_product(monkeypatch) -> None:
    monkeypatch.setitem(jellyfin_receiver._STATUS, "server_type", "jellyfin")
    monkeypatch.setitem(jellyfin_receiver._STATUS, "server_product_name", "Jellyfin Server")
    monkeypatch.setattr(state, "update_settings", lambda patch: dict(patch))

    result = jellyfin_receiver.set_server_type(" EMBY ")

    assert result["server_type"] == "emby"
    assert result["server_product_name"] == ""


def test_looks_like_media_url_accepts_emby_hosts() -> None:
    assert jellyfin_service.looks_like_media_url("http://emby.home.test:8096/web/index.html") is True
    assert jellyfin_service.looks_like_media_url("http://jellyfin.home.test:8096/web/") is True
    assert (
        jellyfin_service.looks_like_media_url("http://media.example/Items/abc/PlaybackInfo") is True
    )
    assert jellyfin_service.looks_like_media_url("https://example.com/watch?v=abc") is False


def test_provider_display_name_reflects_server_type(monkeypatch) -> None:
    from relaytv_app import resolver

    monkeypatch.setattr(state, "get_settings", lambda: {"jellyfin_server_type": "emby"})
    assert resolver._provider_display_name("jellyfin") == "Emby"
    assert resolver._provider_display_name("youtube") == "YouTube"

    monkeypatch.setattr(state, "get_settings", lambda: {"jellyfin_server_type": "jellyfin"})
    assert resolver._provider_display_name("jellyfin") == "Jellyfin"

    monkeypatch.setattr(state, "get_settings", lambda: {})
    assert resolver._provider_display_name("jellyfin") == "Jellyfin"


# --- cast-target registration ----------------------------------------------

# Jellyfin's GeneralCommandType, as served by 10.11's OpenAPI schema. Pinned
# here because the bug this guards was advertising PlaystateCommand values in
# a GeneralCommandType field: the server answered 400, and the wrapped-body
# fallback that "succeeded" instead wrote empty capabilities.
GENERAL_COMMAND_TYPES = frozenset(
    {
        "MoveUp",
        "MoveDown",
        "MoveLeft",
        "MoveRight",
        "PageUp",
        "PageDown",
        "PreviousLetter",
        "NextLetter",
        "ToggleOsd",
        "ToggleContextMenu",
        "Select",
        "Back",
        "TakeScreenshot",
        "SendKey",
        "SendString",
        "GoHome",
        "GoToSettings",
        "VolumeUp",
        "VolumeDown",
        "Mute",
        "Unmute",
        "ToggleMute",
        "SetVolume",
        "SetAudioStreamIndex",
        "SetSubtitleStreamIndex",
        "ToggleFullscreen",
        "DisplayContent",
        "GoToSearch",
        "DisplayMessage",
        "SetRepeatMode",
        "ChannelUp",
        "ChannelDown",
        "Guide",
        "ToggleStats",
        "PlayMediaSource",
        "PlayTrailers",
        "SetShuffleQueue",
        "PlayState",
        "PlayNext",
        "ToggleOsdMenu",
        "Play",
        "SetMaxStreamingBitrate",
        "SetPlaybackOrder",
    }
)


def test_advertised_commands_are_all_general_command_types() -> None:
    unknown = set(jellyfin_receiver.CAPABILITY_COMMANDS) - GENERAL_COMMAND_TYPES
    assert unknown == set(), f"not GeneralCommandType members: {sorted(unknown)}"


def test_capabilities_body_is_not_wrapped() -> None:
    """A wrapped body binds as an all-default DTO and erases capabilities.

    The server still answers 204, so nothing downstream notices.
    """
    payload = jellyfin_receiver.capabilities_payload()
    assert "Capabilities" not in payload
    assert payload["SupportsMediaControl"] is True
    assert payload["PlayableMediaTypes"] == ["Video", "Audio"]
    assert "PlayState" in payload["SupportedCommands"]


def test_register_posts_the_unwrapped_body_and_verifies_it(monkeypatch) -> None:
    posts: list[tuple[str, dict]] = []
    monkeypatch.setitem(jellyfin_receiver._STATUS, "enabled", True)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "running", True)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "server_url", "http://jf.test:8096")
    monkeypatch.setitem(jellyfin_receiver._STATUS, "device_id", "relaytv-den")
    monkeypatch.setattr(
        jellyfin_receiver,
        "_post_json_for",
        lambda context, path, payload, timeout=3.0: posts.append(
            (jellyfin_receiver._context_url(context, path), payload)
        ),
    )
    monkeypatch.setattr(
        jellyfin_receiver,
        "_read_session_capabilities_for",
        lambda context, device_id="", timeout=3.0: {
            "DeviceId": device_id,
            "SupportsMediaControl": True,
        },
    )

    out = jellyfin_receiver.register_receiver_once()

    assert out["ok"] is True
    assert out["verified"] is True
    assert len(posts) == 1
    url, body = posts[0]
    assert url == "http://jf.test:8096/Sessions/Capabilities/Full"
    assert body == jellyfin_receiver.capabilities_payload()
    assert jellyfin_receiver._STATUS["media_control_verified"] is True


def test_register_fails_when_the_server_did_not_record_media_control(monkeypatch) -> None:
    """The exact live failure: 204 accepted, capabilities silently empty."""
    monkeypatch.setitem(jellyfin_receiver._STATUS, "enabled", True)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "running", True)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "server_url", "http://jf.test:8096")
    monkeypatch.setitem(jellyfin_receiver._STATUS, "device_id", "relaytv-den")
    monkeypatch.setattr(
        jellyfin_receiver,
        "_post_json_for",
        lambda context, path, payload, timeout=3.0: None,
    )
    monkeypatch.setattr(
        jellyfin_receiver,
        "_post_no_body_for",
        lambda context, path, timeout=3.0: None,
    )
    monkeypatch.setattr(
        jellyfin_receiver,
        "_read_session_capabilities_for",
        lambda context, device_id="", timeout=3.0: {
            "DeviceId": device_id,
            "SupportsMediaControl": False,
        },
    )

    out = jellyfin_receiver.register_receiver_once()

    assert out["ok"] is False
    assert "media control" in str(out["error"])
    assert jellyfin_receiver._STATUS["connected"] is False


def test_register_accepts_a_server_that_hides_its_session_list(monkeypatch) -> None:
    """A proxy or an Emby build may not answer the readback; that is not a failure."""
    monkeypatch.setitem(jellyfin_receiver._STATUS, "enabled", True)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "running", True)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "server_url", "http://jf.test:8096")
    monkeypatch.setitem(jellyfin_receiver._STATUS, "device_id", "relaytv-den")
    monkeypatch.setattr(
        jellyfin_receiver,
        "_post_json_for",
        lambda context, path, payload, timeout=3.0: None,
    )

    def _boom(context, device_id="", timeout=3.0):
        raise RuntimeError("404")

    monkeypatch.setattr(jellyfin_receiver, "_read_session_capabilities_for", _boom)

    out = jellyfin_receiver.register_receiver_once()

    assert out["ok"] is True
    assert out["verified"] is None


def test_register_falls_back_to_the_query_form_for_emby(monkeypatch) -> None:
    attempts: list[str] = []
    monkeypatch.setitem(jellyfin_receiver._STATUS, "enabled", True)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "running", True)
    monkeypatch.setitem(jellyfin_receiver._STATUS, "server_url", "http://emby.test:8096")
    monkeypatch.setitem(jellyfin_receiver._STATUS, "device_id", "relaytv-den")

    def _reject_body(context, path, payload, timeout=3.0):
        attempts.append(jellyfin_receiver._context_url(context, path))
        raise RuntimeError("HTTP 400")

    def _accept_query(context, path, timeout=3.0):
        attempts.append(jellyfin_receiver._context_url(context, path))

    monkeypatch.setattr(jellyfin_receiver, "_post_json_for", _reject_body)
    monkeypatch.setattr(jellyfin_receiver, "_post_no_body_for", _accept_query)
    monkeypatch.setattr(
        jellyfin_receiver,
        "_read_session_capabilities_for",
        lambda context, device_id="", timeout=3.0: {},
    )

    out = jellyfin_receiver.register_receiver_once()

    assert out["ok"] is True
    assert out["method"] == "caps_query"
    assert "/Sessions/Capabilities?" in attempts[1]
    assert "supportedCommands=PlayState" in attempts[1]
    # ``id`` on this endpoint is a session id, not a DeviceId. Sending the
    # device id made every fallback 404 with "Session ... not found"; with it
    # omitted the server resolves the session from the Authorization header.
    assert "id=" not in attempts[1]
    assert "relaytv-den" not in attempts[1]


# --- remote-friendly playback reporting ------------------------------------


def test_play_pause_toggles_against_current_state(monkeypatch) -> None:
    calls: list[str] = []
    controls = {
        "stop": lambda: None,
        "pause": lambda: calls.append("pause"),
        "resume": lambda: calls.append("resume"),
        "seek": lambda sec: None,
        "next": lambda: None,
        "previous": lambda: None,
        "set_volume": lambda vol: None,
        "mute": lambda muted: None,
    }
    monkeypatch.setitem(jellyfin_receiver._STATUS, "enabled", True)
    monkeypatch.setattr(jellyfin_service, "emit_progress_hint", lambda: None)

    monkeypatch.setattr(jellyfin_service, "playback_is_paused", lambda: False)
    out = jellyfin_service.handle_command(
        FakeCommandReq(payload={"Command": "PlayPause"}), controls=controls, ui=_noop_ui()
    )
    assert out["action"] == "pause"

    monkeypatch.setattr(jellyfin_service, "playback_is_paused", lambda: True)
    out = jellyfin_service.handle_command(
        FakeCommandReq(payload={"Command": "PlayPause"}), controls=controls, ui=_noop_ui()
    )
    assert out["action"] == "resume"

    assert calls == ["pause", "resume"]


def test_progress_payload_lets_the_remote_scrub(monkeypatch) -> None:
    """Without CanSeek the Jellyfin remote renders a read-only progress bar."""
    monkeypatch.setattr(state, "NOW_PLAYING", {"jellyfin_item_id": "abc", "url": "http://jf/x"})
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(
        player, "mpv_get_many", lambda keys: {"pause": False, "time-pos": 12.0, "duration": 100.0}
    )

    payload = jellyfin_service.progress_snapshot()

    assert payload["CanSeek"] is True
    assert payload["PlayMethod"] == "DirectStream"


def test_play_method_follows_the_selected_stream_mode() -> None:
    assert jellyfin_service.play_method({"jellyfin_stream_mode": "transcode"}) == "Transcode"
    assert jellyfin_service.play_method({"jellyfin_stream_mode": "direct"}) == "DirectStream"
    assert jellyfin_service.play_method({}) == "DirectStream"


# Every message the server is authorized to send by CAPABILITY_COMMANDS, in the
# shape the control socket delivers it. Advertising PlayState authorizes the
# whole PlaystateCommand family, not just the ones the web remote happens to
# use today.
ADVERTISED_TRAFFIC = [
    ("PlayState", {"MessageType": "Playstate", "Data": {"Command": "Pause"}}),
    ("PlayState", {"MessageType": "Playstate", "Data": {"Command": "Unpause"}}),
    ("PlayState", {"MessageType": "Playstate", "Data": {"Command": "PlayPause"}}),
    ("PlayState", {"MessageType": "Playstate", "Data": {"Command": "Stop"}}),
    (
        "PlayState",
        {"MessageType": "Playstate", "Data": {"Command": "Seek", "SeekPositionTicks": 10_000_000}},
    ),
    ("PlayState", {"MessageType": "Playstate", "Data": {"Command": "NextTrack"}}),
    ("PlayState", {"MessageType": "Playstate", "Data": {"Command": "PreviousTrack"}}),
    ("PlayState", {"MessageType": "Playstate", "Data": {"Command": "Rewind"}}),
    ("PlayState", {"MessageType": "Playstate", "Data": {"Command": "FastForward"}}),
    (
        "SetVolume",
        {
            "MessageType": "GeneralCommand",
            "Data": {"Name": "SetVolume", "Arguments": {"Volume": "30"}},
        },
    ),
    ("Mute", {"MessageType": "GeneralCommand", "Data": {"Name": "Mute"}}),
    ("Unmute", {"MessageType": "GeneralCommand", "Data": {"Name": "Unmute"}}),
    ("ToggleMute", {"MessageType": "GeneralCommand", "Data": {"Name": "ToggleMute"}}),
]


@pytest.mark.parametrize(
    "capability,message", ADVERTISED_TRAFFIC, ids=lambda v: v if isinstance(v, str) else ""
)
def test_every_advertised_capability_reaches_a_handler(capability, message, monkeypatch) -> None:
    """Advertising a command RelayTV cannot execute puts a dead button on the remote.

    ToggleMute shipped exactly that way once: accepted by the server, 400 at the
    ingress, silent on the TV.
    """
    from relaytv_app.integrations import jellyfin_ws

    assert capability in jellyfin_receiver.CAPABILITY_COMMANDS

    dispatched: list[str] = []
    controls = {
        name: (lambda *a, _n=name, **kw: dispatched.append(_n))
        for name in (
            "stop",
            "pause",
            "resume",
            "seek",
            "seek_relative",
            "next",
            "previous",
            "set_volume",
            "mute",
        )
    }
    monkeypatch.setitem(jellyfin_receiver._STATUS, "enabled", True)
    monkeypatch.setattr(jellyfin_service, "emit_progress_hint", lambda: None)
    monkeypatch.setattr(jellyfin_service, "playback_is_paused", lambda: False)
    monkeypatch.setattr(jellyfin_service, "playback_is_muted", lambda: False)

    routed = jellyfin_ws.normalize_message(message)
    assert routed is not None, f"{capability}: socket dropped the message"
    action, payload = routed

    out = jellyfin_service.handle_command(
        FakeCommandReq(action=action or None, payload=payload), controls=controls, ui=_noop_ui()
    )
    assert out["ok"] is True
    assert dispatched, f"{capability}: handled but dispatched nothing"


def test_toggle_mute_flips_both_ways(monkeypatch) -> None:
    calls: list[bool] = []
    controls = {
        "stop": lambda: None,
        "pause": lambda: None,
        "resume": lambda: None,
        "seek": lambda sec: None,
        "seek_relative": lambda delta: None,
        "next": lambda: None,
        "previous": lambda: None,
        "set_volume": lambda vol: None,
        "mute": lambda muted: calls.append(muted),
    }
    monkeypatch.setitem(jellyfin_receiver._STATUS, "enabled", True)
    monkeypatch.setattr(jellyfin_service, "emit_progress_hint", lambda: None)

    monkeypatch.setattr(jellyfin_service, "playback_is_muted", lambda: False)
    assert (
        jellyfin_service.handle_command(
            FakeCommandReq(payload={"Name": "ToggleMute"}), controls=controls, ui=_noop_ui()
        )["action"]
        == "mute"
    )

    monkeypatch.setattr(jellyfin_service, "playback_is_muted", lambda: True)
    assert (
        jellyfin_service.handle_command(
            FakeCommandReq(payload={"Name": "ToggleMute"}), controls=controls, ui=_noop_ui()
        )["action"]
        == "unmute"
    )

    assert calls == [True, False]


def test_skip_commands_seek_by_jellyfin_default_amounts(monkeypatch) -> None:
    deltas: list[float] = []
    controls = {
        "stop": lambda: None,
        "pause": lambda: None,
        "resume": lambda: None,
        "seek": lambda sec: None,
        "seek_relative": lambda delta: deltas.append(delta),
        "next": lambda: None,
        "previous": lambda: None,
        "set_volume": lambda vol: None,
        "mute": lambda muted: None,
    }
    monkeypatch.setitem(jellyfin_receiver._STATUS, "enabled", True)
    monkeypatch.setattr(jellyfin_service, "emit_progress_hint", lambda: None)

    jellyfin_service.handle_command(
        FakeCommandReq(payload={"Command": "Rewind"}), controls=controls, ui=_noop_ui()
    )
    jellyfin_service.handle_command(
        FakeCommandReq(payload={"Command": "FastForward"}), controls=controls, ui=_noop_ui()
    )

    assert deltas == [-10.0, 30.0]


def test_progress_stops_when_playback_stops(monkeypatch) -> None:
    """A stopped session must not keep reporting progress.

    NOW_PLAYING is deliberately retained after a stop so RelayTV's own UI can
    resume it. Reporting that to Jellyfin re-created the session's
    NowPlayingItem seconds after Stop cleared it, so every remote showed a
    stale paused entry indefinitely.
    """
    monkeypatch.setattr(state, "NOW_PLAYING", {"jellyfin_item_id": "abc", "url": "http://jf/x"})
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(player, "mpv_get_many", lambda keys: {})

    assert jellyfin_service.progress_snapshot() is None


def test_progress_still_reports_a_paused_item(monkeypatch) -> None:
    """Pause is not stop: a paused mpv still reports playing, and the remote
    needs the position to keep its scrubber honest."""
    monkeypatch.setattr(state, "NOW_PLAYING", {"jellyfin_item_id": "abc", "url": "http://jf/x"})
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(
        player, "mpv_get_many", lambda keys: {"pause": True, "time-pos": 42.0, "duration": 100.0}
    )

    payload = jellyfin_service.progress_snapshot()

    assert payload is not None
    assert payload["IsPaused"] is True
    assert payload["PositionTicks"] == 420_000_000


def test_apply_startup_stream_tracks_selects_language(monkeypatch) -> None:
    set_calls: list[tuple[str, object]] = []
    track_list = [
        {"id": 1, "type": "audio", "lang": "jpn", "src-id": 1, "selected": True},
        {"id": 2, "type": "audio", "lang": "eng", "src-id": 2, "selected": False},
        {"id": 3, "type": "sub", "lang": "eng", "src-id": 3, "selected": False},
    ]

    def fake_mpv_get(key):
        if key == "track-list":
            return track_list
        return None

    def fake_mpv_set(key, val):
        set_calls.append((key, val))
        if key == "aid":
            for t in track_list:
                if t.get("type") == "audio":
                    t["selected"] = t.get("id") == val
        elif key == "sid":
            for t in track_list:
                if t.get("type") == "sub":
                    t["selected"] = t.get("id") == val

    monkeypatch.setattr(player, "mpv_get", fake_mpv_get)
    monkeypatch.setattr(player, "mpv_get_many", lambda keys, **kw: {"track-list": track_list})
    monkeypatch.setattr(player, "mpv_set", fake_mpv_set)
    monkeypatch.setattr(
        state, "NOW_PLAYING", {"jellyfin_item_id": "item1", "url": "http://jf/stream"}
    )
    monkeypatch.setattr(playback_service, "update_now_playing", lambda n, **kw: None)
    monkeypatch.setattr(state, "persist_session", lambda: True)

    jellyfin_service.apply_startup_stream_tracks(
        audio_language="eng",
        subtitle_stream_index="-1",
        run_async=False,
        expected_item_id="item1",
    )

    assert ("aid", 2) in set_calls
    assert ("sid", "no") in set_calls


def test_enrich_now_stream_metadata_uses_runtime_mpv_track(monkeypatch) -> None:
    track_list = [
        {"id": 1, "type": "audio", "lang": "jpn", "ff-index": 1, "selected": False},
        {"id": 2, "type": "audio", "lang": "eng", "ff-index": 2, "selected": True},
    ]
    monkeypatch.setattr(player, "mpv_get", lambda k: track_list if k == "track-list" else None)

    detail = {
        "audio_streams": [
            {"index": 1, "language": "jpn", "display": "Japanese"},
            {"index": 2, "language": "eng", "display": "English"},
        ]
    }
    now = {"url": "http://jf/stream?audioStreamIndex=1", "jellyfin_item_id": "abc"}
    enriched = jellyfin_service.enrich_now_stream_metadata(now, detail=detail)

    # Runtime track 2 (English) overrides stale URL param 1 (Japanese)
    assert enriched.get("audio_language") == "eng"
    assert enriched.get("jellyfin_audio_language") == "eng"


def test_smart_item_from_url_includes_preferred_stream_indices(monkeypatch) -> None:
    monkeypatch.setattr(jellyfin_receiver, "status", lambda: {"server_url": "http://jf"})
    monkeypatch.setattr(
        jellyfin_service, "preferred_stream_indices", lambda item_id, user_id_override=None: (2, 5)
    )
    monkeypatch.setattr(
        jellyfin_service,
        "select_playback_url",
        lambda **kwargs: {"url": "http://jf/stream", "mode": "direct"},
    )
    monkeypatch.setattr(jellyfin_receiver, "get_item_metadata", lambda *args, **kwargs: {})

    item = jellyfin_service.smart_item_from_url("http://jf/Items/123/Download")
    assert item["jellyfin_audio_stream_index"] == 2
    assert item["jellyfin_subtitle_stream_index"] == 5


@pytest.mark.parametrize("replacement", ["upload", "same_item", "stop"])
def test_startup_tracks_discard_retired_playback_after_blocked_read(monkeypatch, replacement):
    entered, release = threading.Event(), threading.Event()
    tracks = [{"id": 2, "type": "audio", "lang": "eng", "selected": True}]
    writes = []
    publications = []
    errors = []
    monkeypatch.setattr(state, "NOW_PLAYING", {"jellyfin_item_id": "item1"})
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(state, "SESSION_POSITION", 0)
    monkeypatch.setattr(state, "_persist_session_payload", lambda *args: True)
    monkeypatch.setattr(state, "persist_queue", lambda: True)
    monkeypatch.setattr(state, "get_settings", lambda: {})
    monkeypatch.setattr(player, "mpv_set", lambda key, value: writes.append((key, value)))
    monkeypatch.setattr(playback_service, "update_now_playing", publications.append)

    def read(key):
        entered.set()
        assert release.wait(5)
        return tracks

    monkeypatch.setattr(player, "mpv_get", read)
    intent = player.claim_playback_intent()

    def run():
        try:
            jellyfin_service.apply_startup_stream_tracks(
                audio_language="eng",
                expected_item_id="item1",
                playback_intent=intent,
                run_async=False,
            )
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert entered.wait(5)
        if replacement == "stop":
            playback_service.clear_session()
        else:
            player.claim_playback_intent()
            state.NOW_PLAYING = (
                {"jellyfin_item_id": "item1", "url": "http://replacement"}
                if replacement == "same_item"
                else {"provider": "upload"}
            )
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert errors == []
    assert writes == []
    assert publications == []


def test_startup_tracks_reject_missing_jellyfin_identity(monkeypatch):
    writes = []
    monkeypatch.setattr(state, "NOW_PLAYING", {"provider": "upload"})
    monkeypatch.setattr(state, "get_settings", lambda: {})
    monkeypatch.setattr(
        player,
        "mpv_get",
        lambda key: [
            {"id": 2, "type": "audio", "lang": "eng", "selected": True},
        ],
    )
    monkeypatch.setattr(player, "mpv_set", lambda key, value: writes.append((key, value)))
    jellyfin_service.apply_startup_stream_tracks(
        audio_language="eng",
        expected_item_id="old-item",
        run_async=False,
    )
    assert writes == []


def test_track_effect_serializes_with_new_playback_intent(monkeypatch):
    entered, release, competing, claimed = (threading.Event() for _ in range(4))
    outcomes = []
    intent = player.claim_playback_intent()

    def effect():
        entered.set()
        assert release.wait(5)
        outcomes.append("track written")

    def replace():
        competing.set()
        player.claim_playback_intent()
        outcomes.append("new playback")
        claimed.set()

    worker = threading.Thread(target=lambda: player.apply_playback_intent(intent, effect))
    competitor = threading.Thread(target=replace)
    worker.start()
    try:
        assert entered.wait(5)
        competitor.start()
        assert competing.wait(5)
        assert not claimed.wait(0.1)
    finally:
        release.set()
        worker.join(5)
        if competitor.ident is not None:
            competitor.join(5)
    assert not worker.is_alive()
    assert not competitor.is_alive()
    assert outcomes == ["track written", "new playback"]


@pytest.mark.parametrize("mode", ["transcode", "remux"])
def test_enrich_converted_stream_preserves_original_track_indexes(monkeypatch, mode):
    monkeypatch.setattr(
        player,
        "mpv_get",
        lambda key: [
            {"id": 1, "type": "audio", "lang": "eng", "ff-index": 1, "selected": True},
        ],
    )
    monkeypatch.setattr(
        player,
        "mpv_get_many",
        lambda keys: {
            "track-list": [
                {"id": 1, "type": "sub", "lang": "eng", "ff-index": 2, "selected": True}
            ],
            "sid": 1,
            "sub-visibility": True,
        },
    )
    detail = {
        "audio_streams": [{"index": 1, "language": "jpn"}, {"index": 2, "language": "eng"}],
        "subtitle_streams": [{"index": 2, "language": "jpn"}, {"index": 3, "language": "eng"}],
    }
    now = {
        "jellyfin_stream_mode": mode,
        "jellyfin_audio_stream_index": "2",
        "jellyfin_subtitle_stream_index": "3",
    }
    enriched = jellyfin_service.enrich_now_stream_metadata(now, detail=detail)
    assert enriched["jellyfin_audio_stream_index"] == "2"
    assert enriched["jellyfin_subtitle_stream_index"] == "3"
    assert enriched["audio_language"] == "eng"
    assert enriched["subtitle_language"] == "eng"


def test_enrich_now_stream_metadata_preserves_explicit_empty_stream_lists() -> None:
    now = {"provider": "jellyfin", "jellyfin_item_id": "item-empty"}
    enriched_empty = jellyfin_service.enrich_now_stream_metadata(
        now,
        detail={"audio_streams": [], "subtitle_streams": []},
    )
    assert enriched_empty["audio_streams"] == []
    assert enriched_empty["subtitle_streams"] == []

    enriched_unknown = jellyfin_service.enrich_now_stream_metadata(now, detail={})
    assert "audio_streams" not in enriched_unknown
    assert "subtitle_streams" not in enriched_unknown


def test_apply_startup_stream_tracks_enriches_queue_item_metadata_and_url_indices(
    monkeypatch,
) -> None:
    set_calls: list[tuple[str, object]] = []
    published: list[dict[str, object]] = []
    track_list = [
        {"id": 1, "type": "audio", "lang": "eng", "ff-index": 1, "selected": True},
        {"id": 2, "type": "sub", "lang": "eng", "ff-index": 3, "selected": True},
    ]
    monkeypatch.setattr(
        player,
        "mpv_get",
        lambda key: list(track_list) if key == "track-list" else None,
    )
    monkeypatch.setattr(
        player,
        "mpv_get_many",
        lambda keys: {
            "track-list": list(track_list),
            "sid": "no",
            "sub-visibility": False,
        },
    )
    monkeypatch.setattr(player, "mpv_set", lambda key, val: set_calls.append((key, val)))
    monkeypatch.setattr(state, "get_settings", lambda: {})
    monkeypatch.setattr(
        jellyfin_receiver,
        "get_item_detail",
        lambda item_id, refresh=False, user_id_override="": {
            "item_id": item_id,
            "audio_streams": [{"index": 1, "language": "eng", "display": "English"}],
            "subtitle_streams": [{"index": 3, "language": "eng", "display": "English"}],
        },
    )
    now_initial = {
        "provider": "jellyfin",
        "jellyfin_item_id": "fd21d371452f90b5e2ef6ef16b77801c",
        "url": "http://jf.example/Videos/fd21d371452f90b5e2ef6ef16b77801c/stream?static=true&subtitleStreamIndex=-1",
        "mode": "auto_next_queue",
    }
    monkeypatch.setattr(state, "NOW_PLAYING", dict(now_initial))
    monkeypatch.setattr(
        playback_service,
        "update_now_playing",
        lambda updated, **kw: published.append(dict(updated)),
    )
    monkeypatch.setattr(state, "persist_session", lambda: True)
    intent = player.claim_playback_intent()

    jellyfin_service.apply_startup_stream_tracks(
        expected_item_id="fd21d371452f90b5e2ef6ef16b77801c",
        playback_intent=intent,
        run_async=False,
    )

    assert ("sid", "no") in set_calls
    assert len(published) == 2
    assert published[-1]["subtitle_streams"] == [
        {"index": 3, "language": "eng", "display": "English"}
    ]
    assert published[-1]["audio_streams"] == [
        {"index": 1, "language": "eng", "display": "English"}
    ]
    assert published[-1]["jellyfin_subtitle_stream_index"] == "-1"
    assert published[-1]["subtitle_language"] == "off"


@pytest.mark.parametrize("track", ["audio", "subtitle"])
def test_startup_metadata_fetch_preserves_in_place_track_switch(monkeypatch, track):
    entered, release = threading.Event(), threading.Event()
    writes, writes_at_fetch, errors = [], [], []
    tracks = [
        {"id": 1, "type": "audio", "lang": "jpn", "ff-index": 1, "selected": True},
        {"id": 2, "type": "audio", "lang": "eng", "ff-index": 2, "selected": False},
        {"id": 3, "type": "sub", "lang": "eng", "ff-index": 3, "selected": False},
    ]
    props = {"track-list": tracks, "sid": "no", "sub-visibility": False}
    detail = {
        "audio_streams": [{"index": 1, "language": "jpn"}, {"index": 2, "language": "eng"}],
        "subtitle_streams": [{"index": 3, "language": "eng"}],
    }

    def fetch(*args, **kwargs):
        if threading.current_thread() is worker:
            writes_at_fetch.extend(writes)
            entered.set()
            assert release.wait(5)
        return detail

    def set_property(key, value):
        writes.append((key, value))
        props[key] = value
        if key in {"aid", "sid"}:
            for row in tracks:
                if row["type"] == ("audio" if key == "aid" else "sub"):
                    row["selected"] = row["id"] == value

    monkeypatch.setattr(player, "mpv_get", lambda key: props.get(key))
    monkeypatch.setattr(player, "mpv_get_many", lambda keys, **kw: {key: props.get(key) for key in keys})
    monkeypatch.setattr(player, "mpv_set", set_property)
    monkeypatch.setattr(state, "get_settings", lambda: {})
    monkeypatch.setattr(state, "update_settings", lambda *args: None)
    monkeypatch.setattr(jellyfin_service.runtime_config, "set_value", lambda *args: None)
    monkeypatch.setattr(jellyfin_service, "retarget_queue_stream_preferences", lambda: 0)
    monkeypatch.setattr(jellyfin_service, "_capture_switch_position", lambda now: (0, False, None))
    monkeypatch.setattr(jellyfin_service, "emit_progress_hint", lambda: None)
    monkeypatch.setattr(jellyfin_receiver, "get_item_detail", fetch)
    monkeypatch.setattr(
        state,
        "NOW_PLAYING",
        {
            "provider": "jellyfin",
            "jellyfin_item_id": "item1",
            "url": "http://jf/Videos/item1/stream?audioStreamIndex=1&subtitleStreamIndex=-1",
        },
    )
    monkeypatch.setattr(
        playback_service, "update_now_playing", lambda now, **kw: setattr(state, "NOW_PLAYING", now)
    )
    monkeypatch.setattr(state, "persist_session", lambda: True)
    intent = player.claim_playback_intent()

    def run():
        try:
            jellyfin_service.apply_startup_stream_tracks(
                expected_item_id="item1", playback_intent=intent, run_async=False
            )
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert entered.wait(5)
        switch = getattr(jellyfin_service, f"switch_{track}_track")
        requested_index = 2 if track == "audio" else 3
        result = switch(requested_index, server_status={})
        assert result[f"current_{track}_stream_index"] == requested_index
        writes_after_switch = list(writes)
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert errors == []
    assert writes == writes_after_switch  # Metadata completion must never select tracks again.
    assert state.NOW_PLAYING[f"jellyfin_{track}_stream_index"] == str(requested_index)
    assert ("aid", 1) in writes_at_fetch
    assert ("sid", "no") in writes_at_fetch


def test_register_backoff_sec_clamps_exponent_for_long_outage(monkeypatch) -> None:
    monkeypatch.setenv("RELAYTV_JELLYFIN_REGISTER_RETRY_BASE_SEC", "3")
    monkeypatch.setenv("RELAYTV_JELLYFIN_REGISTER_RETRY_MAX_SEC", "60")

    assert jellyfin_receiver._register_backoff_sec(1) == 3.0
    assert jellyfin_receiver._register_backoff_sec(2) == 6.0
    assert jellyfin_receiver._register_backoff_sec(6) == 60.0
    assert jellyfin_receiver._register_backoff_sec(1025) == 60.0
    assert jellyfin_receiver._register_backoff_sec(2000) == 60.0


@pytest.mark.parametrize("operation", ["detail", "playback"])
def test_fallback_uses_original_catalog_generation(monkeypatch, operation):
    receiver = jellyfin_receiver
    monkeypatch.setitem(receiver._STATUS, "server_url", "http://media.example")
    monkeypatch.setattr(receiver, "_CONFIG_GENERATION", 12)
    monkeypatch.setattr(receiver, "_catalog_cache_get", lambda key: None)
    monkeypatch.setattr(receiver, "_catalog_cache_set", lambda *a, **kw: None)
    monkeypatch.setattr(receiver, "_mark_catalog_error", lambda *_: None)
    monkeypatch.setattr(receiver, "build_playback_device_profile", lambda **kw: {})
    generations = []

    def attempt(req, *, generation, **kwargs):
        generations.append(generation)
        if len(generations) == 1:
            receiver._advance_config_generation()
        raise TimeoutError("simulated upstream timeout")

    monkeypatch.setattr(receiver, "_open_http", attempt)
    if operation == "detail":
        receiver.get_item_detail("film", user_id_override="viewer", refresh=True)
    else:
        receiver.resolve_playback_url("film", user_id_override="viewer")
    assert generations == [12, 12]


def test_smart_item_from_url_uses_preselected_stream_without_reselecting(monkeypatch) -> None:
    select_calls: list[dict] = []

    def fail_if_called(**kwargs):
        select_calls.append(kwargs)
        raise AssertionError("select_playback_url must not be called twice when preselected_stream is supplied")

    monkeypatch.setattr(
        jellyfin_receiver,
        "status",
        lambda: {"server_url": "http://jf.test", "enabled": True},
    )
    monkeypatch.setattr(jellyfin_service, "select_playback_url", fail_if_called)
    monkeypatch.setattr(jellyfin_receiver, "get_item_metadata", lambda *a, **kw: {"title": "Coraline"})
    monkeypatch.setattr(jellyfin_service, "_get_item_detail_for_source", lambda *a, **kw: {})

    preselected = {
        "url": "http://jf.test/Videos/item1/master.m3u8?PlaySessionId=ps-abc&DeviceId=dev-client&MaxHeight=1080",
        "mode": "transcode",
        "reason": "exceeds_display_cap",
        "media_source_id": "src-1",
        "play_session_id": "ps-abc",
        "device_id": "dev-client",
    }
    item = jellyfin_service.smart_item_from_url(
        preselected["url"],
        preselected_stream=preselected,
    )
    assert select_calls == []
    assert item["jellyfin_play_session_id"] == "ps-abc"
    assert item["jellyfin_transcode_device_id"] == "dev-client"
    assert item["jellyfin_stream_mode"] == "transcode"


def test_emit_stopped_payload_deletes_active_encodings(monkeypatch) -> None:
    deleted: list[tuple[str, str]] = []
    done = threading.Event()

    monkeypatch.setattr(jellyfin_receiver, "send_progress_payload_once", lambda payload: {"ok": True})
    monkeypatch.setattr(
        jellyfin_receiver, "send_playback_stopped_once", lambda payload: {"ok": True}
    )

    def fake_delete(play_session_id: str, *, device_id: str = ""):
        deleted.append((play_session_id, device_id))
        done.set()
        return {"ok": True}

    monkeypatch.setattr(jellyfin_receiver, "delete_active_encodings", fake_delete)
    monkeypatch.setattr(jellyfin_service, "sync_user_watch_stopped", lambda *a, **kw: None)

    now = {
        "provider": "jellyfin",
        "jellyfin_item_id": "item-1",
        "jellyfin_play_session_id": "ps-xyz",
        "jellyfin_transcode_device_id": "relaytv-123-client",
        "url": "http://jf.test/Videos/item-1/master.m3u8?PlaySessionId=ps-xyz&DeviceId=relaytv-123-client",
    }
    jellyfin_service.emit_stopped_payload(
        {"ItemId": "item-1", "PlaySessionId": "ps-xyz"},
        now=now,
    )
    assert done.wait(5)
    assert deleted == [("ps-xyz", "relaytv-123-client")]


def test_receiver_delete_active_encodings_sends_delete_request(monkeypatch) -> None:
    seen: list[tuple[str, str, dict[str, str]]] = []

    ctx = jellyfin_receiver._RequestContext(
        generation=7,
        enabled=True,
        running=True,
        server_url="http://jf.test",
        device_id="relaytv-dev",
        device_name="Living Room",
        client_name="RelayTV",
        client_version="1.0",
        username="",
        password="",
        auth_mode="shared_api_key",
        control_token="ctrl-tok",
        catalog_token="cat-tok",
        catalog_user_id="user-1",
        authenticated=True,
        connected=True,
        last_register_ok=True,
        register_retry_failures=0,
        next_register_retry_ts=0.0,
        last_detect_ok=True,
        last_detect_ts=0.0,
    )
    monkeypatch.setattr(jellyfin_receiver, "_request_context", lambda: ctx)

    class _DummyResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_open(req, **kwargs):
        seen.append((req.get_method(), req.full_url, dict(req.header_items())))
        return _DummyResp()

    monkeypatch.setattr(jellyfin_receiver, "_open_http", fake_open)

    res = jellyfin_receiver.delete_active_encodings("ps-99", device_id="relaytv-dev-client")
    assert res == {"ok": True, "device_id": "relaytv-dev-client", "play_session_id": "ps-99"}
    assert len(seen) == 1
    method, url, headers = seen[0]
    assert method == "DELETE"
    assert "/Videos/ActiveEncodings?" in url
    assert "deviceId=relaytv-dev-client" in url
    assert "playSessionId=ps-99" in url
    auth_hdr = headers.get("Authorization") or headers.get("authorization") or ""
    assert "cat-tok" in auth_hdr
    assert "relaytv-dev-client" in auth_hdr

    # Generation mismatch aborts teardown without sending an HTTP request.
    seen.clear()
    mismatch = jellyfin_receiver.delete_active_encodings(
        "ps-99", device_id="relaytv-dev-client", expected_generation=6
    )
    assert mismatch == {"ok": False, "reason": "config_changed"}
    assert seen == []

    # Malformed timeout env falls back cleanly via env_float instead of failing.
    monkeypatch.setenv("RELAYTV_JELLYFIN_STOPPED_TIMEOUT_SEC", "not-a-number")
    res_bad_timeout = jellyfin_receiver.delete_active_encodings(
        "ps-100", device_id="relaytv-dev-client", expected_generation=7
    )
    assert res_bad_timeout["ok"] is True
    assert len(seen) == 1


@pytest.mark.parametrize("endpoint", ["/stop", "/close"])
def test_stop_and_close_routes_target_outgoing_jellyfin_session_not_replacement(
    monkeypatch, endpoint: str
) -> None:
    from fastapi.testclient import TestClient
    from relaytv_app.main import create_app

    session_a = {
        "provider": "jellyfin",
        "jellyfin_item_id": "item-A",
        "jellyfin_play_session_id": "session-A",
        "jellyfin_transcode_device_id": "dev-client",
        "url": "http://jf.test/Videos/item-A/master.m3u8?PlaySessionId=session-A&DeviceId=dev-client",
        "title": "Movie A",
    }
    session_b = {
        "provider": "jellyfin",
        "jellyfin_item_id": "item-B",
        "jellyfin_play_session_id": "session-B",
        "jellyfin_transcode_device_id": "dev-client",
        "url": "http://jf.test/Videos/item-B/master.m3u8?PlaySessionId=session-B&DeviceId=dev-client",
        "title": "Movie B",
    }
    deleted: list[tuple[str, str]] = []
    done = threading.Event()

    monkeypatch.setattr(state, "NOW_PLAYING", dict(session_a))
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(jellyfin_receiver, "send_progress_payload_once", lambda payload: {"ok": True})
    monkeypatch.setattr(
        jellyfin_receiver, "send_playback_stopped_once", lambda payload: {"ok": True}
    )

    def fake_delete(psid: str, *, device_id: str = "", expected_generation=None):
        deleted.append((psid, device_id))
        done.set()
        return {"ok": True}

    monkeypatch.setattr(jellyfin_receiver, "delete_active_encodings", fake_delete)
    monkeypatch.setattr(jellyfin_service, "sync_user_watch_stopped", lambda *a, **kw: None)

    orig_stop = playback_service.stop_current
    orig_close = playback_service.close_current

    def stop_then_replace_with_b(*args, **kwargs):
        res = orig_stop(*args, **kwargs)
        # Simulate session-B starting before the route invokes _jellyfin_emit_stopped_hint.
        state.NOW_PLAYING = dict(session_b)
        return res

    def close_then_replace_with_b(*args, **kwargs):
        res = orig_close(*args, **kwargs)
        state.NOW_PLAYING = dict(session_b)
        return res

    monkeypatch.setattr(player, "stop_mpv", lambda *a, **kw: None)
    monkeypatch.setattr(player, "mpv_get", lambda *a, **kw: None)
    monkeypatch.setattr(player, "mpv_get_many", lambda *a, **kw: {})
    monkeypatch.setattr(player, "_drm_qt_enabled", lambda: False)
    monkeypatch.setattr(player, "ensure_qt_shell_idle", lambda *a, **kw: None)
    monkeypatch.setattr(playback_service, "stop_current", stop_then_replace_with_b)
    monkeypatch.setattr(playback_service, "close_current", close_then_replace_with_b)

    client = TestClient(create_app(testing=True))
    resp = client.post(endpoint)
    assert resp.status_code == 200
    assert done.wait(5)
    assert deleted == [("session-A", "dev-client")]


def test_resume_session_reresolves_jellyfin_transcode_with_fresh_session(monkeypatch) -> None:
    captured: list[tuple[object, dict]] = []
    closed_item = {
        "provider": "jellyfin",
        "title": "Coraline",
        "jellyfin_item_id": "item-coraline",
        "jellyfin_media_source_id": "src-coraline",
        "jellyfin_stream_mode": "transcode",
        "jellyfin_play_session_id": "dead-session-1",
        "jellyfin_transcode_device_id": "dev-client",
        "jellyfin_audio_stream_index": "2",
        "jellyfin_subtitle_stream_index": "5",
        "url": "http://jf.test/Videos/item-coraline/master.m3u8?PlaySessionId=dead-session-1",
        "stream": "http://jf.test/Videos/item-coraline/master.m3u8?PlaySessionId=dead-session-1",
        "resume_pos": 123.5,
    }
    monkeypatch.setattr(state, "NOW_PLAYING", dict(closed_item))
    monkeypatch.setattr(state, "SESSION_STATE", "closed")
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(
        playback_service,
        "play_now",
        lambda item, **kwargs: (captured.append((dict(item), dict(kwargs))), dict(item))[1],
    )

    playback_service.resume_session()

    assert len(captured) == 1
    resumed_item, kwargs = captured[0]
    assert kwargs["use_resolver"] is False
    assert kwargs["start_pos"] == 123.5
    assert resumed_item["url"].startswith("https://jellyfin.invalid/")
    assert "dead-session-1" not in resumed_item["url"]
    assert "stream" not in resumed_item
    assert "jellyfin_play_session_id" not in resumed_item
    assert "jellyfin_transcode_device_id" not in resumed_item
    assert resumed_item["jellyfin_item_id"] == "item-coraline"
    assert resumed_item["jellyfin_media_source_id"] == "src-coraline"
    assert resumed_item["jellyfin_audio_stream_index"] == "2"
    assert resumed_item["jellyfin_subtitle_stream_index"] == "5"


def test_handle_command_play_calls_select_playback_url_once_and_prefers_encoding_psid(
    monkeypatch,
) -> None:
    select_calls = 0

    def fake_select(**kwargs):
        nonlocal select_calls
        select_calls += 1
        return {
            "url": "http://jf.test/Videos/item-1/master.m3u8?PlaySessionId=encoding-psid-99&DeviceId=relaytv-client",
            "mode": "transcode",
            "reason": "exceeds_display_cap",
            "media_source_id": "src-1",
            "play_session_id": "encoding-psid-99",
            "device_id": "relaytv-client",
        }

    monkeypatch.setattr(
        jellyfin_receiver,
        "status",
        lambda: {"server_url": "http://jf.test", "enabled": True, "control_token": "tok"},
    )
    monkeypatch.setattr(jellyfin_service, "select_playback_url", fake_select)
    monkeypatch.setattr(jellyfin_service, "_get_item_detail_for_source", lambda *a, **kw: {})
    monkeypatch.setattr(jellyfin_receiver, "get_item_metadata", lambda *a, **kw: {"title": "Film"})
    monkeypatch.setattr(jellyfin_service, "should_suppress_duplicate_play", lambda *a, **kw: False)
    monkeypatch.setattr(jellyfin_service, "emit_playback_start_hint", lambda *a, **kw: None)
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(
        playback_service,
        "play_now",
        lambda item, **kw: dict(item) if isinstance(item, dict) else {"url": str(item)},
    )
    monkeypatch.setattr(
        playback_service, "update_now_playing", lambda now: setattr(state, "NOW_PLAYING", dict(now))
    )

    from types import SimpleNamespace

    req = SimpleNamespace(
        action="play",
        url=None,
        start_pos=None,
        payload={
            "ItemIds": ["item-1"],
            "PlayCommand": "PlayNow",
            "PlaySessionId": "controller-psid-wrong",
        },
        use_ytdlp=False,
    )
    res = jellyfin_service.handle_command(
        req,
        controls={},
        ui={
            "jellyfin_event": lambda *a, **kw: None,
            "queue_event": lambda *a, **kw: None,
            "overlay_toast": lambda *a, **kw: None,
        },
    )
    assert res["ok"] is True
    assert select_calls == 1
    assert state.NOW_PLAYING["jellyfin_play_session_id"] == "encoding-psid-99"
    assert state.NOW_PLAYING["jellyfin_transcode_device_id"] == "relaytv-client"


def test_custom_jellyfin_stopped_event_deletes_active_encodings_and_preserves_state(
    monkeypatch,
) -> None:
    from relaytv_app.integrations import browse_service

    posted: list[str] = []
    deleted: list[str] = []
    server = {"id": "custom_jf_1", "type": "jellyfin", "enabled": True, "url": "http://custom.jf"}

    monkeypatch.setattr(browse_service, "_find_server_by_id", lambda sid: server if sid == "custom_jf_1" else None)
    monkeypatch.setattr(
        browse_service,
        "_call_custom_jf_with_reauth",
        lambda srv, fn: (fn("http://custom.jf", "tok-c", "uid-c"), "http://custom.jf", "tok-c", "uid-c"),
    )
    monkeypatch.setattr(
        browse_service,
        "_custom_jf_post_json",
        lambda url, body, **kw: posted.append(url) or {},
    )
    monkeypatch.setattr(
        browse_service,
        "_custom_jf_delete",
        lambda url, **kw: deleted.append(url),
    )

    outgoing = {
        "provider": "jellyfin",
        "browse_server_id": "custom_jf_1",
        "jellyfin_item_id": "custom-item-A",
        "jellyfin_play_session_id": "custom-psid-A",
        "jellyfin_transcode_device_id": "custom-dev",
        "url": "http://custom.jf/Videos/custom-item-A/master.m3u8?PlaySessionId=custom-psid-A&DeviceId=custom-dev",
    }
    incoming = {
        "provider": "jellyfin",
        "browse_server_id": "custom_jf_1",
        "jellyfin_item_id": "custom-item-B",
        "jellyfin_play_session_id": "custom-psid-B",
        "url": "http://custom.jf/Videos/custom-item-B/master.m3u8?PlaySessionId=custom-psid-B",
    }
    monkeypatch.setattr(state, "NOW_PLAYING", dict(incoming))

    # _emit_jellyfin_stopped_from_now must NOT overwrite state.NOW_PLAYING (item B)
    # with outgoing snapshot A.
    done = threading.Event()
    orig_report = browse_service.report_custom_jellyfin_playback_event

    def wrapped_report(now, event, payload):
        try:
            return orig_report(now, event, payload)
        finally:
            done.set()

    monkeypatch.setattr(browse_service, "report_custom_jellyfin_playback_event", wrapped_report)
    player._emit_jellyfin_stopped_from_now(outgoing)
    assert done.wait(5)
    assert state.NOW_PLAYING["jellyfin_item_id"] == "custom-item-B"
    assert posted == ["http://custom.jf/Sessions/Playing/Stopped"]
    assert len(deleted) == 1
    assert "/Videos/ActiveEncodings?" in deleted[0]
    assert "deviceId=custom-dev" in deleted[0]
    assert "playSessionId=custom-psid-A" in deleted[0]

    # Even if the custom-server stopped POST fails, DELETE /Videos/ActiveEncodings still executes.
    deleted.clear()
    monkeypatch.setattr(
        browse_service,
        "_custom_jf_post_json",
        lambda url, body, **kw: (_ for _ in ()).throw(RuntimeError("stopped post failed")),
    )
    ok = browse_service.report_custom_jellyfin_playback_event(
        outgoing, "stopped", {"ItemId": "custom-item-A", "PlaySessionId": "custom-psid-A"}
    )
    assert ok is True
    assert len(deleted) == 1
    assert "playSessionId=custom-psid-A" in deleted[0]


def test_delayed_jellyfin_stop_does_not_suppress_replacement_start_report(monkeypatch) -> None:
    jellyfin_service._reset_user_watch_sync_state()
    events: list[str] = []
    start_b_done = threading.Event()
    stop_a_done = threading.Event()

    stop_a_intent = player.retire_playback_intents("stop_a")
    play_b_intent = player.claim_playback_intent()
    assert stop_a_intent < play_b_intent

    now_b = {
        "provider": "jellyfin",
        "jellyfin_item_id": "item-B",
        "jellyfin_play_session_id": "session-B",
        "url": "http://jf.test/Videos/item-B/master.m3u8?PlaySessionId=session-B",
    }
    now_a = {
        "provider": "jellyfin",
        "jellyfin_item_id": "item-A",
        "jellyfin_play_session_id": "session-A",
        "jellyfin_transcode_device_id": "dev-client",
        "url": "http://jf.test/Videos/item-A/master.m3u8?PlaySessionId=session-A&DeviceId=dev-client",
    }
    monkeypatch.setattr(state, "NOW_PLAYING", dict(now_b))
    monkeypatch.setattr(
        jellyfin_service,
        "progress_snapshot",
        lambda *a, **kw: {"ItemId": "item-B", "PlaySessionId": "session-B"},
    )

    def fake_start(payload):
        events.append(f"start:{payload.get('ItemId')}")
        start_b_done.set()
        return {"ok": True}

    def fake_progress(payload):
        events.append(f"progress:{payload.get('ItemId')}")
        return {"ok": True}

    def fake_stopped(payload):
        events.append(f"stopped:{payload.get('ItemId')}")
        return {"ok": True}

    def fake_delete(psid, *, device_id="", expected_generation=None):
        events.append(f"delete:{psid}")
        stop_a_done.set()
        return {"ok": True}

    monkeypatch.setattr(jellyfin_receiver, "send_playback_start_once", fake_start)
    monkeypatch.setattr(jellyfin_receiver, "send_progress_payload_once", fake_progress)
    monkeypatch.setattr(jellyfin_receiver, "send_playback_stopped_once", fake_stopped)
    monkeypatch.setattr(jellyfin_receiver, "delete_active_encodings", fake_delete)
    monkeypatch.setattr(jellyfin_service, "sync_user_watch_stopped", lambda *a, **kw: None)
    monkeypatch.setattr(jellyfin_service, "sync_user_watch_progress", lambda *a, **kw: None)

    # Queue start B first, then delayed historical stop A with stop_a_intent < play_b_intent.
    jellyfin_service.emit_playback_start_hint()
    jellyfin_service.emit_stopped_payload(
        {"ItemId": "item-A", "PlaySessionId": "session-A"},
        now=now_a,
        playback_intent=stop_a_intent,
    )
    assert start_b_done.wait(5), f"start B was suppressed by delayed stop A: {events}"
    assert stop_a_done.wait(5), f"delete A did not run: {events}"
    assert "start:item-B" in events
    assert "delete:session-A" in events
    assert "delete:session-B" not in events


def test_mark_jellyfin_stopped_emitted_atomic_under_session_lock(monkeypatch) -> None:
    item_a = {
        "history_id": "h-a",
        "started": 100.0,
        "provider": "jellyfin",
        "jellyfin_item_id": "item-A",
        "jellyfin_play_session_id": "ps-A",
        "url": "http://jf.test/Videos/item-A/stream",
    }
    item_b = {
        "history_id": "h-b",
        "started": 200.0,
        "provider": "jellyfin",
        "jellyfin_item_id": "item-B",
        "jellyfin_play_session_id": "ps-B",
        "url": "http://jf.test/Videos/item-B/stream",
    }
    monkeypatch.setattr(state, "NOW_PLAYING", dict(item_a))
    monkeypatch.setattr(state, "persist_session", lambda: None)

    # Real contention test: hold SESSION_LOCK while NOW_PLAYING is still item_a,
    # start a competing marker thread, verify it blocks on SESSION_LOCK, swap to
    # item_b before releasing, and confirm item_b is NOT reverted or marked.
    marker_results: list[bool] = []
    marker_done = threading.Event()

    def _run_marker() -> None:
        marker_results.append(playback_service.mark_jellyfin_stopped_emitted_if_current(item_a))
        marker_done.set()

    with state.SESSION_LOCK:
        worker = threading.Thread(target=_run_marker, daemon=True)
        worker.start()
        assert not marker_done.wait(0.1), "marker bypassed state.SESSION_LOCK"
        state.NOW_PLAYING = dict(item_b)
    assert marker_done.wait(5)
    worker.join(5)
    assert marker_results == [False]
    assert state.NOW_PLAYING["jellyfin_item_id"] == "item-B"
    assert "jellyfin_stopped_emitted" not in state.NOW_PLAYING

    # When current item still matches, marking succeeds cleanly.
    monkeypatch.setattr(state, "NOW_PLAYING", dict(item_a))
    assert playback_service.mark_jellyfin_stopped_emitted_if_current(item_a) is True
    assert state.NOW_PLAYING["jellyfin_stopped_emitted"] is True


def test_handle_command_playnow_replacing_active_jellyfin_does_not_deadlock(monkeypatch) -> None:
    from types import SimpleNamespace

    jellyfin_service._reset_user_watch_sync_state()
    events: list[str] = []
    deleted_event = threading.Event()
    started_event = threading.Event()

    active_a = {
        "provider": "jellyfin",
        "jellyfin_item_id": "item-A",
        "jellyfin_play_session_id": "ps-A",
        "jellyfin_transcode_device_id": "dev-client",
        "url": "http://jf.test/Videos/item-A/master.m3u8?PlaySessionId=ps-A&DeviceId=dev-client",
        "title": "Movie A",
    }
    monkeypatch.setattr(state, "NOW_PLAYING", dict(active_a))
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(
        jellyfin_receiver,
        "status",
        lambda: {"server_url": "http://jf.test", "enabled": True, "control_token": "tok"},
    )
    monkeypatch.setattr(
        jellyfin_service,
        "select_playback_url",
        lambda **kw: {
            "url": "http://jf.test/Videos/item-B/master.m3u8?PlaySessionId=ps-B&DeviceId=dev-client",
            "mode": "transcode",
            "reason": "exceeds_display_cap",
            "media_source_id": "src-B",
            "play_session_id": "ps-B",
            "device_id": "dev-client",
        },
    )
    monkeypatch.setattr(jellyfin_service, "_get_item_detail_for_source", lambda *a, **kw: {})
    monkeypatch.setattr(jellyfin_receiver, "get_item_metadata", lambda *a, **kw: {"title": "Movie B"})
    monkeypatch.setattr(jellyfin_service, "should_suppress_duplicate_play", lambda *a, **kw: False)
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(player, "mpv_get", lambda *a, **kw: 42.0)
    monkeypatch.setattr(
        playback_service,
        "play_now",
        lambda item, **kw: dict(item) if isinstance(item, dict) else {"url": str(item)},
    )
    monkeypatch.setattr(
        playback_service, "update_now_playing", lambda now: setattr(state, "NOW_PLAYING", dict(now))
    )
    monkeypatch.setattr(
        jellyfin_service,
        "progress_snapshot",
        lambda *a, **kw: {"ItemId": "item-B", "PlaySessionId": "ps-B"},
    )
    monkeypatch.setattr(jellyfin_receiver, "send_progress_payload_once", lambda p: {"ok": True})
    monkeypatch.setattr(jellyfin_receiver, "send_playback_stopped_once", lambda p: {"ok": True})
    monkeypatch.setattr(
        jellyfin_receiver,
        "delete_active_encodings",
        lambda psid, **kw: (events.append(f"delete:{psid}"), deleted_event.set(), {"ok": True})[2],
    )
    monkeypatch.setattr(
        jellyfin_receiver,
        "send_playback_start_once",
        lambda p: (events.append(f"start:{p.get('ItemId')}"), started_event.set(), {"ok": True})[2],
    )
    monkeypatch.setattr(jellyfin_service, "sync_user_watch_stopped", lambda *a, **kw: None)
    monkeypatch.setattr(jellyfin_service, "sync_user_watch_progress", lambda *a, **kw: None)

    req = SimpleNamespace(
        action="play",
        url=None,
        start_pos=None,
        payload={"ItemIds": ["item-B"], "PlayCommand": "PlayNow"},
        use_ytdlp=False,
    )
    result_box: list[dict] = []
    err_box: list[BaseException] = []

    def _run_cmd() -> None:
        try:
            result_box.append(
                jellyfin_service.handle_command(
                    req,
                    controls={},
                    ui={
                        "jellyfin_event": lambda *a, **kw: None,
                        "queue_event": lambda *a, **kw: None,
                        "overlay_toast": lambda *a, **kw: None,
                    },
                )
            )
        except BaseException as exc:
            err_box.append(exc)

    worker = threading.Thread(target=_run_cmd, daemon=True)
    worker.start()
    worker.join(3.0)
    assert not worker.is_alive(), "PlayNow cross-item replacement deadlocked on _INTENT_LOCK"
    assert err_box == []
    assert result_box and result_box[0]["ok"] is True
    assert deleted_event.wait(5)
    assert started_event.wait(5)
    assert "delete:ps-A" in events
    assert "start:item-B" in events


def test_player_tears_down_custom_jellyfin_when_replaced_by_primary_jellyfin_play(
    monkeypatch,
) -> None:
    emitted: list[dict] = []
    outgoing_custom = {
        "provider": "jellyfin",
        "browse_server_id": "custom_jf_1",
        "jellyfin_item_id": "custom-A",
        "jellyfin_play_session_id": "ps-custom-A",
        "url": "http://custom.jf/Videos/custom-A/master.m3u8?PlaySessionId=ps-custom-A",
        "title": "Custom A",
    }
    incoming_primary = {
        "provider": "jellyfin",
        "jellyfin_item_id": "primary-B",
        "jellyfin_play_session_id": "ps-primary-B",
        "url": "http://jf.test/Videos/primary-B/master.m3u8?PlaySessionId=ps-primary-B",
        "title": "Primary B",
    }
    monkeypatch.setattr(state, "NOW_PLAYING", dict(outgoing_custom))
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(player, "_drm_qt_enabled", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(player, "_load_stream_in_existing_mpv", lambda *a, **kw: True)
    monkeypatch.setattr(player, "update_history_progress", lambda *a, **kw: None)
    monkeypatch.setattr(player, "_add_history_entry", lambda *a, **kw: None)
    monkeypatch.setattr(player, "_arm_playback_start_watchdog", lambda *a, **kw: None)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda *a, **kw: None)
    monkeypatch.setattr(player, "note_playback_started", lambda *a, **kw: None)
    monkeypatch.setattr(player, "_mark_playback_transition", lambda *a, **kw: None)
    monkeypatch.setattr(state, "update_session", lambda *a, **kw: None)
    monkeypatch.setattr(state, "persist_session", lambda *a, **kw: None)
    monkeypatch.setattr(jellyfin_service, "apply_startup_stream_tracks", lambda *a, **kw: None)
    monkeypatch.setattr(
        player,
        "_emit_jellyfin_stopped_from_now",
        lambda now: emitted.append(dict(now)),
    )

    player.play_item(
        incoming_primary, use_resolver=False, cec=False, clear_queue=True, mode="jellyfin_play"
    )
    assert len(emitted) == 1
    assert emitted[0]["jellyfin_item_id"] == "custom-A"
    assert emitted[0]["jellyfin_play_session_id"] == "ps-custom-A"


def _stub_playback_runtime(monkeypatch, tmp_path):
    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(state, "QUEUE", state._RevisionedQueue())
    for key in (
        "SESSION_POSITION", "SESSION_PAUSE_REASON", "SESSION_CONTROL_REVISION",
        "SESSION_PAUSE_REVISION", "AUTO_NEXT_SUPPRESS_UNTIL",
    ):
        monkeypatch.setattr(state, key, getattr(state, key))
    for key in ("_PLAYBACK_LOAD_STARTED_INTENT", "_PLAYBACK_PUBLISHED_INTENT"):
        monkeypatch.setattr(player, key, None)
    monkeypatch.setattr(player, "_drm_qt_enabled", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(player, "mpv_get", lambda *a, **kw: 42.0)
    monkeypatch.setattr(player, "mpv_get_many", lambda *a, **kw: {"time-pos": 42.0})
    loads = []

    def load(url, **kw):
        loads.append((url, kw.get("start_pos")))
        return True

    monkeypatch.setattr(player, "_load_stream_in_existing_mpv", load)
    for name in (
        "_add_history_entry", "update_history_progress", "_arm_playback_start_watchdog",
        "_prime_mpv_up_next_from_queue", "prefetch_now_playing_metadata", "mpv_set",
        "_mark_playback_transition", "note_playback_started",
    ):
        monkeypatch.setattr(player, name, lambda *a, **kw: None)
    return loads


def test_interrupted_jellyfin_discards_session_found_only_in_stream(monkeypatch, tmp_path):
    _stub_playback_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(state, "NOW_PLAYING", {
        "provider": "jellyfin",
        "jellyfin_item_id": "A",
        "url": "http://jf.test/Videos/A/stream",
        "stream": "http://jf.test/Videos/A/master.m3u8?PlaySessionId=old",
    })

    item = playback_service.preserve_current_to_queue_front(capture_only=True)

    assert item["url"] == "https://jellyfin.invalid/item/A"
    assert "_resolved_stream" not in item


@pytest.mark.parametrize("interrupt", ["temporary", "queue"])
@pytest.mark.parametrize("server_id", ["jf_primary", "custom"])
def test_interrupted_jellyfin_renews_encoding(monkeypatch, tmp_path, interrupt, server_id):
    from relaytv_app.integrations import browse_service

    loads = _stub_playback_runtime(monkeypatch, tmp_path)
    old = "http://jf.test/Videos/A/master.m3u8?PlaySessionId=old"
    new = old.replace("=old", "=new")
    active = {
        "url": old, "stream": old, "input": old, "provider": "jellyfin", "title": "A",
        "jellyfin_item_id": "A", "jellyfin_media_source_id": "src",
        "jellyfin_play_session_id": "old", "jellyfin_stream_mode": "transcode",
        "jellyfin_audio_stream_index": "1", "jellyfin_subtitle_stream_index": "2",
        "browse_server_id": server_id,
    }
    monkeypatch.setattr(state, "NOW_PLAYING", active)
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    stopped = []
    monkeypatch.setattr(player, "_emit_jellyfin_stopped_from_now", lambda now: stopped.append(now))
    monkeypatch.setattr(jellyfin_service, "apply_startup_stream_tracks", lambda **kw: None)

    def resolve(item, **kwargs):
        assert "old" not in repr(item)
        assert item["jellyfin_media_source_id"] == "src"
        assert item["jellyfin_audio_stream_index"] == "1"
        assert item["jellyfin_subtitle_stream_index"] == "2"
        return dict(item, url=new, jellyfin_play_session_id="new")

    service = jellyfin_service if server_id == "jf_primary" else browse_service
    monkeypatch.setattr(service, "resolve_playback_item", resolve)
    if interrupt == "temporary":
        snapshot = playback_service.capture_current_playback_state()
    else:
        preserved = playback_service.preserve_current_to_queue_front(capture_only=True)
        state.QUEUE.append(preserved)
    playback_service.play_now(
        {"url": "https://example.test/clip.mp4", "title": "Clip"},
        use_resolver=False, cec=False, clear_queue=False, mode="play_temporary",
    )
    assert stopped[0]["jellyfin_play_session_id"] == "old"
    if interrupt == "temporary":
        assert playback_service.restore_playback_state(snapshot)
    else:
        player.advance_queue_playback(mode="next")
    assert loads[-1] == (new, 42.0)
    assert state.NOW_PLAYING["jellyfin_play_session_id"] == "new"


def test_superseded_playnow_after_publish_still_cleans_up_outgoing_encoding(
    monkeypatch, tmp_path
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    jellyfin_service._reset_user_watch_sync_state()
    events: list[str] = []
    deleted_a = threading.Event()

    active_a = {
        "provider": "jellyfin",
        "jellyfin_item_id": "item-A",
        "jellyfin_play_session_id": "ps-A",
        "jellyfin_transcode_device_id": "dev-client",
        "url": "http://jf.test/Videos/item-A/master.m3u8?PlaySessionId=ps-A&DeviceId=dev-client",
        "title": "Movie A",
    }
    monkeypatch.setattr(state, "NOW_PLAYING", dict(active_a))
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(
        jellyfin_receiver,
        "status",
        lambda: {"server_url": "http://jf.test", "enabled": True, "control_token": "tok"},
    )
    monkeypatch.setattr(
        jellyfin_service,
        "select_playback_url",
        lambda **kw: {
            "url": "http://jf.test/Videos/item-B/master.m3u8?PlaySessionId=ps-B&DeviceId=dev-client",
            "mode": "transcode",
            "reason": "exceeds_display_cap",
            "media_source_id": "src-B",
            "play_session_id": "ps-B",
            "device_id": "dev-client",
        },
    )
    monkeypatch.setattr(jellyfin_service, "_get_item_detail_for_source", lambda *a, **kw: {})
    monkeypatch.setattr(jellyfin_receiver, "get_item_metadata", lambda *a, **kw: {"title": "Movie B"})
    monkeypatch.setattr(jellyfin_service, "should_suppress_duplicate_play", lambda *a, **kw: False)
    _stub_playback_runtime(monkeypatch, tmp_path)
    published = threading.Event()
    release = threading.Event()

    def blocked_after_publish(**kwargs):
        published.set()
        assert release.wait(5)

    monkeypatch.setattr(jellyfin_service, "apply_startup_stream_tracks", blocked_after_publish)
    monkeypatch.setattr(jellyfin_receiver, "send_progress_payload_once", lambda p: {"ok": True})
    monkeypatch.setattr(
        jellyfin_receiver,
        "send_playback_stopped_once",
        lambda p: events.append(f"stopped:{p.get('ItemId')}") or {"ok": True},
    )
    monkeypatch.setattr(
        jellyfin_receiver,
        "delete_active_encodings",
        lambda psid, **kw: (events.append(f"delete:{psid}"), deleted_a.set(), {"ok": True})[2],
    )
    monkeypatch.setattr(
        jellyfin_receiver,
        "send_playback_start_once",
        lambda p: events.append(f"start:{p.get('ItemId')}") or {"ok": True},
    )
    monkeypatch.setattr(jellyfin_service, "sync_user_watch_stopped", lambda *a, **kw: None)

    req = SimpleNamespace(
        action="play",
        url=None,
        start_pos=None,
        payload={"ItemIds": ["item-B"], "PlayCommand": "PlayNow"},
        use_ytdlp=False,
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(jellyfin_service.handle_command, req, controls={}, ui=_noop_ui())
        try:
            assert published.wait(5)
            assert state.NOW_PLAYING["jellyfin_item_id"] == "item-B"
            player.retire_playback_intents("stop_before_announce")
        finally:
            release.set()
        res = result.result(timeout=5)
    assert res["superseded"] is True
    assert deleted_a.wait(5), f"outgoing encoding A was orphaned when B was superseded: {events}"
    assert "stopped:item-A" in events
    assert "delete:ps-A" in events
    assert "start:item-B" not in events


def test_jellyfin_receiver_start_launches_worker_after_config_generation_settles(
    monkeypatch,
) -> None:
    worker_gens: list[int] = []
    saved_status = dict(jellyfin_receiver._STATUS)
    monkeypatch.setenv("RELAYTV_JELLYFIN_ENABLED", "1")
    monkeypatch.setenv("RELAYTV_JELLYFIN_SERVER_URL", "http://jf.test")
    monkeypatch.setenv("RELAYTV_JELLYFIN_AUTO_REGISTER", "0")
    jellyfin_receiver.runtime_config.refresh_from_env()
    monkeypatch.setattr(
        jellyfin_receiver,
        "_start_worker",
        lambda: worker_gens.append(jellyfin_receiver.config_generation()),
    )
    try:
        jellyfin_receiver.start()
        gen_after_start = jellyfin_receiver.config_generation()
        assert worker_gens == [gen_after_start]
    finally:
        with jellyfin_receiver._LOCK:
            jellyfin_receiver._STATUS.clear()
            jellyfin_receiver._STATUS.update(saved_status)


def test_startup_session_restore_waits_for_jellyfin_auth_before_resuming(monkeypatch) -> None:
    import time

    jf_now = {
        "provider": "jellyfin",
        "jellyfin_item_id": "22208168ad1d98dc3b9d42fc62122cfe",
        "url": "https://jellyfin.invalid/item/22208168ad1d98dc3b9d42fc62122cfe",
        "title": "Harry Potter",
        "resume_pos": 323.49,
    }
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(state, "NOW_PLAYING", dict(jf_now))
    monkeypatch.setattr(player, "_SESSION_RESTORE_ATTEMPTED", False)
    monkeypatch.setattr(player, "_SESSION_RESTORE_JF_AUTH_WAIT_STARTED", None)

    status_box = {
        "enabled": True,
        "running": True,
        "server_url": "http://jf.test",
        "auth_user_configured": True,
        "authenticated": False,
        "api_key_configured": False,
    }
    monkeypatch.setattr(jellyfin_receiver, "status", lambda: dict(status_box))

    # While Jellyfin user auth is still pending on startup, defer restore.
    assert player._startup_session_restore_waiting_for_jellyfin_auth() is True

    # Mixed credentials (shared API key + client login) still wait while catalog_ready is False.
    status_box["api_key_configured"] = True
    status_box["catalog_ready"] = False
    assert player._startup_session_restore_waiting_for_jellyfin_auth() is True

    # Once catalog_ready becomes True, allow startup restore immediately.
    status_box["authenticated"] = True
    status_box["catalog_ready"] = True
    assert player._startup_session_restore_waiting_for_jellyfin_auth() is False

    # If auth never completes past the bounded timeout, stop waiting.
    status_box["authenticated"] = False
    status_box["catalog_ready"] = False
    monkeypatch.setattr(
        player,
        "_SESSION_RESTORE_JF_AUTH_WAIT_STARTED",
        time.monotonic() - (player._STARTUP_JELLYFIN_AUTH_WAIT_SEC + 1.0),
    )
    assert player._startup_session_restore_waiting_for_jellyfin_auth() is False

    # Non-Jellyfin items never wait for Jellyfin auth.
    monkeypatch.setattr(
        state,
        "NOW_PLAYING",
        {"provider": "plex", "plex_item_id": "plex-1", "url": "https://plex.invalid/item"},
    )
    monkeypatch.setattr(player, "_SESSION_RESTORE_JF_AUTH_WAIT_STARTED", None)
    assert player._startup_session_restore_waiting_for_jellyfin_auth() is False


def test_manual_playback_during_startup_auth_wait_cancels_startup_restore(monkeypatch) -> None:
    persisted_a = {
        "provider": "jellyfin",
        "jellyfin_item_id": "item-persisted-A",
        "url": "https://jellyfin.invalid/item/item-persisted-A",
        "title": "Persisted A",
        "resume_pos": 120.0,
    }
    manual_b = {
        "provider": "plex",
        "plex_item_id": "plex-manual-B",
        "url": "http://127.0.0.1:8787/plex/stream/B",
        "title": "Manual B",
    }
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(state, "NOW_PLAYING", dict(persisted_a))
    monkeypatch.setattr(player, "_SESSION_RESTORE_ATTEMPTED", False)
    monkeypatch.setattr(player, "_SESSION_RESTORE_JF_AUTH_WAIT_STARTED", None)
    monkeypatch.setattr(
        jellyfin_receiver,
        "status",
        lambda: {
            "enabled": True,
            "running": True,
            "server_url": "http://jf.test",
            "auth_user_configured": True,
            "authenticated": False,
            "catalog_ready": False,
        },
    )
    assert player._startup_session_restore_waiting_for_jellyfin_auth() is True

    # User starts manual playback B while persisted item A is waiting for Jellyfin auth.
    monkeypatch.setattr(player, "_drm_qt_enabled", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(player, "_load_stream_in_existing_mpv", lambda *a, **kw: True)
    monkeypatch.setattr(player, "update_history_progress", lambda *a, **kw: None)
    monkeypatch.setattr(player, "_add_history_entry", lambda *a, **kw: None)
    monkeypatch.setattr(player, "_arm_playback_start_watchdog", lambda *a, **kw: None)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda *a, **kw: None)
    monkeypatch.setattr(player, "note_playback_started", lambda *a, **kw: None)
    monkeypatch.setattr(player, "_mark_playback_transition", lambda *a, **kw: None)
    monkeypatch.setattr(state, "update_session", lambda *a, **kw: None)
    monkeypatch.setattr(state, "persist_session", lambda *a, **kw: None)
    from relaytv_app.integrations import plex_service

    monkeypatch.setattr(
        plex_service.catalog_service, "resolve_playback_item", lambda item, start_pos=None: dict(item)
    )
    monkeypatch.setattr(plex_service, "flush_pending_timelines", lambda timeout=5.0: True)

    player.play_item(manual_b, use_resolver=False, cec=False, clear_queue=True, mode="play_now")
    assert player._SESSION_RESTORE_ATTEMPTED is True
    assert player.startup_session_restore_pending() is False


def test_main_starts_jellyfin_receiver_before_autoplay_worker() -> None:
    from pathlib import Path

    src = Path(__file__).resolve().parent.parent / "app" / "relaytv_app" / "main.py"
    text = src.read_text(encoding="utf-8")
    jf_idx = text.index("jellyfin_receiver.start()")
    autoplay_idx = text.index("start_autoplay_worker()")
    assert jf_idx < autoplay_idx


@pytest.mark.parametrize("competing", ["play_b", "stop"])
def test_startup_restore_aborts_when_interleaved_during_metadata_lookup(
    monkeypatch, competing: str
) -> None:
    entered = threading.Event()
    release = threading.Event()
    play_calls: list[dict] = []
    persisted_a = {
        "provider": "jellyfin",
        "jellyfin_item_id": "item-A",
        "url": "https://jellyfin.invalid/item/item-A",
        "title": "Persisted A",
        "resume_pos": 50.0,
    }
    item_b = {
        "provider": "youtube",
        "url": "https://example.test/b.mp4",
        "title": "Manual B",
    }
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(state, "NOW_PLAYING", dict(persisted_a))
    monkeypatch.setattr(state, "persist_session", lambda: None)

    def blocking_hydrate(item):
        entered.set()
        release.wait(5)
        return dict(item, title="Hydrated A")

    monkeypatch.setattr(player, "_hydrate_jellyfin_resume_metadata", blocking_hydrate)
    monkeypatch.setattr(
        player,
        "play_item",
        lambda item, **kw: (play_calls.append(dict(item)), dict(item))[1],
    )

    bound = player.current_playback_intent()
    results: list[bool] = []

    def _run_restore() -> None:
        results.append(player._restore_session_on_startup_if_needed(expected_intent=bound))

    t = threading.Thread(target=_run_restore, daemon=True)
    t.start()
    try:
        assert entered.wait(5)
        if competing == "play_b":
            player.claim_playback_intent()
            state.NOW_PLAYING = dict(item_b)
            state.SESSION_STATE = "playing"
        else:
            player.retire_playback_intents("user_stop")
            state.NOW_PLAYING = None
            state.SESSION_STATE = "idle"
        release.set()
        t.join(5)
        assert not t.is_alive()
    finally:
        release.set()

    assert results == [False]
    assert play_calls == []
    if competing == "play_b":
        assert state.NOW_PLAYING["title"] == "Manual B"
        assert state.SESSION_STATE == "playing"
    else:
        assert state.NOW_PLAYING is None
        assert state.SESSION_STATE == "idle"


@pytest.mark.parametrize("competing", ["play_b", "stop"])
def test_paused_startup_restore_does_not_pause_or_overwrite_when_superseded_during_resolution(
    monkeypatch, competing: str
) -> None:
    entered = threading.Event()
    release = threading.Event()
    mpv_sets: list[tuple[str, object]] = []
    persisted_a = {
        "provider": "youtube",
        "url": "https://www.youtube.com/watch?v=abcdefghijk",
        "title": "Paused A",
        "resume_pos": 80.0,
    }
    item_b = {
        "provider": "youtube",
        "url": "https://www.youtube.com/watch?v=zzzzzzzzzzz",
        "title": "Playing B",
    }
    monkeypatch.setattr(state, "SESSION_STATE", "paused")
    monkeypatch.setattr(state, "NOW_PLAYING", dict(persisted_a))
    monkeypatch.setattr(state, "persist_session", lambda: None)
    monkeypatch.setattr(player, "_hydrate_jellyfin_resume_metadata", lambda x: dict(x))
    monkeypatch.setattr(player, "mpv_set", lambda k, v: mpv_sets.append((k, v)))

    def blocking_resolve(*args, **kwargs):
        entered.set()
        release.wait(5)
        return ("https://example.test/a-resolved.mp4", None)

    monkeypatch.setattr(player, "resolve_streams", blocking_resolve)
    monkeypatch.setattr(player, "_drm_qt_enabled", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)

    bound = player.current_playback_intent()
    results: list[bool] = []

    def _run_restore() -> None:
        results.append(player._restore_session_on_startup_if_needed(expected_intent=bound))

    t = threading.Thread(target=_run_restore, daemon=True)
    t.start()
    try:
        assert entered.wait(5)
        if competing == "play_b":
            player.claim_playback_intent()
            state.NOW_PLAYING = dict(item_b)
            state.SESSION_STATE = "playing"
        else:
            player.retire_playback_intents("user_stop")
            state.NOW_PLAYING = None
            state.SESSION_STATE = "idle"
        release.set()
        t.join(5)
        assert not t.is_alive()
    finally:
        release.set()

    assert results == [False]
    assert ("pause", True) not in mpv_sets
    if competing == "play_b":
        assert state.NOW_PLAYING["title"] == "Playing B"
        assert state.SESSION_STATE == "playing"
    else:
        assert state.NOW_PLAYING is None
        assert state.SESSION_STATE == "idle"


def test_manual_intent_reservation_before_first_autoplay_tick_cancels_startup_restore(
    monkeypatch,
) -> None:
    persisted_a = {
        "provider": "jellyfin",
        "jellyfin_item_id": "item-persisted-A",
        "url": "https://jellyfin.invalid/item/item-persisted-A",
        "title": "Persisted A",
        "resume_pos": 10.0,
    }
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(state, "NOW_PLAYING", dict(persisted_a))
    monkeypatch.setattr(player, "_SESSION_RESTORE_ATTEMPTED", False)
    monkeypatch.setattr(player, "_SESSION_RESTORE_JF_AUTH_WAIT_STARTED", None)

    # A manual playlist reserves an intent BEFORE the autoplay worker's first tick.
    reserved = player.claim_playback_intent()
    assert player._SESSION_RESTORE_ATTEMPTED is True
    assert player.startup_session_restore_pending() is False
    assert player.playback_intent_current(reserved) is True
    assert player._capture_startup_restore_baseline_intent() is None

    # Drive real _autoplay_next_worker handoff race: autoplay passes the outer
    # check while _SESSION_RESTORE_ATTEMPTED is False, then a manual playlist
    # claims B under _INTENT_LOCK before baseline capture runs.
    monkeypatch.setattr(player, "_SESSION_RESTORE_ATTEMPTED", False)
    stop_ev = threading.Event()
    restore_calls: list[object] = []
    tick_entered = threading.Event()
    release_tick = threading.Event()

    def _step_wait(ev, _interval):
        if not tick_entered.is_set():
            tick_entered.set()
            release_tick.wait(5)
            return False
        stop_ev.set()
        return True

    monkeypatch.setattr(player, "_worker_wait", _step_wait)
    monkeypatch.setattr(
        player,
        "_restore_session_on_startup_if_needed",
        lambda **kw: restore_calls.append(kw) or True,
    )
    monkeypatch.setattr(player, "_playback_runtime_idle_or_ended", lambda: False)

    worker = threading.Thread(target=player._autoplay_next_worker, args=(stop_ev,), daemon=True)
    worker.start()
    try:
        assert tick_entered.wait(5)
        with player._INTENT_LOCK:
            release_tick.set()
            # Reserve B while holding _INTENT_LOCK (same atomic transition as claim_playback_intent).
            player._SESSION_RESTORE_ATTEMPTED = True
            player._PLAYBACK_INTENT += 1
            reserved_b = player._PLAYBACK_INTENT
        worker.join(5)
        assert not worker.is_alive()
    finally:
        release_tick.set()
        stop_ev.set()

    assert restore_calls == []
    assert player.playback_intent_current(reserved_b) is True


@pytest.mark.parametrize("bad_pos", ["", "not-a-number", float("nan"), 10**400])
def test_startup_restore_handles_malformed_resume_pos_without_crashing(
    monkeypatch, bad_pos
) -> None:
    seen_start_pos: list[object] = []
    persisted = {
        "provider": "youtube",
        "url": "https://example.test/video.mp4",
        "title": "Malformed Pos",
        "resume_pos": bad_pos,
    }
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(state, "SESSION_POSITION", None)
    monkeypatch.setattr(state, "NOW_PLAYING", dict(persisted))
    monkeypatch.setattr(state, "persist_session", lambda: None)
    monkeypatch.setattr(player, "_hydrate_jellyfin_resume_metadata", lambda x: dict(x))
    monkeypatch.setattr(
        player,
        "play_item",
        lambda item, **kw: (seen_start_pos.append(kw.get("start_pos")), dict(item))[1],
    )

    assert player._restore_session_on_startup_if_needed() is True
    assert seen_start_pos == [None]


@pytest.mark.parametrize("kind", ["audio", "sub"])
def test_track_verification_bypasses_real_poll_cache(monkeypatch, kind):
    tracks = [{"id": 2, "type": kind, "lang": "eng", "selected": False}]
    monkeypatch.setattr(player, "_qt_mpv_sample", lambda props: (None, False))
    monkeypatch.setattr(player, "_mpv_poll_cache_ttl_sec", lambda: 1.0)
    monkeypatch.setattr(player, "_MPV_PROP_CACHE", {})
    monkeypatch.setattr(player, "_MPV_PROP_KEY_TS", {})
    monkeypatch.setattr(player, "_MPV_PROP_CACHE_TS", 0)
    player._mpv_cache_update({"track-list": tracks})
    commands = []
    monkeypatch.setattr(player, "mpv_set", lambda prop, val: commands.append((prop, val)))

    def ipc(payloads, timeout):
        commands.append(payloads)
        return [{"error": "success", "data": [dict(tracks[0], selected=True)]}]

    monkeypatch.setattr(player, "_mpv_ipc_request_many", ipc)
    audio = kind == "audio"
    switch = jellyfin_service.try_set_mpv_audio_track if audio else jellyfin_service.try_set_mpv_subtitle_track
    assert switch(language="eng")
    assert commands[0] == ("aid" if audio else "sid", 2)
    assert commands[-1] == [{"command": ["get_property", "track-list"]}]


def test_transcode_command_reuses_scoped_detail_and_playback_info(monkeypatch):
    import io
    import json

    base = "http://receiver.test"
    uid = "a" * 32
    requests = []
    monkeypatch.setattr(jellyfin_receiver, "_CATALOG_CACHE", {})
    monkeypatch.setattr(jellyfin_receiver, "_catalog_ttl_sec", lambda kind: 0)
    monkeypatch.setattr(jellyfin_receiver, "_STATUS", {"server_url": base, "enabled": True})
    monkeypatch.setattr(jellyfin_receiver, "_preferred_catalog_user_id", lambda: uid)
    monkeypatch.setattr(jellyfin_receiver, "_ACCESS_TOKEN", "test-token")
    monkeypatch.setattr(jellyfin_receiver, "_attach_thumb", lambda item: item)
    monkeypatch.setattr(jellyfin_service, "attach_local_thumbnail", lambda item: item)
    monkeypatch.setattr(jellyfin_service, "emit_playback_start_hint", lambda: None)
    monkeypatch.setattr(jellyfin_service, "should_suppress_duplicate_play", lambda *a: False)
    monkeypatch.setattr(player, "recent_jellyfin_stop_matches", lambda **kw: False)
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(player, "mpv_get", lambda prop: None)
    monkeypatch.setattr(player, "mpv_get_many", lambda *a, **kw: {})
    monkeypatch.setattr(state, "NOW_PLAYING", {})
    monkeypatch.setattr(state, "get_settings", lambda: {
        "jellyfin_playback_mode": "transcode", "audio_lang": "jpn", "sub_lang": "off",
    })
    monkeypatch.setattr(video_profile, "get_profile", lambda: {"max_height": 1080})
    monkeypatch.setattr(playback_service, "play_now", lambda item, **kw: dict(item))
    monkeypatch.setattr(playback_service, "update_now_playing", lambda item: None)

    def open_http(req, **kw):
        requests.append((req.method, req.full_url, req.data))
        if req.method == "GET":
            data = {
                "Id": "film", "Type": "Movie", "Name": "Movie", "ProductionYear": 2000,
                "UserData": {"PlaybackPositionTicks": 120000000},
                "MediaSources": [{"Id": "source", "MediaStreams": [
                    {"Type": "Audio", "Language": "jpn", "Index": 4},
                ]}],
            }
        else:
            data = {"PlaySessionId": "encoding", "MediaSources": [{
                "Id": "source", "TranscodingUrl": "/Videos/film/master.m3u8",
            }]}
        return io.BytesIO(json.dumps(data).encode())

    monkeypatch.setattr(jellyfin_receiver, "_open_http", open_http)
    result = jellyfin_service.handle_command(
        FakeCommandReq(action="play", use_ytdlp=False, payload={"ItemIds": ["film"]}),
        controls={}, ui=_noop_ui(),
    )
    assert [method for method, _, _ in requests] == ["GET", "POST"]
    assert f"/Users/{uid}/Items/film?" in requests[0][1]
    assert "/Items/film/PlaybackInfo?" in requests[1][1]
    body = json.loads(requests[1][2])
    assert body["UserId"] == uid and body["MediaSourceId"] == "source"
    assert (body["AudioStreamIndex"], body["SubtitleStreamIndex"]) == (4, -1)
    now = result["now_playing"]
    assert now["jellyfin_play_session_id"] == "encoding"
    assert (now["title"], now["channel"], now["resume_pos"]) == ("Movie", "Movie · 2000", 12)


@pytest.mark.parametrize("foreign", [False, True])
def test_smart_item_does_not_reuse_detail_for_different_origin_or_item(monkeypatch, foreign):
    base = "http://receiver.test"
    url = ("http://other.test" if foreign else base) + "/Videos/film/stream"
    monkeypatch.setattr(jellyfin_receiver, "status", lambda: {"server_url": base})
    monkeypatch.setattr(jellyfin_receiver, "get_item_metadata", lambda *a, **kw: {"title": "Correct"})
    monkeypatch.setattr(jellyfin_service, "attach_local_thumbnail", lambda item: item)
    item = jellyfin_service.smart_item_from_url(
        url, preselected_stream={"url": url},
        item_detail={"item_id": "film" if foreign else "other", "type": "movie",
                     "title": "Private", "thumbnail": "http://receiver.test/image?api_key=secret"},
    )
    assert item["title"] == ("Jellyfin item film" if foreign else "Correct")
    assert "thumbnail" not in item
