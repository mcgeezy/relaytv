# SPDX-License-Identifier: GPL-3.0-only
"""Player lifecycle, play_item, restart_current, session_tracker, /status fast snapshots, close/resume, and clear_now_playing."""

import json
import pytest
from fastapi.testclient import TestClient
from relaytv_app.main import create_app
from relaytv_app import player
from relaytv_app import playback_service
from relaytv_app import resolver
from relaytv_app import routes
from relaytv_app import state
from relaytv_app.integrations import jellyfin_service
from smoke_support import _patch_thread_local_sleep

pytestmark = pytest.mark.native


def test_jellyfin_resume_metadata_keeps_the_casting_user_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str]] = []

    def fake_metadata(
        item_id,
        *,
        token_override="",
        server_url_override="",
        user_id_override="",
    ):
        calls.append((item_id, user_id_override))
        return {"title": "Visible Movie"}

    monkeypatch.setattr(
        player.jellyfin_receiver,
        "status",
        lambda: {"enabled": True, "server_url": "http://jf.local"},
    )
    monkeypatch.setattr(player.jellyfin_receiver, "get_item_metadata", fake_metadata)

    hydrated = player._hydrate_jellyfin_resume_metadata(
        {
            "url": "http://jf.local/Videos/movie-id/master.m3u8?api_key=signed",
            "title": "http://jf.local/Videos/movie-id/master.m3u8?api_key=signed",
            "jellyfin_item_id": "movie-id",
            "_jellyfin_metadata_user_id": "gavin-user-id",
        }
    )

    assert calls == [("movie-id", "gavin-user-id")]
    assert hydrated["title"] == "Visible Movie"


def test_jellyfin_subtitle_options_include_off_row(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        routes, "_require_jellyfin_catalog_ready", lambda: {"server_url": "http://jf.local"}
    )
    monkeypatch.setattr(
        routes.state,
        "NOW_PLAYING",
        {
            "provider": "jellyfin",
            "jellyfin_item_id": "item-1",
            "url": "http://jf.local/Videos/item-1/master.m3u8",
            "jellyfin_subtitle_stream_index": "-1",
        },
        raising=False,
    )
    monkeypatch.setattr(
        routes.jellyfin_receiver,
        "get_item_detail",
        lambda item_id, refresh=False: {
            "subtitle_streams": [
                {"index": 0, "language": "en", "display": "English", "is_default": True},
                {"index": 1, "language": "es", "display": "Spanish", "is_default": False},
            ],
            "subtitle_language": "en",
        },
    )
    monkeypatch.setattr(
        routes.player,
        "mpv_get_many",
        lambda props: {"track-list": [], "sid": "no", "sub-visibility": False},
    )

    app = create_app(testing=True)
    client = TestClient(app)

    response = client.get("/jellyfin/subtitle/options")

    assert response.status_code == 200
    body = response.json()
    assert body["current_subtitle_off"] is True
    assert body["current_subtitle_stream_index"] == -1
    assert body["current_subtitle_language"] == "off"
    assert body["options"][0]["is_off"] is True
    assert body["options"][0]["is_current"] is True
    assert body["options"][1]["language"] == "en"


def test_jellyfin_subtitle_select_can_turn_subtitles_off_in_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        routes, "_require_jellyfin_catalog_ready", lambda: {"server_url": "http://jf.local"}
    )
    monkeypatch.setattr(
        routes.state,
        "NOW_PLAYING",
        {
            "provider": "jellyfin",
            "jellyfin_item_id": "item-1",
            "url": "http://jf.local/Videos/item-1/master.m3u8?audioStreamIndex=1&subtitleStreamIndex=0",
            "jellyfin_audio_stream_index": "1",
            "jellyfin_subtitle_stream_index": "0",
            "title": "Sample Item",
        },
        raising=False,
    )
    monkeypatch.setattr(
        routes.jellyfin_receiver,
        "get_item_detail",
        lambda item_id: {
            "subtitle_streams": [
                {"index": 0, "language": "en", "display": "English", "is_default": True},
            ],
            "audio_streams": [
                {"index": 1, "language": "en", "display": "English", "is_default": True},
            ],
        },
    )
    monkeypatch.setattr(routes.state, "update_settings", lambda patch: patch)
    monkeypatch.setattr(jellyfin_service, "retarget_queue_stream_preferences", lambda: 0)
    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    monkeypatch.setattr(routes.player, "mpv_get_many", lambda props: {})
    monkeypatch.setattr(jellyfin_service, "try_set_mpv_subtitle_track", lambda **kwargs: True)
    captured_now: dict[str, object] = {}
    monkeypatch.setattr(routes.state, "set_now_playing", lambda now, **kw: captured_now.update(now))
    monkeypatch.setattr(routes.state, "persist_session", lambda: True)
    monkeypatch.setattr(jellyfin_service, "emit_progress_hint", lambda: None)

    app = create_app(testing=True)
    client = TestClient(app)

    response = client.post("/jellyfin/subtitle/select", json={"index": -1})

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["method"] == "mpv_runtime_sid"
    assert body["current_subtitle_stream_index"] == -1
    assert body["current_subtitle_off"] is True
    assert body["current_subtitle_language"] == "off"
    assert captured_now["jellyfin_subtitle_stream_index"] == "-1"
    assert captured_now["jellyfin_subtitle_language"] == "off"


def test_settings_apply_now_does_not_restart_closed_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(routes.state, "SESSION_STATE", "closed", raising=False)
    monkeypatch.setattr(
        routes.state,
        "NOW_PLAYING",
        {
            "url": "https://example.com/closed.mp4",
            "title": "Closed",
            "closed": True,
            "resume_pos": 42.0,
        },
        raising=False,
    )
    monkeypatch.setattr(routes.state, "get_settings", lambda: {"idle_dashboard_enabled": False})
    monkeypatch.setattr(
        routes.state,
        "update_settings",
        lambda patch: {"idle_dashboard_enabled": bool(patch.get("idle_dashboard_enabled"))},
    )
    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(
        routes.player,
        "restart_current",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("closed session must not restart")
        ),
    )
    monkeypatch.setattr(routes, "_sync_idle_visual_surfaces_after_settings", lambda: None)

    app = create_app(testing=True)
    client = TestClient(app)

    response = client.post("/settings", json={"idle_dashboard_enabled": True, "apply_now": True})

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["apply_now"] is True
    assert body["apply_performed"] is False
    assert body["apply_succeeded"] is False


def test_resolver_playback_transition_window_sec_defaults_and_clamps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("RELAYTV_RESOLVE_PLAYBACK_TRANSITION_SEC", raising=False)
    assert player._resolver_playback_transition_window_sec() == 20.0

    monkeypatch.setenv("RELAYTV_RESOLVE_PLAYBACK_TRANSITION_SEC", "2")
    assert player._resolver_playback_transition_window_sec() == 5.0

    monkeypatch.setenv("RELAYTV_RESOLVE_PLAYBACK_TRANSITION_SEC", "120")
    assert player._resolver_playback_transition_window_sec() == 60.0


def test_mark_playback_transition_allows_longer_resolve_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(player.time, "time", lambda: 1000.0)
    monkeypatch.setattr(player, "_PLAYBACK_TRANSITION_UNTIL", 0.0)

    player._mark_playback_transition(window_sec=20.0)

    assert player._PLAYBACK_TRANSITION_UNTIL == 1020.0


def test_status_keeps_closed_session_non_playing_during_explicit_stop_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(routes.player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(routes.player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "_qt_runtime_active", lambda **_: False)
    monkeypatch.setattr(routes.player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(routes.player, "get_mpv_log_tail", lambda lines=40: [])
    monkeypatch.setattr(routes.player, "_effective_ytdl_format", lambda s=None: "")
    monkeypatch.setattr(routes.player, "IPC_PATH", "/tmp/test-mpv.sock", raising=False)
    monkeypatch.setattr(routes.os.path, "exists", lambda p: False)
    monkeypatch.setattr(routes.state, "SESSION_STATE", "closed", raising=False)
    monkeypatch.setattr(
        routes.state, "NOW_PLAYING", {"title": "stopped", "closed": True}, raising=False
    )
    monkeypatch.setattr(
        routes.state, "QUEUE", [{"url": "https://example.com/queued.mp4"}], raising=False
    )
    monkeypatch.setattr(
        routes.state, "AUTO_NEXT_SUPPRESS_UNTIL", routes.time.time() + 3600.0, raising=False
    )
    monkeypatch.setattr(routes.player, "mpv_get_many", lambda props: {})

    payload = routes.status()

    assert payload["state"] == "closed"
    assert payload["playing"] is False
    assert payload["resume_available"] is True
    assert payload["queue_length"] == 1
    assert payload["transition_in_progress"] is False


def test_playback_state_keeps_closed_session_non_playing_during_explicit_stop_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(routes.state, "SESSION_STATE", "closed", raising=False)
    monkeypatch.setattr(
        routes.state, "NOW_PLAYING", {"title": "stopped", "closed": True}, raising=False
    )
    monkeypatch.setattr(
        routes.state, "QUEUE", [{"url": "https://example.com/queued.mp4"}], raising=False
    )
    monkeypatch.setattr(
        routes.state, "AUTO_NEXT_SUPPRESS_UNTIL", routes.time.time() + 3600.0, raising=False
    )
    monkeypatch.setattr(routes.player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(
        routes.player,
        "qt_shell_runtime_telemetry",
        lambda **_: {
            "selected": True,
            "available": True,
            "freshness": "fresh",
            "mpv_runtime_playback_active": True,
        },
    )
    monkeypatch.setattr(
        routes.state,
        "update_playback_runtime_state",
        lambda next_state, reason="": {
            "playback_runtime_state": next_state,
            "playback_runtime_state_reason": reason,
            "playback_runtime_previous_state": "playing",
            "playback_runtime_previous_reason": "runtime_active",
            "playback_runtime_state_since_unix": 1000.0,
            "playback_runtime_last_transition_unix": 1000.0,
            "playback_runtime_time_in_state_sec": 0.0,
        },
    )

    payload = routes.playback_state()

    assert payload["state"] == "closed"
    assert payload["playing"] is False
    assert payload["has_now_playing"] is True
    assert payload["queue_length"] == 1
    assert payload["transition_in_progress"] is False
    assert payload["native_qt_mpv_runtime_playback_active"] is False


def test_playback_state_uses_mpv_ipc_when_qt_telemetry_is_unselected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(routes.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(routes.state, "NOW_PLAYING", {"title": "sample"}, raising=False)
    monkeypatch.setattr(routes.state, "QUEUE", [], raising=False)
    monkeypatch.setattr(routes.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(routes.player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "startup_session_restore_pending", lambda: False)
    monkeypatch.setattr(routes.player, "natural_idle_reset_holding", lambda: False)
    monkeypatch.setattr(
        routes.player, "qt_shell_runtime_telemetry", lambda **_: {"selected": False}
    )
    monkeypatch.setattr(
        routes.player,
        "mpv_get_many",
        lambda props: {
            "pause": False,
            "time-pos": 42.5,
            "duration": 120.0,
            "volume": 80.0,
            "mute": False,
        },
    )
    monkeypatch.setattr(
        routes.state,
        "update_playback_runtime_state",
        lambda next_state, reason="": {
            "playback_runtime_state": next_state,
            "playback_runtime_state_reason": reason,
        },
    )

    payload = routes.playback_state()

    assert payload["playing"] is True
    assert payload["position"] == 42.5
    assert payload["duration"] == 120.0
    assert payload["volume"] == 80.0
    assert payload["mute"] is False
    assert payload["playback_telemetry_source"] == "mpv_ipc"
    assert payload["playback_runtime_state"] == "playing"


def test_playback_state_uses_ipc_when_qt_runtime_first_reports_playing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(routes.state, "SESSION_STATE", "idle", raising=False)
    monkeypatch.setattr(routes.state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(routes.state, "QUEUE", [], raising=False)
    monkeypatch.setattr(routes.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(routes.player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "natural_idle_reset_holding", lambda: False)
    monkeypatch.setattr(
        routes.player,
        "qt_shell_runtime_telemetry",
        lambda **_: {
            "selected": True,
            "available": True,
            "freshness": "fresh",
            "mpv_runtime_playback_active": True,
            "mpv_runtime_sample_detail": "subprocess_runtime_heartbeat",
        },
    )
    monkeypatch.setattr(
        routes.player,
        "mpv_get_many",
        lambda props: {
            "pause": False,
            "time-pos": 42.5,
            "duration": 120.0,
            "volume": 80.0,
            "mute": False,
        },
    )
    monkeypatch.setattr(
        routes.state,
        "update_playback_runtime_state",
        lambda next_state, reason="": {
            "playback_runtime_state": next_state,
            "playback_runtime_state_reason": reason,
        },
    )

    payload = routes.playback_state()

    assert payload["playing"] is True
    assert payload["state"] == "playing"
    assert payload["position"] == 42.5
    assert payload["duration"] == 120.0
    assert payload["volume"] == 80.0
    assert payload["mute"] is False
    assert payload["playback_telemetry_source"] == "mpv_ipc"


def test_close_preserves_now_playing_and_keeps_qt_shell_when_idle_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_updates: list[dict[str, object]] = []
    stop_shell_calls: list[bool] = []
    stop_mpv_calls: list[bool] = []

    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(routes.player, "native_qt_playback_explicitly_ended", lambda: False)
    monkeypatch.setattr(routes.player, "_idle_dashboard_enabled", lambda: True)
    monkeypatch.setattr(routes.player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(routes.player, "mpv_get", lambda prop: 12.5 if prop == "time-pos" else 99.0)
    monkeypatch.setattr(
        routes.player, "stop_playback_keep_qt_shell", lambda: stop_shell_calls.append(True) or True
    )
    monkeypatch.setattr(
        routes.player,
        "stop_mpv",
        lambda restart_splash=True: stop_mpv_calls.append(bool(restart_splash)),
    )
    monkeypatch.setattr(routes, "_jellyfin_emit_stopped_hint", lambda pos, dur: None)
    monkeypatch.setattr(
        routes.state,
        "NOW_PLAYING",
        {"title": "Clip", "url": "https://example.com/video.mp4"},
        raising=False,
    )
    monkeypatch.setattr(
        routes.state, "update_session", lambda **values: session_updates.append(values) or True
    )

    out = routes.close()

    assert out["status"] == "closed"
    assert out["resume_available"] is True
    assert out["kept_player_shell"] is True
    assert stop_shell_calls == [True]
    assert stop_mpv_calls == []
    assert len(session_updates) == 1
    assert session_updates[0]["session_state"] == "closed"
    assert session_updates[0]["now_playing"]["closed"] is True
    assert session_updates[0]["now_playing"]["resume_pos"] == 12.5


def test_close_discards_temporary_restore_stack(monkeypatch: pytest.MonkeyPatch) -> None:
    routes._TEMP_PLAYBACK_STACK.clear()
    routes._TEMP_PLAYBACK_STACK.append(
        {
            "id": "frame-1",
            "resume": True,
            "snapshot": {"now_playing": {"url": "https://example.com/interrupted.mp4"}},
        }
    )

    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(routes.player, "native_qt_playback_explicitly_ended", lambda: False)
    monkeypatch.setattr(routes.player, "_idle_dashboard_enabled", lambda: True)
    monkeypatch.setattr(routes.player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(routes.player, "mpv_get", lambda prop: 12.5 if prop == "time-pos" else 99.0)
    monkeypatch.setattr(routes.player, "stop_playback_keep_qt_shell", lambda: True)
    monkeypatch.setattr(routes.player, "stop_mpv", lambda restart_splash=True: None)
    monkeypatch.setattr(
        playback_service,
        "restore_playback_state",
        lambda snapshot: (_ for _ in ()).throw(
            AssertionError("close must not restore temporary playback")
        ),
    )
    monkeypatch.setattr(routes, "_jellyfin_emit_stopped_hint", lambda pos, dur: None)
    monkeypatch.setattr(
        routes.state,
        "NOW_PLAYING",
        {"title": "Active", "url": "https://example.com/active.mp4"},
        raising=False,
    )
    monkeypatch.setattr(routes.state, "set_now_playing", lambda value: None)
    monkeypatch.setattr(routes.state, "set_session_state", lambda value: None)
    monkeypatch.setattr(routes.state, "set_session_position", lambda value: None)

    try:
        out = routes.close()
        assert out["status"] == "closed"
        assert routes._TEMP_PLAYBACK_STACK == []
    finally:
        routes._TEMP_PLAYBACK_STACK.clear()


def test_close_preserves_interrupt_queue_items(monkeypatch: pytest.MonkeyPatch) -> None:
    persisted: list[dict] = []
    queue_events: list[dict] = []
    interrupted_queue_item = {
        "url": "https://example.com/interrupted.mp4",
        "title": "Interrupted",
        "resume_pos": 37.0,
        "_relaytv_interrupt_preserved": True,
    }
    normal_queue_item = {"url": "https://example.com/normal.mp4", "title": "Normal"}

    monkeypatch.setattr(
        routes.state,
        "QUEUE",
        [interrupted_queue_item, normal_queue_item],
        raising=False,
    )
    monkeypatch.setattr(
        routes.state, "persist_queue_payload", lambda payload: persisted.append(dict(payload))
    )
    monkeypatch.setattr(
        routes,
        "_ui_event_push_queue",
        lambda event, **payload: queue_events.append({"event": event, **payload}),
    )
    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(routes.player, "native_qt_playback_explicitly_ended", lambda: False)
    monkeypatch.setattr(routes.player, "_idle_dashboard_enabled", lambda: True)
    monkeypatch.setattr(routes.player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(routes.player, "mpv_get", lambda prop: 12.5 if prop == "time-pos" else 99.0)
    monkeypatch.setattr(routes.player, "stop_playback_keep_qt_shell", lambda: True)
    monkeypatch.setattr(routes.player, "stop_mpv", lambda restart_splash=True: None)
    monkeypatch.setattr(routes, "_jellyfin_emit_stopped_hint", lambda pos, dur: None)
    monkeypatch.setattr(
        routes.state,
        "NOW_PLAYING",
        {"title": "Active", "url": "https://example.com/active.mp4"},
        raising=False,
    )
    monkeypatch.setattr(routes.state, "set_now_playing", lambda value: None)
    monkeypatch.setattr(routes.state, "set_session_state", lambda value: None)
    monkeypatch.setattr(routes.state, "set_session_position", lambda value: None)

    out = routes.close()

    assert out["status"] == "closed"
    assert routes.state.QUEUE == [interrupted_queue_item, normal_queue_item]
    assert persisted == []
    assert queue_events == []


def test_close_uses_overlay_not_qt_shell_for_idle_notifications_on_x11(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stop_shell_calls: list[bool] = []
    stop_mpv_calls: list[bool] = []
    overlay_starts: list[bool] = []
    ensure_surface_calls: list[bool] = []

    monkeypatch.setattr(routes.state, "SESSION_STATE", "playing")
    monkeypatch.setattr(routes.state, "persist_session", lambda: None)
    monkeypatch.setattr(routes.player, "_drm_qt_enabled", lambda: False)
    monkeypatch.setattr(routes.player, "_x11_idle_notifications_available", lambda: True)
    monkeypatch.setattr(routes.x11_overlay, "start_overlay", lambda: overlay_starts.append(True))
    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(routes.player, "native_qt_playback_explicitly_ended", lambda: False)
    monkeypatch.setattr(routes.player, "_idle_dashboard_enabled", lambda: False)
    monkeypatch.setattr(routes.player, "idle_notifications_enabled", lambda: True)
    monkeypatch.setattr(routes.player, "idle_visual_surface_enabled", lambda: True)
    monkeypatch.setattr(routes.player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(routes.player, "mpv_get", lambda prop: 12.5 if prop == "time-pos" else 99.0)
    monkeypatch.setattr(
        routes.player, "stop_playback_keep_qt_shell", lambda: stop_shell_calls.append(True) or False
    )
    monkeypatch.setattr(
        routes.player,
        "stop_mpv",
        lambda restart_splash=True: stop_mpv_calls.append(bool(restart_splash)),
    )
    monkeypatch.setattr(
        routes,
        "_ensure_notification_surface",
        lambda wait_for_subscriber=False: ensure_surface_calls.append(bool(wait_for_subscriber)),
    )
    monkeypatch.setattr(routes, "_jellyfin_emit_stopped_hint", lambda pos, dur: None)
    monkeypatch.setattr(
        routes.state,
        "NOW_PLAYING",
        {"title": "Clip", "url": "https://example.com/video.mp4"},
        raising=False,
    )
    monkeypatch.setattr(routes.state, "set_now_playing", lambda value: None)
    monkeypatch.setattr(routes.state, "set_session_state", lambda value: None)
    monkeypatch.setattr(routes.state, "set_session_position", lambda value: None)

    out = routes.close()

    assert out["status"] == "closed"
    assert out["kept_player_shell"] is False
    assert stop_shell_calls == [True]
    assert stop_mpv_calls == [False]
    assert overlay_starts == [True]
    assert ensure_surface_calls == [False]


def test_clear_now_playing_advances_queue_when_available(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, bool]] = []
    routes._TEMP_PLAYBACK_STACK.clear()
    routes._TEMP_PLAYBACK_STACK.append(
        {
            "id": "frame-1",
            "resume": True,
            "snapshot": {"now_playing": {"url": "https://example.com/interrupted.mp4"}},
        }
    )

    monkeypatch.setattr(
        routes.state, "QUEUE", [{"url": "https://example.com/next.mp4"}], raising=False
    )
    monkeypatch.setattr(
        routes.player,
        "advance_queue_playback",
        lambda mode, prefer_playlist_next=True, poll_sleep=None: (
            calls.append((mode, bool(prefer_playlist_next)))
            or {
                "status": "playing_next",
                "now_playing": {"title": "Next"},
                "method": "dequeue_play_item",
            }
        ),
    )

    try:
        out = routes.clear_now_playing()

        assert out["status"] == "playing_next"
        assert out["now_playing"]["title"] == "Next"
        assert "method" not in out
        assert calls == [("next", True)]
        assert routes._TEMP_PLAYBACK_STACK == []
    finally:
        routes._TEMP_PLAYBACK_STACK.clear()


def test_clear_now_playing_returns_to_idle_without_preserving_current(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_writes: list[dict] = []
    stop_shell_calls: list[bool] = []
    stop_mpv_calls: list[bool] = []

    monkeypatch.setattr(routes.state, "QUEUE", [], raising=False)
    monkeypatch.setattr(routes.state, "NOW_PLAYING", {"title": "Current"}, raising=False)
    monkeypatch.setattr(routes.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(
        routes.state,
        "_persist_session_payload",
        lambda payload, version=None: session_writes.append(payload) or True,
    )
    monkeypatch.setattr(routes.state, "persist_queue", lambda: None)
    monkeypatch.setattr(routes.player, "_idle_dashboard_enabled", lambda: True)
    monkeypatch.setattr(routes.player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(
        routes.player, "stop_playback_keep_qt_shell", lambda: stop_shell_calls.append(True) or True
    )
    monkeypatch.setattr(
        routes.player,
        "stop_mpv",
        lambda restart_splash=True: stop_mpv_calls.append(bool(restart_splash)),
    )

    out = routes.clear_now_playing()

    assert out == {"status": "cleared", "resume_available": False, "kept_player_shell": True}
    assert routes.state.NOW_PLAYING is None
    assert routes.state.SESSION_STATE == "idle"
    # One composite write, not one per field.
    assert len(session_writes) == 1
    assert session_writes[0]["now_playing"] is None
    assert session_writes[0]["session_state"] == "idle"
    assert stop_shell_calls == [True]
    assert stop_mpv_calls == []


def test_clear_now_playing_uses_overlay_not_qt_shell_for_idle_notifications_on_x11(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stop_shell_calls: list[bool] = []
    stop_mpv_calls: list[bool] = []
    ensure_surface_calls: list[bool] = []

    monkeypatch.setattr(routes.state, "QUEUE", [], raising=False)
    monkeypatch.setattr(routes.state, "NOW_PLAYING", {"title": "Current"}, raising=False)
    monkeypatch.setattr(routes.state, "set_now_playing", lambda value: None)
    monkeypatch.setattr(routes.state, "set_session_position", lambda value: None)
    monkeypatch.setattr(routes.state, "set_session_state", lambda value: None)
    monkeypatch.setattr(routes.state, "persist_queue", lambda: None)
    monkeypatch.setattr(routes.player, "_idle_dashboard_enabled", lambda: False)
    monkeypatch.setattr(routes.player, "idle_notifications_enabled", lambda: True)
    monkeypatch.setattr(routes.player, "idle_visual_surface_enabled", lambda: True)
    monkeypatch.setattr(routes.player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(
        routes.player, "stop_playback_keep_qt_shell", lambda: stop_shell_calls.append(True) or False
    )
    monkeypatch.setattr(
        routes.player,
        "stop_mpv",
        lambda restart_splash=True: stop_mpv_calls.append(bool(restart_splash)),
    )
    monkeypatch.setattr(
        routes,
        "_ensure_notification_surface",
        lambda wait_for_subscriber=False: ensure_surface_calls.append(bool(wait_for_subscriber)),
    )

    out = routes.clear_now_playing()

    assert out == {"status": "cleared", "resume_available": False, "kept_player_shell": False}
    assert stop_shell_calls == [True]
    assert stop_mpv_calls == [True]
    assert ensure_surface_calls == [False]


def test_status_keeps_idle_non_playing_during_natural_idle_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(routes.player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(routes.player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "natural_idle_reset_holding", lambda: True)
    monkeypatch.setattr(routes.player, "_qt_runtime_active", lambda **_: False)
    monkeypatch.setattr(routes.player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(routes.player, "get_mpv_log_tail", lambda lines=40: [])
    monkeypatch.setattr(routes.player, "_effective_ytdl_format", lambda s=None: "")
    monkeypatch.setattr(routes.player, "IPC_PATH", "/tmp/test-mpv.sock", raising=False)
    monkeypatch.setattr(routes.os.path, "exists", lambda p: False)
    monkeypatch.setattr(routes.state, "SESSION_STATE", "idle", raising=False)
    monkeypatch.setattr(routes.state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(routes.state, "QUEUE", [], raising=False)
    monkeypatch.setattr(routes.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(routes.player, "mpv_get_many", lambda props: {})

    payload = routes.status()

    assert payload["state"] == "idle"
    assert payload["playing"] is False
    assert payload["resume_available"] is False


def test_status_preserves_paused_session_during_runtime_dropout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_sets: list[str] = []

    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    monkeypatch.setattr(routes.player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(routes.player, "_qt_runtime_active", lambda **_: False)
    monkeypatch.setattr(routes.player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(routes.player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "startup_session_restore_pending", lambda: False)
    monkeypatch.setattr(routes.player, "_effective_ytdl_format", lambda s=None: "")
    monkeypatch.setattr(routes.player, "get_mpv_log_tail", lambda lines=40: [])
    monkeypatch.setattr(routes.player, "IPC_PATH", "/tmp/test-mpv.sock", raising=False)
    monkeypatch.setattr(routes.os.path, "exists", lambda p: False)
    monkeypatch.setattr(routes.state, "SESSION_STATE", "paused", raising=False)
    monkeypatch.setattr(routes.state, "NOW_PLAYING", {"title": "sample"}, raising=False)
    monkeypatch.setattr(routes.state, "QUEUE", [], raising=False)
    monkeypatch.setattr(routes.state, "set_session_state", lambda val: session_sets.append(val))
    monkeypatch.setattr(routes.player, "mpv_get_many", lambda props: {})
    monkeypatch.setattr(
        routes,
        "_runtime_capabilities",
        lambda playing=None: {
            "native_qt_mpv_runtime_paused": True,
            "native_qt_mpv_runtime_stream_loaded": True,
            "native_qt_mpv_runtime_path": "https://example.com/current.mp4",
        },
    )

    payload = routes.status()

    assert payload["state"] == "paused"
    assert payload["playing"] is True
    assert payload["paused"] is True
    assert session_sets == []
    assert routes.state.SESSION_STATE == "paused"


def test_status_preserves_playing_session_during_runtime_dropout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_sets: list[str] = []

    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    monkeypatch.setattr(routes.player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(routes.player, "_qt_runtime_active", lambda **_: False)
    monkeypatch.setattr(routes.player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(routes.player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "startup_session_restore_pending", lambda: False)
    monkeypatch.setattr(routes.player, "_effective_ytdl_format", lambda s=None: "")
    monkeypatch.setattr(routes.player, "get_mpv_log_tail", lambda lines=40: [])
    monkeypatch.setattr(routes.player, "IPC_PATH", "/tmp/test-mpv.sock", raising=False)
    monkeypatch.setattr(routes.os.path, "exists", lambda p: False)
    monkeypatch.setattr(routes.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(
        routes.state, "NOW_PLAYING", {"title": "live channel", "provider": "iptv"}, raising=False
    )
    monkeypatch.setattr(routes.state, "QUEUE", [], raising=False)
    monkeypatch.setattr(routes.state, "set_session_state", lambda val: session_sets.append(val))
    monkeypatch.setattr(routes.player, "mpv_get_many", lambda props: {})
    monkeypatch.setattr(
        routes,
        "_runtime_capabilities",
        lambda playing=None: {
            "backend_ready": None,
            "native_qt_mpv_runtime_paused": False,
        },
    )

    payload = routes.status()

    assert payload["state"] == "playing"
    assert payload["playing"] is False
    assert payload["now_playing"]["title"] == "live channel"
    assert payload["playback_runtime_state"] == "buffering"
    assert payload["playback_runtime_state_reason"] == "session_runtime_gap"
    assert session_sets == []


def test_status_preserves_playing_session_while_startup_restore_is_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_sets: list[str] = []

    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    monkeypatch.setattr(routes.player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(routes.player, "_qt_runtime_active", lambda **_: False)
    monkeypatch.setattr(routes.player, "_qt_shell_running", lambda: False)
    monkeypatch.setattr(routes.player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "startup_session_restore_pending", lambda: True)
    monkeypatch.setattr(routes.player, "_effective_ytdl_format", lambda s=None: "")
    monkeypatch.setattr(routes.player, "get_mpv_log_tail", lambda lines=40: [])
    monkeypatch.setattr(routes.player, "IPC_PATH", "/tmp/test-mpv.sock", raising=False)
    monkeypatch.setattr(routes.os.path, "exists", lambda p: False)
    monkeypatch.setattr(routes.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(routes.state, "NOW_PLAYING", {"title": "startup resume"}, raising=False)
    monkeypatch.setattr(routes.state, "QUEUE", [], raising=False)
    monkeypatch.setattr(routes.state, "set_session_state", lambda val: session_sets.append(val))
    monkeypatch.setattr(routes.player, "mpv_get_many", lambda props: {})

    payload = routes.status()

    assert payload["state"] == "playing"
    assert payload["playing"] is False
    assert payload["now_playing"]["title"] == "startup resume"
    assert session_sets == []


def test_playback_toggle_resumes_paused_session_without_reloading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    monkeypatch.setattr(routes.state, "SESSION_STATE", "paused", raising=False)
    monkeypatch.setattr(
        routes.state,
        "NOW_PLAYING",
        {
            "url": "https://example.com/current",
            "stream": "https://example.com/stream.mp4",
            "resume_pos": 42.0,
        },
        raising=False,
    )
    monkeypatch.setattr(routes.state, "QUEUE", [], raising=False)
    monkeypatch.setattr(routes.state, "set_now_playing", lambda _v: None)
    monkeypatch.setattr(routes.state, "set_session_state", lambda _v: None)
    monkeypatch.setattr(routes.state, "set_pause_reason", lambda _v: None)
    monkeypatch.setattr(
        routes.player,
        "_load_stream_in_existing_mpv",
        lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("paused resume should not reload stream")
        ),
    )
    monkeypatch.setattr(
        routes.player,
        "start_mpv",
        lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("paused resume should not restart mpv")
        ),
    )
    calls: list[tuple[str, object]] = []
    monkeypatch.setattr(
        routes.player,
        "mpv_set_result",
        lambda prop, value: (
            calls.append((prop, value))
            or {
                "error": "success",
                "request_id": "qtctl-toggle-resume",
                "ack_observed": True,
                "ack_reason": "control_acknowledged",
            }
        ),
    )

    resp = routes.playback_toggle()

    assert resp["ok"] is True
    assert resp["action"] == "resume"
    assert resp["paused"] is False
    assert resp["request_id"] == "qtctl-toggle-resume"
    assert calls == [("pause", False)]


def test_mpv_start_args_include_resume_start_position(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(player.state, "get_settings", lambda: {"volume": 75})
    monkeypatch.setattr(player, "_effective_audio_device", lambda settings=None: "")
    monkeypatch.setattr(player, "_x11_mode_active", lambda selected_mode=None: False)
    monkeypatch.setattr(player, "_x11_overlay_enabled", lambda: False)
    monkeypatch.setattr(player, "_provider_hint_for_stream", lambda *_a, **_k: "generic")
    monkeypatch.setattr(player, "_should_force_ytdl_off", lambda *_a, **_k: False)
    monkeypatch.setattr(player, "_effective_ytdl_format", lambda *_a, **_k: "")

    args = player._build_mpv_args("https://example.com/video.mp4", None, "x11", start_pos=42.5)

    # Start position is file-scoped so a reused mpv process does not seek
    # every later loadfile to the resume offset.
    assert args[args.index("--{") :] == [
        "--{",
        "--start=42.5",
        "https://example.com/video.mp4",
        "--}",
    ]


def test_mpv_split_audio_is_file_scoped_not_process_global(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(player.state, "get_settings", lambda: {"volume": 75})
    monkeypatch.setattr(player, "_effective_audio_device", lambda settings=None: "")
    monkeypatch.setattr(player, "_x11_mode_active", lambda selected_mode=None: False)
    monkeypatch.setattr(player, "_x11_overlay_enabled", lambda: False)
    monkeypatch.setattr(player, "_provider_hint_for_stream", lambda *_a, **_k: "generic")
    monkeypatch.setattr(player, "_should_force_ytdl_off", lambda *_a, **_k: False)
    monkeypatch.setattr(player, "_effective_ytdl_format", lambda *_a, **_k: "")

    args = player._build_mpv_args(
        "https://example.com/video.mp4", "https://example.com/audio.m4a", "x11"
    )

    # A process-global --audio-file sticks on the idle mpv process and bleeds
    # the first video's audio into every later seamless-replace loadfile.
    assert args[args.index("--{") :] == [
        "--{",
        "--audio-file=https://example.com/audio.m4a",
        "https://example.com/video.mp4",
        "--}",
    ]


def test_process_wide_resume_start_disables_mpv_up_next_priming() -> None:
    try:
        player._set_mpv_process_start_option_active(True)

        assert player._mpv_up_next_load_target({"url": "https://example.com/next.mp4"}) is None
    finally:
        player._set_mpv_process_start_option_active(False)


def test_reused_mpv_process_keeps_resume_start_up_next_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[list[object]] = []

    class DummyProc:
        def poll(self):
            return None

    monkeypatch.setenv("RELAYTV_MPV_SEAMLESS_REPLACE", "1")
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(player, "MPV_PROC", DummyProc())
    monkeypatch.setattr(player.os.path, "exists", lambda path: True)
    monkeypatch.setattr(player, "_qt_shell_runtime_accepts_mpv_commands", lambda: False)
    monkeypatch.setattr(
        player, "mpv_command", lambda cmd: commands.append(list(cmd)) or {"error": "success"}
    )

    try:
        player._set_mpv_process_start_option_active(True)

        assert player._load_stream_in_existing_mpv("https://example.com/replacement.mp4") is True

        assert commands == [
            ["loadfile", "https://example.com/replacement.mp4", "replace"],
            ["set_property", "pause", False],
        ]
        assert player._mpv_up_next_load_target({"url": "https://example.com/next.mp4"}) is None
    finally:
        player._set_mpv_process_start_option_active(False)


def test_resume_session_starts_resolved_stream_at_resume_position(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    load_calls: list[dict[str, object]] = []
    start_calls: list[dict[str, object]] = []
    seek_calls: list[object] = []

    monkeypatch.setattr(routes.state, "SESSION_STATE", "closed", raising=False)
    monkeypatch.setattr(
        routes.state,
        "NOW_PLAYING",
        {
            "url": "https://youtube.com/watch?v=abc",
            "stream": "https://video.example/resolved.mp4",
            "audio": "https://audio.example/resolved.m4a",
            "resume_pos": 42.5,
        },
        raising=False,
    )
    monkeypatch.setattr(routes.state, "SESSION_POSITION", 42.5, raising=False)
    monkeypatch.setattr(
        routes.state, "set_now_playing", lambda value: setattr(routes.state, "NOW_PLAYING", value)
    )
    monkeypatch.setattr(
        routes.state,
        "set_session_state",
        lambda value: setattr(routes.state, "SESSION_STATE", value),
    )
    monkeypatch.setattr(
        routes.player,
        "_load_stream_in_existing_mpv",
        lambda stream_url, audio_url=None, start_pos=None: (
            load_calls.append({"stream": stream_url, "audio": audio_url, "start_pos": start_pos})
            or False
        ),
    )
    monkeypatch.setattr(
        routes.player,
        "start_mpv",
        lambda stream_url, audio_url=None, start_pos=None: start_calls.append(
            {"stream": stream_url, "audio": audio_url, "start_pos": start_pos}
        ),
    )
    monkeypatch.setattr(
        routes.player, "mpv_seek_absolute_with_retry", lambda *a, **k: seek_calls.append((a, k))
    )
    monkeypatch.setattr(routes.player, "mpv_set_result", lambda prop, value: {"error": "success"})

    out = routes.resume_session()

    assert out["status"] == "resumed"
    assert load_calls == [
        {
            "stream": "https://video.example/resolved.mp4",
            "audio": "https://audio.example/resolved.m4a",
            "start_pos": 42.5,
        }
    ]
    assert start_calls == [
        {
            "stream": "https://video.example/resolved.mp4",
            "audio": "https://audio.example/resolved.m4a",
            "start_pos": 42.5,
        }
    ]
    assert seek_calls == []


def test_preserve_current_marks_interrupt_queue_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    persisted: list[dict] = []

    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(
        routes.player, "mpv_get", lambda prop: 37.0 if prop == "time-pos" else 120.0
    )
    monkeypatch.setattr(routes.player, "update_history_progress", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        routes.state,
        "NOW_PLAYING",
        {"url": "https://example.com/interrupted.mp4", "title": "Interrupted"},
        raising=False,
    )
    monkeypatch.setattr(routes.state, "QUEUE", [], raising=False)
    monkeypatch.setattr(
        routes.state, "persist_queue_payload", lambda payload: persisted.append(dict(payload))
    )
    monkeypatch.setattr(routes.time, "time", lambda: 1234.0)

    preserved = routes._preserve_current_to_queue_front()

    assert preserved is not None
    assert preserved["_relaytv_interrupt_preserved"] is True
    assert preserved["_relaytv_interrupt_preserved_at"] == 1234
    assert preserved["resume_pos"] == 37.0
    assert routes.state.QUEUE == [preserved]
    assert persisted[-1]["queue"] == [preserved]


def test_preserve_current_redacts_iptv_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    persisted: list[dict] = []
    secret_url = "https://cdn.example/live/abc123?token=SECRET-CRED"

    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(routes.player, "mpv_get", lambda prop: 41.0 if prop == "time-pos" else 0.0)
    monkeypatch.setattr(routes.player, "update_history_progress", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        routes.state,
        "NOW_PLAYING",
        {
            "url": secret_url,
            "title": "Al Jazeera English",
            "provider": "iptv",
            "iptv_source_id": "src-1",
            "iptv_channel_id": "chan-9",
            "http_headers": {"User-Agent": "x"},
            "_resolved_stream": secret_url,
        },
        raising=False,
    )
    monkeypatch.setattr(routes.state, "QUEUE", [], raising=False)
    monkeypatch.setattr(
        routes.state, "persist_queue_payload", lambda payload: persisted.append(dict(payload))
    )

    preserved = routes._preserve_current_to_queue_front()

    assert preserved is not None
    entry = persisted[-1]["queue"][0]
    # Only the opaque catalog reference is persisted — never the credential URL.
    assert entry["url"] == "https://iptv.invalid/src-1/chan-9"
    assert entry["iptv_source_id"] == "src-1"
    assert entry["iptv_channel_id"] == "chan-9"
    assert "_resolved_stream" not in entry and "_resolved_source_url" not in entry
    assert entry["resume_pos"] == 41.0
    assert entry["_relaytv_interrupt_preserved"] is True
    assert "SECRET-CRED" not in json.dumps(persisted[-1])


def test_history_entry_redacts_iptv_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict] = []
    secret_url = "https://cdn.example/live/abc123?token=SECRET-CRED"

    monkeypatch.setattr(routes.state, "history_contains", lambda hid: False)
    monkeypatch.setattr(routes.state, "history_add", lambda entry: captured.append(entry))

    routes.player._add_history_entry(
        {
            "url": secret_url,
            "title": "Al Jazeera English",
            "provider": "iptv",
            "mode": "iptv",
            "iptv_source_id": "src-1",
            "iptv_channel_id": "chan-9",
            "_resolved_source_url": secret_url,
            "_resolved_stream": secret_url,
        }
    )

    assert len(captured) == 1
    entry = captured[0]
    assert entry["iptv_source_id"] == "src-1"
    assert entry["iptv_channel_id"] == "chan-9"
    assert "_resolved_stream" not in entry
    # What actually hits history.json must carry only the opaque reference.
    persistable = routes.state._persistable_history_item(entry)
    assert persistable["url"] == "https://iptv.invalid/src-1/chan-9"
    assert "SECRET-CRED" not in json.dumps(persistable)


def test_plex_history_and_interrupt_preserve_opaque_item_reference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream_url = "http://127.0.0.1:8787/plex/stream/temporary-stream"
    now = {
        "url": stream_url,
        "title": "A Movie",
        "provider": "plex",
        "mode": "plex_play",
        "plex_item_id": "opaque-item-reference",
        "plex_part_id": "opaque-part-reference",
        "plex_audio_id": "opaque-audio-reference",
        "plex_subtitle_id": "opaque-subtitle-reference",
        "plex_server_machine_id": "server-1",
        "plex_stream_mode": "direct",
        "type": "movie",
        "year": 2026,
        "duration_sec": 8736.292,
        "plex_video_height": 1080,
    }
    history: list[dict] = []
    persisted: list[dict] = []
    monkeypatch.setattr(routes.state, "history_contains", lambda _hid: False)
    monkeypatch.setattr(routes.state, "history_add", lambda entry: history.append(entry))
    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(
        routes.player, "mpv_get", lambda prop: 41.0 if prop == "time-pos" else 120.0
    )
    monkeypatch.setattr(routes.player, "update_history_progress", lambda *args, **kwargs: None)
    monkeypatch.setattr(routes.state, "NOW_PLAYING", dict(now), raising=False)
    monkeypatch.setattr(routes.state, "QUEUE", [], raising=False)
    monkeypatch.setattr(
        routes.state, "persist_queue_payload", lambda payload: persisted.append(dict(payload))
    )

    routes.player._add_history_entry(dict(now))
    preserved = routes._preserve_current_to_queue_front()

    assert history[0]["url"] == "https://plex.invalid/item"
    assert history[0]["plex_item_id"] == "opaque-item-reference"
    assert history[0]["plex_audio_id"] == "opaque-audio-reference"
    assert history[0]["plex_subtitle_id"] == "opaque-subtitle-reference"
    assert preserved is not None
    assert preserved["url"] == "https://plex.invalid/item"
    assert preserved["plex_item_id"] == "opaque-item-reference"
    assert preserved["plex_audio_id"] == "opaque-audio-reference"
    assert preserved["plex_subtitle_id"] == "opaque-subtitle-reference"
    assert preserved["resume_pos"] == 41.0
    for entry in (history[0], preserved):
        assert entry["year"] == 2026
        assert entry["duration_sec"] == 8736.292
        assert entry["plex_video_height"] == 1080
    assert "temporary-stream" not in repr(history + persisted)


def test_plex_queue_persistence_keeps_only_opaque_catalog_reference() -> None:
    persisted = routes.state._persistable_queue_item(
        {
            "url": "http://127.0.0.1:8787/plex/stream/temporary-stream",
            "title": "A Movie",
            "provider": "plex",
            "plex_item_id": "opaque-item-reference",
            "plex_part_id": "opaque-part-reference",
            "plex_audio_id": "opaque-audio-reference",
            "plex_subtitle_id": "opaque-subtitle-reference",
            "plex_server_machine_id": "server-1",
            "thumbnail": "/plex/artwork/opaque-art-reference",
        }
    )

    assert persisted is not None
    assert persisted["url"] == "https://plex.invalid/item"
    assert persisted["plex_item_id"] == "opaque-item-reference"
    assert persisted["plex_part_id"] == "opaque-part-reference"
    assert persisted["plex_audio_id"] == "opaque-audio-reference"
    assert persisted["plex_subtitle_id"] == "opaque-subtitle-reference"
    assert persisted["thumbnail"] == "/plex/artwork/opaque-art-reference"
    assert "temporary-stream" not in repr(persisted)

    loaded = routes.state._load_persisted_queue_item(persisted)
    assert loaded is not None
    assert loaded["url"] == "https://plex.invalid/item"
    assert loaded["plex_item_id"] == "opaque-item-reference"
    assert loaded["plex_part_id"] == "opaque-part-reference"
    assert loaded["plex_audio_id"] == "opaque-audio-reference"
    assert loaded["plex_subtitle_id"] == "opaque-subtitle-reference"
    assert routes.state.queue_item_id(loaded)


def test_repeated_plex_queue_items_keep_distinct_queue_instance_ids() -> None:
    item = {
        "url": "https://plex.invalid/item",
        "title": "A Movie",
        "provider": "plex",
        "plex_item_id": "opaque-item-reference",
    }
    queue = [dict(item), dict(item)]

    routes.state.ensure_queue_item_ids(queue)

    assert routes.state.queue_item_id(queue[0])
    assert routes.state.queue_item_id(queue[1])
    assert routes.state.queue_item_id(queue[0]) != routes.state.queue_item_id(queue[1])


def test_preserve_current_does_not_stack_interrupt_items(monkeypatch: pytest.MonkeyPatch) -> None:
    persisted: list[dict] = []
    original_resume = {
        "url": "https://jellyfin.example/title.m3u8",
        "title": "Interrupted Jellyfin Title",
        "provider": "jellyfin",
        "_relaytv_interrupt_preserved": True,
        "resume_pos": 120.0,
    }
    remaining = {
        "url": "https://jellyfin.example/next.m3u8",
        "title": "Next Jellyfin Title",
        "provider": "jellyfin",
    }

    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(routes.player, "mpv_get", lambda prop: 12.0 if prop == "time-pos" else 60.0)
    monkeypatch.setattr(routes.player, "update_history_progress", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        routes.state,
        "NOW_PLAYING",
        {"url": "https://example.com/temporary-share.mp4", "title": "Temporary Share"},
        raising=False,
    )
    monkeypatch.setattr(routes.state, "QUEUE", [original_resume, remaining], raising=False)
    monkeypatch.setattr(
        routes.state, "persist_queue_payload", lambda payload: persisted.append(dict(payload))
    )

    preserved = routes._preserve_current_to_queue_front()

    assert preserved is None
    assert routes.state.QUEUE == [original_resume, remaining]
    assert persisted == []


def test_persisted_queue_item_keeps_interrupt_preserved_marker() -> None:
    item = {
        "url": "https://example.com/interrupted.mp4",
        "title": "Interrupted",
        "resume_pos": 37.0,
        "_relaytv_interrupt_preserved": True,
        "_relaytv_interrupt_preserved_at": 1234,
    }

    persisted = routes.state._persistable_queue_item(item)
    loaded = routes.state._load_persisted_queue_item(item)

    assert persisted is not None
    assert persisted["_relaytv_interrupt_preserved"] is True
    assert persisted["_relaytv_interrupt_preserved_at"] == 1234
    assert loaded is not None
    assert loaded["_relaytv_interrupt_preserved"] is True
    assert loaded["_relaytv_interrupt_preserved_at"] == 1234


def test_session_tracker_serializes_playlist_handoff_consumption(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class TrackingLock:
        active = False

        def __enter__(self):
            self.active = True
            return self

        def __exit__(self, exc_type, exc, traceback):
            self.active = False

    advance_lock = TrackingLock()
    monkeypatch.setattr(player.state, "ADVANCE_LOCK", advance_lock)
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player, "_is_playing", lambda: True)
    monkeypatch.setattr(player, "mpv_get_many", lambda props: {"playlist-pos": 1})

    def consume(props):
        assert advance_lock.active is True
        raise RuntimeError("consumption boundary observed")

    monkeypatch.setattr(player, "_consume_mpv_queued_next_if_started", consume)

    with pytest.raises(RuntimeError, match="consumption boundary observed"):
        player._session_tracker_tick()

    assert advance_lock.active is False


def test_session_tracker_discards_sample_for_replaced_playback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = {"url": "https://example.com/old.mp4", "history_id": "old", "started": 1}
    new = {
        "url": "https://example.com/new.mp4",
        "history_id": "new",
        "started": 2,
        "resume_pos": 0.0,
    }
    monkeypatch.setattr(player.state, "NOW_PLAYING", old, raising=False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player, "_is_playing", lambda: True)

    def sample(props):
        player.state.NOW_PLAYING = new
        return {
            "time-pos": 598.0,
            "duration": 600.0,
            "pause": False,
            "playlist-pos": 0,
            "playlist-count": 1,
            "path": old["url"],
            "core-idle": False,
            "eof-reached": False,
        }

    monkeypatch.setattr(player, "mpv_get_many", sample)
    monkeypatch.setattr(player, "_consume_mpv_queued_next_if_started", lambda props: False)
    monkeypatch.setattr(
        player.state,
        "update_session",
        lambda **values: (_ for _ in ()).throw(AssertionError(f"stale publication: {values}")),
    )

    player._session_tracker_tick()

    assert player.state.NOW_PLAYING == new


def test_restart_current_keeps_playback_when_bot_check_blocks_resolve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    toasts: list[str] = []
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(
        player.state,
        "NOW_PLAYING",
        {"url": "https://www.youtube.com/watch?v=current", "title": "Current Video"},
        raising=False,
    )
    monkeypatch.setattr(player, "_notify_bot_check_toast", lambda text: toasts.append(text))

    def fake_resolve(url):
        raise player.YouTubeBotCheckError(
            status_code=400,
            detail="yt-dlp failed: YouTube requires anti-bot verification/cookies.",
        )

    monkeypatch.setattr(player, "resolve_streams", fake_resolve)
    monkeypatch.setattr(
        player,
        "stop_mpv",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("must not stop playback when resolve fails")
        ),
    )
    monkeypatch.setattr(
        player,
        "play_item",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("must not replay when resolve fails")
        ),
    )

    assert player.restart_current() is None
    assert len(toasts) == 1
    assert "bot check" in toasts[0].lower()
    assert "Current Video" in toasts[0]


def test_restart_current_resolves_before_stopping_and_reuses_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    played: list[dict] = []
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(
        player.state,
        "NOW_PLAYING",
        {"url": "https://www.youtube.com/watch?v=current", "title": "Current Video"},
        raising=False,
    )
    monkeypatch.setattr(
        player,
        "resolve_streams",
        lambda url: (
            calls.append("resolve"),
            ("https://stream.example/v", "https://stream.example/a"),
        )[1],
    )
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(player, "stop_mpv", lambda *args, **kwargs: calls.append("stop"))

    def fake_play(item, **kwargs):
        calls.append("play")
        played.append(dict(item))
        return {"url": item["url"]}

    monkeypatch.setattr(player, "play_item", fake_play)

    now = player.restart_current()

    assert now == {"url": "https://www.youtube.com/watch?v=current"}
    # Resolve must complete before the running player is torn down.
    assert calls == ["resolve", "stop", "play"]
    assert played[0]["_resolved_stream"] == "https://stream.example/v"
    assert played[0]["_resolved_audio"] == "https://stream.example/a"
    assert played[0]["title"] == "Current Video"


def test_restart_current_non_youtube_does_not_preresolve(monkeypatch: pytest.MonkeyPatch) -> None:
    played: list[object] = []
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(
        player.state,
        "NOW_PLAYING",
        {"url": "https://example.com/movie.mp4", "title": "Movie"},
        raising=False,
    )
    monkeypatch.setattr(
        player,
        "resolve_streams",
        lambda url: (_ for _ in ()).throw(
            AssertionError("non-YouTube restart must not pre-resolve")
        ),
    )
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(player, "stop_mpv", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        player,
        "play_item",
        lambda target, **kwargs: played.append(target) or {"url": "https://example.com/movie.mp4"},
    )

    assert player.restart_current() == {"url": "https://example.com/movie.mp4"}
    assert played == ["https://example.com/movie.mp4"]


def test_restart_current_reresolves_plex_from_durable_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    played: list[dict[str, object]] = []
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(
        player.state,
        "NOW_PLAYING",
        {
            "input": "http://127.0.0.1:8787/plex/stream/old-session",
            "url": "http://127.0.0.1:8787/plex/stream/old-session",
            "title": "Plex Movie",
            "provider": "plex",
            "plex_item_id": "opaque-item-ref",
            "plex_part_id": "opaque-part-ref",
            "_resolved_stream": "http://127.0.0.1:8787/plex/stream/old-session",
            "http_headers": {"X-Plex-Token": "secret"},
        },
        raising=False,
    )
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(player, "mpv_get", lambda prop: 42.5)
    monkeypatch.setattr(
        player,
        "stop_mpv",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("Plex must resolve its replacement before stopping")
        ),
    )

    def fake_play(item, **kwargs):
        played.append({"item": dict(item), **kwargs})
        return {"provider": "plex", "plex_item_id": item["plex_item_id"]}

    monkeypatch.setattr(player, "play_item", fake_play)

    result = player.restart_current()

    assert result == {"provider": "plex", "plex_item_id": "opaque-item-ref"}
    assert played[0]["item"]["provider"] == "plex"
    assert played[0]["item"]["plex_item_id"] == "opaque-item-ref"
    assert played[0]["item"]["plex_part_id"] == "opaque-part-ref"
    assert played[0]["item"]["url"] == "https://plex.invalid/item"
    assert "_resolved_stream" not in played[0]["item"]
    assert "http_headers" not in played[0]["item"]
    assert played[0]["start_pos"] == 42.5


def test_resolved_media_wait_honors_extractor_availability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slept: list[float] = []
    monkeypatch.setattr(player.time, "time", lambda: 1000.4)
    _patch_thread_local_sleep(monkeypatch, lambda seconds: slept.append(seconds))

    player._wait_for_resolved_media_availability({"_playback_available_at": 1004.0})

    assert slept == [pytest.approx(4.2)]


def test_resolved_media_wait_ignores_expired_or_invalid_availability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slept: list[float] = []
    monkeypatch.setattr(player.time, "time", lambda: 1000.4)
    _patch_thread_local_sleep(monkeypatch, lambda seconds: slept.append(seconds))

    player._wait_for_resolved_media_availability({"_resolved_available_at": 999.0})
    player._wait_for_resolved_media_availability({"_resolved_available_at": "invalid"})

    assert slept == []


def test_playback_start_watchdog_aborts_stream_that_never_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from relaytv_app import playback_service

    toasts: list[str] = []
    stops: list[list] = []
    ended: list[str] = []

    class _SyncThread:
        def __init__(self, target=None, daemon=None, **kwargs):
            self._target = target

        def start(self) -> None:
            self._target()

    now_item = {
        "url": "https://www.youtube.com/watch?v=stuck",
        "title": "Stuck Stream",
        "history_id": "h-stuck",
        "started": 1234,
    }
    monkeypatch.setenv("RELAYTV_PLAYBACK_START_TIMEOUT_SEC", "0.2")
    monkeypatch.setattr(player.state, "NOW_PLAYING", dict(now_item), raising=False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player.threading, "Thread", _SyncThread)
    monkeypatch.setattr(player, "_playback_runtime_started", lambda: False)
    monkeypatch.setattr(player, "_notify_warn_toast", lambda text: toasts.append(text))
    monkeypatch.setattr(player, "mpv_command", lambda cmd: stops.append(list(cmd)))
    monkeypatch.setattr(
        playback_service, "natural_end", lambda: ended.append("natural_end") or "idle"
    )

    player._arm_playback_start_watchdog(now_item)

    assert len(toasts) == 1
    assert "Can't start stream" in toasts[0]
    assert "Stuck Stream" in toasts[0]
    assert ["stop"] in stops
    assert ended == ["natural_end"]


def test_playback_runtime_started_uses_live_ipc_not_stale_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The previous media's cached time-pos must not count as "started" while
    # the new stream is stuck loading.
    monkeypatch.setattr(player, "mpv_command", lambda cmd: {"error": "property unavailable"})
    monkeypatch.setattr(
        player,
        "qt_shell_runtime_telemetry",
        lambda **kwargs: {"mpv_runtime_playback_started": False, "mpv_runtime_time_pos": None},
    )
    assert player._playback_runtime_started() is False

    monkeypatch.setattr(player, "mpv_command", lambda cmd: {"error": "success", "data": 12.5})
    assert player._playback_runtime_started() is True


def test_playback_start_watchdog_noop_once_playback_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    from relaytv_app import playback_service

    toasts: list[str] = []
    ended: list[str] = []

    class _SyncThread:
        def __init__(self, target=None, daemon=None, **kwargs):
            self._target = target

        def start(self) -> None:
            self._target()

    now_item = {
        "url": "https://www.youtube.com/watch?v=fine",
        "title": "Working Stream",
        "history_id": "h-fine",
        "started": 1234,
    }
    monkeypatch.setenv("RELAYTV_PLAYBACK_START_TIMEOUT_SEC", "0.2")
    monkeypatch.setattr(player.state, "NOW_PLAYING", dict(now_item), raising=False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player.threading, "Thread", _SyncThread)
    monkeypatch.setattr(player, "_playback_runtime_started", lambda: True)
    monkeypatch.setattr(player, "_notify_warn_toast", lambda text: toasts.append(text))
    monkeypatch.setattr(
        playback_service, "natural_end", lambda: ended.append("natural_end") or "idle"
    )

    player._arm_playback_start_watchdog(now_item)

    assert toasts == []
    assert ended == []


def test_closed_session_does_not_prime_mpv_up_next(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(player.state, "SESSION_STATE", "closed", raising=False)
    monkeypatch.setattr(
        player.state,
        "QUEUE",
        [{"url": "https://www.youtube.com/watch?v=queued", "title": "Queued"}],
        raising=False,
    )
    monkeypatch.setattr(player, "_is_playing", lambda: True)
    monkeypatch.setattr(
        player,
        "mpv_command",
        lambda command: (_ for _ in ()).throw(
            AssertionError(f"closed session must not prime mpv queue: {command!r}")
        ),
    )

    assert player._prime_mpv_up_next_from_queue(force=True) is False


def test_session_tracker_does_not_reopen_closed_session(monkeypatch: pytest.MonkeyPatch) -> None:
    reset_calls: list[bool] = []

    monkeypatch.setattr(player.state, "SESSION_STATE", "closed", raising=False)
    monkeypatch.setattr(
        player.state,
        "NOW_PLAYING",
        {"url": "https://example.com/jellyfin.mp4", "title": "Closed Jellyfin", "closed": True},
        raising=False,
    )
    monkeypatch.setattr(player, "_is_playing", lambda: True)
    monkeypatch.setattr(player, "_reset_mpv_up_next_state", lambda: reset_calls.append(True))
    monkeypatch.setattr(
        player,
        "mpv_get_many",
        lambda props: (_ for _ in ()).throw(
            AssertionError("closed session tracker must not sample runtime")
        ),
    )
    monkeypatch.setattr(
        player.state,
        "set_session_state",
        lambda value: (_ for _ in ()).throw(
            AssertionError(f"closed session must not become {value!r}")
        ),
    )
    monkeypatch.setattr(
        player,
        "_prime_mpv_up_next_from_queue",
        lambda force=False: (_ for _ in ()).throw(
            AssertionError("closed session must not prime up-next")
        ),
    )

    player._session_tracker_tick()

    assert reset_calls == [True]
    assert player.state.SESSION_STATE == "closed"


def test_play_item_reuses_fresh_resolved_stream_without_ytdlp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start_calls: list[dict[str, object]] = []
    session_updates: list[dict[str, object]] = []
    events: list[object] = []

    monkeypatch.setattr(player, "update_history_progress", lambda *a, **k: None)
    monkeypatch.setattr(player, "_mark_playback_transition", lambda *a, **k: None)
    monkeypatch.setattr(player, "cec_auto_on_switch", lambda cec: False)
    monkeypatch.setattr(
        player,
        "_load_stream_in_existing_mpv",
        lambda *a, **k: events.append("load") or False,
    )

    def start_mpv(stream_url, audio_url=None, start_pos=None):
        events.append("start")
        start_calls.append({"stream": stream_url, "audio": audio_url, "start_pos": start_pos})

    monkeypatch.setattr(
        player,
        "start_mpv",
        start_mpv,
    )
    monkeypatch.setattr(player, "mpv_set", lambda *a, **k: None)
    monkeypatch.setattr(player, "_add_history_entry", lambda now: None)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda force=False: False)
    monkeypatch.setattr(player.state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(player.state, "get_tv_state", lambda: {})
    monkeypatch.setattr(
        player.state, "update_session", lambda **values: session_updates.append(values) or True
    )
    monkeypatch.setattr(
        player,
        "resolve_streams",
        lambda url: (_ for _ in ()).throw(AssertionError("yt-dlp should not run")),
    )
    monkeypatch.setattr(player.time, "time", lambda: 1000.0)
    _patch_thread_local_sleep(
        monkeypatch,
        lambda seconds: events.append(("sleep", seconds)),
    )

    now = player.play_item(
        {
            "url": "https://youtube.com/watch?v=abc",
            "title": "Cached clip",
            "provider": "youtube",
            "resume_pos": 42.5,
            "_resolved_source_url": "https://youtube.com/watch?v=abc",
            "_resolved_stream": "https://video.example/resolved.mp4",
            "_resolved_audio": "https://audio.example/resolved.m4a",
            "_resolved_at": 999.0,
            "_resolved_available_at": 1004.0,
        },
        use_resolver=True,
        cec=False,
        clear_queue=False,
        mode="resume",
        start_pos=42.5,
    )

    assert start_calls == [
        {
            "stream": "https://video.example/resolved.mp4",
            "audio": "https://audio.example/resolved.m4a",
            "start_pos": 42.5,
        }
    ]
    assert now["stream"] == "https://video.example/resolved.mp4"
    assert now["_resolved_stream"] == "https://video.example/resolved.mp4"
    assert len(session_updates) == 1
    assert session_updates[0]["now_playing"]["_resolved_at"] == 999.0
    assert session_updates[0]["session_state"] == "playing"
    assert session_updates[0]["pause_reason"] is None
    assert session_updates[0]["session_position"] == 42.5
    assert events[0] == ("sleep", pytest.approx(4.2))
    assert events[1] == "load"
    assert events[-1] == "start"


@pytest.mark.parametrize(
    ("provider_name", "url", "raw_options"),
    [
        (
            "youtube",
            "https://youtube.com/watch?v=live1",
            "cookies=/data/cookies.txt,js-runtimes=deno",
        ),
        (
            "rumble",
            "https://rumble.com/v1abcd-live.html",
            "impersonate=chrome",
        ),
    ],
)
def test_play_item_forwards_live_ytdl_handoff_without_caching_page_url(
    monkeypatch: pytest.MonkeyPatch,
    provider_name: str,
    url: str,
    raw_options: str,
) -> None:
    load_calls: list[dict[str, object]] = []
    start_calls: list[dict[str, object]] = []
    resolve_calls: list[str] = []

    monkeypatch.setattr(player, "update_history_progress", lambda *a, **k: None)
    monkeypatch.setattr(player, "_mark_playback_transition", lambda *a, **k: None)
    monkeypatch.setattr(player, "cec_auto_on_switch", lambda cec: False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(
        player,
        "_load_stream_in_existing_mpv",
        lambda stream_url, audio_url=None, start_pos=None, **kwargs: (
            load_calls.append(
                {
                    "stream": stream_url,
                    "audio": audio_url,
                    "start_pos": start_pos,
                    **kwargs,
                }
            )
            or False
        ),
    )
    monkeypatch.setattr(
        player,
        "start_mpv",
        lambda stream_url, audio_url=None, start_pos=None, **kwargs: start_calls.append(
            {
                "stream": stream_url,
                "audio": audio_url,
                "start_pos": start_pos,
                **kwargs,
            }
        ),
    )
    monkeypatch.setattr(player, "_add_history_entry", lambda now: None)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda force=False: False)
    monkeypatch.setattr(player.state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(player.state, "get_tv_state", lambda: {})
    monkeypatch.setattr(player.state, "set_now_playing", lambda value: None)
    monkeypatch.setattr(player.state, "set_session_state", lambda value: None)
    monkeypatch.setattr(player.state, "set_pause_reason", lambda value: None)
    monkeypatch.setattr(player.state, "set_session_position", lambda value: None)
    monkeypatch.setattr(
        player,
        "resolve_streams",
        lambda requested_url: (
            resolve_calls.append(requested_url)
            or resolver.ResolvedStreams(
                stream=requested_url,
                transport="mpv_ytdl",
                ytdl_format="best",
                ytdl_raw_options=raw_options,
                live_status="is_live",
            )
        ),
    )

    now = player.play_item(
        {"url": url, "title": "Live stream", "provider": provider_name, "is_live": True},
        use_resolver=True,
        cec=False,
        clear_queue=False,
        mode="play",
    )

    expected_handoff = {
        "stream": url,
        "audio": None,
        "start_pos": None,
        "ytdl_format_override": "best",
        "ytdl_raw_options_override": raw_options,
    }
    assert resolve_calls == [url]
    assert load_calls == [expected_handoff]
    assert start_calls == [expected_handoff]
    assert now["stream"] == url
    assert now["is_live"] is True
    assert "_resolved_stream" not in now


def test_persistable_history_item_keeps_resolved_stream_hint() -> None:
    item = {
        "url": "https://youtube.com/watch?v=abc",
        "title": "Cached clip",
        "provider": "youtube",
        "resume_pos": 42.5,
        "_resolved_source_url": "https://youtube.com/watch?v=abc",
        "_resolved_stream": "https://video.example/resolved.mp4",
        "_resolved_audio": "https://audio.example/resolved.m4a",
        "_resolved_at": 999.0,
    }

    out = routes.state._persistable_history_item(item)

    assert out["_resolved_source_url"] == item["_resolved_source_url"]
    assert out["_resolved_stream"] == item["_resolved_stream"]
    assert out["_resolved_audio"] == item["_resolved_audio"]
    assert out["_resolved_at"] == 999.0


def test_playback_state_keeps_idle_non_playing_during_natural_idle_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(routes.state, "SESSION_STATE", "idle", raising=False)
    monkeypatch.setattr(routes.state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(routes.state, "QUEUE", [], raising=False)
    monkeypatch.setattr(routes.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(routes.player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "natural_idle_reset_holding", lambda: True)
    monkeypatch.setattr(
        routes.player,
        "qt_shell_runtime_telemetry",
        lambda **_: {
            "selected": True,
            "available": True,
            "freshness": "fresh",
            "mpv_runtime_playback_active": True,
        },
    )
    monkeypatch.setattr(
        routes.state,
        "update_playback_runtime_state",
        lambda next_state, reason="": {
            "playback_runtime_state": next_state,
            "playback_runtime_state_reason": reason,
            "playback_runtime_previous_state": "playing",
            "playback_runtime_previous_reason": "runtime_active",
            "playback_runtime_state_since_unix": 1000.0,
            "playback_runtime_last_transition_unix": 1000.0,
            "playback_runtime_time_in_state_sec": 0.0,
        },
    )

    payload = routes.playback_state()

    assert payload["state"] == "idle"
    assert payload["playing"] is False
    assert payload["has_now_playing"] is False


def test_playback_state_exposes_transition_during_manual_play_handoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(routes.state, "SESSION_STATE", "idle", raising=False)
    monkeypatch.setattr(routes.state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(routes.state, "QUEUE", [], raising=False)
    monkeypatch.setattr(routes.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(routes.player, "playback_transitioning", lambda: True)
    monkeypatch.setattr(routes.player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "natural_idle_reset_holding", lambda: False)
    monkeypatch.setattr(
        routes.player, "qt_shell_runtime_telemetry", lambda **_: {"selected": False}
    )
    monkeypatch.setattr(
        routes.state,
        "update_playback_runtime_state",
        lambda next_state, reason="": {
            "playback_runtime_state": next_state,
            "playback_runtime_state_reason": reason,
        },
    )

    payload = routes.playback_state()

    assert payload["transition_in_progress"] is True
    assert payload["transitioning_between_items"] is True
    assert payload["playback_runtime_state"] == "buffering"


def test_resume_clear_sets_explicit_stop_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    stop_calls: list[bool] = []
    persisted: list[str] = []

    monkeypatch.setattr(routes.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(routes, "_idle_visual_surface_enabled_for_player", lambda: False)
    # Model a completed stop. No real display or in-flight load should cause
    # clear_session to perform a second teardown.
    monkeypatch.setattr(routes.player, "has_uncommitted_playback_load", lambda: False)
    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    monkeypatch.setattr(routes, "_ensure_notification_surface", lambda **kw: None)
    monkeypatch.setattr(routes.player, "stop_mpv", lambda *, restart_splash: stop_calls.append(restart_splash))
    monkeypatch.setattr(routes.state, "set_now_playing", lambda value: None)
    monkeypatch.setattr(routes.state, "set_session_position", lambda value: None)
    monkeypatch.setattr(routes.state, "set_session_state", lambda value: None)
    monkeypatch.setattr(routes.state, "persist_queue", lambda: persisted.append("persist"))

    response = routes.clear_resumable_session()

    assert response == {"status": "cleared", "resume_available": False}
    assert stop_calls == [False]
    assert persisted == ["persist"]
    assert routes.state.AUTO_NEXT_SUPPRESS_UNTIL > routes.time.time() + 3600.0


def test_seek_routes_set_extended_transition_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    marked: list[float] = []

    monkeypatch.setattr(routes.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(
        routes.player,
        "_mark_playback_transition",
        lambda sec=None: marked.append(float(sec or 0.0)),
    )
    monkeypatch.setattr(routes.player, "_qt_shell_runtime_accepts_mpv_commands", lambda: False)
    monkeypatch.setattr(
        routes.player, "mpv_command", lambda cmd: {"error": "success", "request_id": "seek-ok"}
    )

    seek_resp = routes.seek(routes.SeekReq(sec=30))
    seek_abs_resp = routes.seek_abs(routes.SeekAbsReq(sec=120))

    assert seek_resp["ok"] is True
    assert seek_abs_resp["ok"] is True
    assert marked == [6.0, 6.0]
    assert routes.state.AUTO_NEXT_SUPPRESS_UNTIL > routes.time.time() + 5.0


def test_plex_conversion_seek_restarts_at_requested_offset_and_keeps_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current = {
        "url": "http://127.0.0.1:8787/plex/stream/temporary-stream",
        "stream": "http://127.0.0.1:8787/plex/stream/temporary-stream",
        "title": "A Movie",
        "provider": "plex",
        "plex_item_id": "opaque-item",
        "plex_audio_id": "opaque-audio",
        "plex_stream_mode": "transcode",
        "duration_sec": 300.0,
    }
    calls: list[tuple[dict, dict]] = []
    monkeypatch.setattr(routes.state, "NOW_PLAYING", current, raising=False)
    monkeypatch.setattr(routes.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(
        routes.player,
        "mpv_get_many",
        lambda _props: {
            "time-pos": 90.0,
            "duration": 300.0,
            "pause": False,
        },
    )
    monkeypatch.setattr(
        routes.playback_service,
        "play_now",
        lambda item, **kwargs: calls.append((dict(item), dict(kwargs))) or dict(item),
    )
    monkeypatch.setattr(
        routes.player,
        "mpv_command",
        lambda _command: (_ for _ in ()).throw(AssertionError("mpv seek must not be used")),
    )

    relative = routes.seek(routes.SeekReq(sec=30))
    absolute = routes.seek_abs(routes.SeekAbsReq(sec=999))

    assert relative["ack_reason"] == "playback_restarted"
    assert absolute["ack_reason"] == "playback_restarted"
    assert [call[1]["start_pos"] for call in calls] == [120.0, 300.0]
    assert all(call[1]["clear_queue"] is False for call in calls)
    assert all(call[1]["mode"] == "plex_seek" for call in calls)
    assert all(call[0]["plex_item_id"] == "opaque-item" for call in calls)
    assert all(call[0]["plex_audio_id"] == "opaque-audio" for call in calls)


def test_plex_conversion_position_projects_server_offset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        routes.state,
        "NOW_PLAYING",
        {
            "provider": "plex",
            "plex_stream_mode": "transcode",
            "_playback_started_pos": 60.0,
            "duration_sec": 300.0,
        },
        raising=False,
    )
    snap = {"mpv_runtime_time_pos": 5.0, "mpv_runtime_duration": 300.0, "mpv_runtime_paused": False}
    monkeypatch.setattr(routes.player, "_qt_shell_runtime_read", lambda: (snap, 0.01, "ok"))

    assert routes.player.mpv_get("time-pos") == 65.0
    assert routes.player.mpv_get_many(["time-pos", "duration", "pause"]) == {
        "time-pos": 65.0,
        "duration": 300.0,
        "pause": False,
    }


def test_direct_plex_seek_keeps_existing_player_control_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[list[object]] = []
    monkeypatch.setattr(
        routes.state,
        "NOW_PLAYING",
        {
            "provider": "plex",
            "plex_item_id": "opaque-item",
            "plex_stream_mode": "direct",
        },
        raising=False,
    )
    monkeypatch.setattr(routes.player, "_qt_shell_runtime_accepts_mpv_commands", lambda: False)
    monkeypatch.setattr(
        routes.player,
        "mpv_command",
        lambda command: commands.append(list(command)) or {"error": "success"},
    )

    routes.seek_abs(routes.SeekAbsReq(sec=45))

    assert commands == [["seek", 45.0, "absolute"]]


def test_paused_plex_conversion_seek_restores_pause_after_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pause_calls: list[tuple[str, bool]] = []
    state_calls: list[bool] = []
    monkeypatch.setattr(
        routes.state,
        "NOW_PLAYING",
        {
            "provider": "plex",
            "plex_item_id": "opaque-item",
            "plex_stream_mode": "remux",
            "duration_sec": 300.0,
        },
        raising=False,
    )
    monkeypatch.setattr(routes.state, "SESSION_STATE", "paused", raising=False)
    monkeypatch.setattr(
        routes.player,
        "mpv_get_many",
        lambda _props: {
            "time-pos": 90.0,
            "duration": 300.0,
            "pause": True,
        },
    )
    monkeypatch.setattr(
        routes.playback_service,
        "play_now",
        lambda item, **_kwargs: dict(item),
    )
    monkeypatch.setattr(
        routes.player,
        "mpv_set_result",
        lambda prop, value: pause_calls.append((prop, bool(value))) or {"error": "success"},
    )
    monkeypatch.setattr(
        routes.playback_service,
        "mark_paused",
        lambda paused: state_calls.append(bool(paused)),
    )

    result = routes.playback_service.seek_plex_conversion(target_sec=180.0)

    assert result is not None
    assert result["position"] == 180.0
    assert pause_calls == [("pause", True)]
    assert state_calls == [True]


def test_pause_timeout_is_tolerated_when_runtime_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        player,
        "mpv_command",
        lambda cmd_list: {
            "error": "timeout_or_unavailable",
            "request_id": "qtctl-pause-timeout",
            "ack_observed": False,
            "ack_reason": "timeout_or_unavailable",
        },
    )
    monkeypatch.setattr(
        player,
        "qt_shell_runtime_telemetry",
        lambda max_age_sec=3.0: {"alive": True},
    )
    monkeypatch.setattr(player, "_MPV_PROP_CACHE", {}, raising=False)
    monkeypatch.setattr(player, "_MPV_PROP_CACHE_TS", 0.0, raising=False)

    result = player.mpv_set_result("pause", True)

    assert result["error"] == "success"
    assert result["request_id"] == "qtctl-pause-timeout"
    assert result["ack_observed"] is False
    assert result["ack_reason"] == "control_pending"
    assert player._MPV_PROP_CACHE["pause"] is True


def test_stop_mpv_persists_live_runtime_volume(monkeypatch: pytest.MonkeyPatch) -> None:
    observed: dict[str, object] = {}

    monkeypatch.setattr(player, "mpv_get", lambda prop: 73.0 if prop == "volume" else None)
    monkeypatch.setattr(player, "_stop_qt_shell", lambda: observed.setdefault("stop_called", True))
    monkeypatch.setattr(
        player, "_reset_mpv_up_next_state", lambda: observed.setdefault("reset_called", True)
    )
    monkeypatch.setattr(
        player, "_cleanup_ipc_socket", lambda: observed.setdefault("cleanup_called", True)
    )
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(
        player, "start_splash_screen", lambda: observed.setdefault("splash_called", True)
    )
    monkeypatch.setattr(
        player.state, "update_settings", lambda patch: observed.setdefault("patch", dict(patch))
    )
    monkeypatch.setattr(player, "MPV_PROC", None)

    player.stop_mpv()

    assert observed["patch"] == {"volume": 73.0}
    assert observed["stop_called"] is True


def test_stop_mpv_ignores_invalid_runtime_volume(monkeypatch: pytest.MonkeyPatch) -> None:
    observed: dict[str, object] = {}

    monkeypatch.setattr(player, "mpv_get", lambda prop: "not-a-number")
    monkeypatch.setattr(player, "_stop_qt_shell", lambda: observed.setdefault("stop_called", True))
    monkeypatch.setattr(player, "_reset_mpv_up_next_state", lambda: None)
    monkeypatch.setattr(player, "_cleanup_ipc_socket", lambda: None)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(player, "start_splash_screen", lambda: None)
    monkeypatch.setattr(
        player.state, "update_settings", lambda patch: observed.setdefault("patch", dict(patch))
    )
    monkeypatch.setattr(player, "MPV_PROC", None)

    player.stop_mpv()

    assert "patch" not in observed
    assert observed["stop_called"] is True


def test_restart_current_ignores_closed_resumable_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(player.state, "SESSION_STATE", "closed", raising=False)
    monkeypatch.setattr(
        player.state,
        "NOW_PLAYING",
        {
            "url": "https://example.com/closed.mp4",
            "closed": True,
            "resume_pos": 42.0,
        },
        raising=False,
    )
    monkeypatch.setattr(
        player,
        "play_item",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("closed session must not replay")
        ),
    )
    monkeypatch.setattr(
        player,
        "stop_mpv",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("closed session must not stop/restart runtime")
        ),
    )

    assert player.restart_current() is None


# --- playback failure visibility ---------------------------------------------


def test_mpv_failure_reason_is_extracted_and_redacted(monkeypatch, tmp_path) -> None:
    """mpv runs with --no-terminal, so its log is the only place this exists."""
    from relaytv_app import player

    log = tmp_path / "mpv.log"
    log.write_text(
        "[   0.10][v][cplayer] Starting playback...\n"
        "[  19.85][w][ffmpeg] https: HTTP error 403 Forbidden\n"
        "[  19.85][e][stream] Failed to open https://rr2---sn-x.googlevideo.com/videoplayback?sig=SECRET.\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MPV_LOG_FILE", str(log))

    reason = player.read_mpv_failure_reason()

    assert "Failed to open" in reason
    assert "SECRET" not in reason, "a signed stream URL leaked into the log line"
    assert "<url>" in reason


def test_a_failed_play_records_a_reason_and_a_finished_one_clears_it(monkeypatch, tmp_path) -> None:
    from relaytv_app import player

    log = tmp_path / "mpv.log"
    log.write_text("[ 19.85][e][stream] Failed to open http://x/y.\n", encoding="utf-8")
    monkeypatch.setenv("MPV_LOG_FILE", str(log))

    player.set_last_playback_error(None)
    player.note_playback_failure_if_no_progress({"title": "Something", "resume_pos": 0.0})
    assert "Failed to open" in (player.last_playback_error() or "")

    # An item that actually played is not a failure, whatever the log still holds.
    player.note_playback_failure_if_no_progress({"title": "Something", "resume_pos": 240.0})
    assert player.last_playback_error() is None


def test_idle_without_an_item_does_not_inherit_an_mpv_startup_error(
    monkeypatch,
    tmp_path,
) -> None:
    """An idle runtime has no playback attempt to which a log line can belong."""
    from relaytv_app import player

    log = tmp_path / "mpv.log"
    log.write_text(
        "[ 0.10][e][cplayer] Error opening/initializing the VO window.\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MPV_LOG_FILE", str(log))
    monkeypatch.setattr(player, "_PLAYBACK_LOG_OFFSET", 0, raising=False)
    monkeypatch.setattr(player, "_PLAYBACK_STARTED_POS", 0.0, raising=False)
    player.set_last_playback_error(None)

    assert player.note_playback_failure_if_no_progress(None) == ""
    assert player.last_playback_error() is None


def test_a_failed_resume_still_reports_its_reason(monkeypatch, tmp_path) -> None:
    """resume_pos holds the live position, not progress since the start.

    An item resumed at five minutes already reads as five minutes of progress,
    so a resumed stream that dies instantly used to look like a completed play
    and report nothing — the exact case this diagnostic exists for.
    """
    from relaytv_app import player

    log = tmp_path / "mpv.log"
    log.write_text("", encoding="utf-8")
    monkeypatch.setenv("MPV_LOG_FILE", str(log))

    player.note_playback_started(300.0)  # resumed five minutes in
    # mpv writes its error after the play begins, which is the real ordering.
    with open(log, "a", encoding="utf-8") as handle:
        handle.write("[ 19.85][e][stream] Failed to open http://x/y.\n")
    player.note_playback_failure_if_no_progress({"title": "Resumed", "resume_pos": 300.0})
    assert "Failed to open" in (player.last_playback_error() or "")

    # Real progress from that same resume point is not a failure.
    player.note_playback_started(300.0)
    with open(log, "a", encoding="utf-8") as handle:
        handle.write("[ 25.00][e][stream] Failed to open http://x/y.\n")
    player.note_playback_failure_if_no_progress({"title": "Resumed", "resume_pos": 340.0})
    assert player.last_playback_error() is None


def test_a_stale_error_is_not_blamed_on_a_later_item(monkeypatch, tmp_path) -> None:
    """The log is cumulative; the diagnostic must not be.

    A short clip that ends quietly after an earlier 403 would otherwise inherit
    that 403, and /status would name the wrong item.
    """
    from relaytv_app import player

    log = tmp_path / "mpv.log"
    monkeypatch.setenv("MPV_LOG_FILE", str(log))
    log.write_text("[ 19.85][e][stream] Failed to open http://old/item.\n", encoding="utf-8")

    # A new play starts; everything above belongs to the previous item.
    player.note_playback_started(0.0)
    player.note_playback_failure_if_no_progress({"title": "Short clip", "resume_pos": 0.5})

    assert player.last_playback_error() is None, "an earlier item's failure was reused"


def test_a_rotated_log_does_not_hide_the_current_failure(monkeypatch, tmp_path) -> None:
    """Rotation restarts the file at zero, so a saved offset would skip past it."""
    from relaytv_app import player

    log = tmp_path / "mpv.log"
    monkeypatch.setenv("MPV_LOG_FILE", str(log))
    log.write_text("x" * 5000, encoding="utf-8")

    player.note_playback_started(0.0)  # offset recorded at 5000
    log.write_text("[ 1.00][e][stream] Failed to open http://x/y.\n", encoding="utf-8")  # rotated

    player.note_playback_failure_if_no_progress({"title": "After rotate", "resume_pos": 0.0})
    assert "Failed to open" in (player.last_playback_error() or "")


def test_every_mpv_backend_writes_the_diagnostic_log(monkeypatch) -> None:
    """The mpv and Qt external_mpv backends launch through _build_mpv_args.

    Gating the log on debug there left last_playback_error reading a file those
    backends never create, despite the feature claiming to explain any failure.
    """
    from relaytv_app import player

    monkeypatch.delenv("MPV_LOG_FILE", raising=False)
    monkeypatch.delenv("RELAYTV_DEBUG", raising=False)
    monkeypatch.delenv("MPV_DEBUG", raising=False)

    args = player._build_mpv_args("http://example.com/video.mp4", None, "play")
    joined = " ".join(args)
    assert "--log-file=" in joined, "no mpv log outside debug: failures would be unexplained"


def test_the_reader_follows_an_operator_log_file_override(monkeypatch) -> None:
    """The builders skip their own --log-file when an operator supplies one.

    If the reader keeps opening /tmp/mpv.log it reports nothing, or a stale
    reason from a different backend, on exactly those devices.
    """
    from relaytv_app import player

    monkeypatch.delenv("MPV_LOG_FILE", raising=False)
    for name in player._MPV_ARG_ENV_VARS:
        monkeypatch.delenv(name, raising=False)

    assert player._mpv_log_path() == "/tmp/mpv.log"

    monkeypatch.setenv(
        "RELAYTV_QT_SHELL_MPV_ARGS", "--gpu-api=opengl --log-file=/data/mpv-custom.log"
    )
    assert player._mpv_log_path() == "/data/mpv-custom.log"

    # The separated form too, and MPV_LOG_FILE still wins when both are set.
    monkeypatch.delenv("RELAYTV_QT_SHELL_MPV_ARGS")
    monkeypatch.setenv("MPV_ARGS", "--log-file /var/log/mpv.log")
    assert player._mpv_log_path() == "/var/log/mpv.log"
    monkeypatch.setenv("MPV_LOG_FILE", "/explicit.log")
    assert player._mpv_log_path() == "/explicit.log"


def test_format_mpv_lang_list() -> None:
    assert player._format_mpv_lang_list("") == ""
    assert player._format_mpv_lang_list("eng") == "eng,en"
    assert player._format_mpv_lang_list("en") == "en,eng"
    assert player._format_mpv_lang_list("jpn,eng") == "jpn,ja,eng,en"
    assert player._format_mpv_lang_list("en-US") == "en-us,en,eng"
    assert player._format_mpv_lang_list("spa; eng") == "spa,es,eng,en"


def test_build_mpv_args_audio_sub_languages(monkeypatch) -> None:
    monkeypatch.setattr(state, "get_now_playing", lambda: None)
    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {"audio_lang": "eng", "jellyfin_audio_lang": "spa", "sub_lang": "off"},
    )
    args = player._build_mpv_args("http://example.com/stream.mkv", None, mode="x11")
    assert "--alang=eng,en" in args
    assert "--sid=no" in args

    monkeypatch.setattr(
        state, "get_settings", lambda: {"audio_lang": "jpn", "sub_lang": "eng"}
    )
    args_sub = player._build_mpv_args("http://example.com/stream.mkv", None, mode="x11")
    assert "--alang=jpn,ja" in args_sub
    assert "--slang=eng,en" in args_sub

    # Jellyfin streams honor jellyfin_audio_lang / jellyfin_sub_lang overrides.
    monkeypatch.setattr(state, "get_now_playing", lambda: {"provider": "jellyfin"})
    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {"audio_lang": "en", "jellyfin_audio_lang": "jpn", "sub_lang": "eng"},
    )
    args_jf = player._build_mpv_args("http://example.com/stream.mkv", None, mode="x11")
    assert "--alang=jpn,ja" in args_jf
    assert "--slang=eng,en" in args_jf


def test_apply_startup_mpv_runtime_settings(monkeypatch) -> None:
    calls: list[tuple[str, object]] = []
    monkeypatch.setattr(state, "get_now_playing", lambda: None)
    monkeypatch.setattr(player, "mpv_set", lambda k, v: calls.append((k, v)))
    settings = {"audio_lang": "eng", "sub_lang": "off"}
    player._apply_startup_mpv_runtime_settings(settings)
    assert ("alang", "eng,en") in calls
    assert ("sid", "no") in calls


def test_restart_current_applies_video_mode_preserves_paused_state_and_protects_stop_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CORE-11: restart_current honors apply_mode, protects stop-to-play gap, and restores pause."""
    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {"video_mode": "x11"},
    )
    monkeypatch.setattr(state, "SESSION_STATE", "paused", raising=False)
    monkeypatch.setattr(state, "SESSION_PAUSE_REASON", "tv_standby", raising=False)
    monkeypatch.setattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(
        state,
        "NOW_PLAYING",
        {
            "input": "https://example.com/movie.mp4",
            "url": "https://example.com/movie.mp4",
            "title": "Paused Movie",
            "provider": "direct",
            "started": 777,
            "history_id": "hist-restart-11",
        },
        raising=False,
    )
    monkeypatch.setattr(state, "persist_session", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(player, "stop_splash_screen", lambda: None)
    monkeypatch.setattr(player, "wait_for_ipc_ready", lambda timeout=5.0: True)
    monkeypatch.setattr(player, "_video_output_healthy", lambda timeout=2.0: True)
    monkeypatch.setattr(player, "_apply_startup_mpv_runtime_settings", lambda *_a, **_k: None)
    monkeypatch.setattr(player, "_recover_audio_output_if_needed", lambda *_a, **_k: None)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda **_k: None)
    monkeypatch.setattr(player, "_arm_playback_start_watchdog", lambda *_a, **_k: None)
    monkeypatch.setattr(player, "update_history_progress", lambda *_a, **_k: None)
    monkeypatch.setattr(player, "_add_history_entry", lambda *_a, **_k: None)
    monkeypatch.setattr(
        player,
        "make_item",
        lambda url, **_kw: {"url": url, "title": "Paused Movie", "provider": "direct"},
    )

    player.claim_playback_intent()
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(
        player,
        "mpv_get",
        lambda prop: True if prop == "pause" else (48.0 if prop == "time-pos" else None),
    )

    gap_checks: list[tuple[bool, float]] = []
    spawned_modes: list[str] = []
    mpv_set_calls: list[tuple[str, object]] = []

    def spy_stop_mpv(**_kwargs) -> None:
        remaining_suppress = float(state.AUTO_NEXT_SUPPRESS_UNTIL or 0.0) - player.time.time()
        gap_checks.append((player.playback_transitioning(), remaining_suppress))

    class _FakeMpvProc:
        pid = 55111
        _rc = None

        def poll(self):
            return self._rc

        def terminate(self):
            self._rc = 0

        def kill(self):
            self._rc = -9

        def wait(self, timeout=None):
            del timeout
            if self._rc is None:
                self._rc = 0
            return self._rc

    monkeypatch.setattr(player, "stop_mpv", spy_stop_mpv)
    monkeypatch.setattr(player, "_load_stream_in_existing_mpv", lambda *_a, **_k: False)
    monkeypatch.setattr(
        player,
        "_build_mpv_args",
        lambda stream_url, audio_url, mode_to_use, **_kw: (
            spawned_modes.append(mode_to_use) or ["mpv", f"--mode={mode_to_use}", stream_url]
        ),
    )
    monkeypatch.setattr(player.subprocess, "Popen", lambda *_a, **_k: _FakeMpvProc())
    monkeypatch.setattr(
        player,
        "mpv_set",
        lambda prop, val: mpv_set_calls.append((prop, val)) or True,
    )

    # Register the original process before restart_current publishes the fake.
    monkeypatch.setattr(player, "MPV_PROC", None)
    restarted = player.restart_current(apply_mode="drm")
    assert isinstance(restarted, dict)
    assert gap_checks and gap_checks[0][0] is True, (
        "playback_transitioning() was False when stop_mpv ran"
    )
    assert gap_checks[0][1] > 5.0, (
        "auto-next was not suppressed before stop_mpv ran"
    )
    assert spawned_modes == ["drm"], (
        f"expected apply_mode='drm' to override settings video_mode='x11', got {spawned_modes}"
    )
    assert ("pause", True) in mpv_set_calls
    assert mpv_set_calls[-1] == ("pause", True)
    assert state.SESSION_STATE == "paused"
    assert state.get_pause_reason() == "tv_standby"


@pytest.mark.parametrize("end", ["stop", "replace", "launch_error", "early_exit", "death", "file_error"])
def test_qt_shell_token_pair_lifetime(monkeypatch, tmp_path, route_app, end):
    from pathlib import Path
    import shlex
    import stat
    import subprocess
    import sys
    from unittest.mock import Mock

    from relaytv_app import api_auth, qt_shell_app
    from relaytv_app.qt_shell_engine import SubprocessMpvEngine

    owner = "qt_shell"
    monkeypatch.setattr(api_auth, "_CONTROL_TOKENS", {})
    monkeypatch.setattr(api_auth, "_DISMISS_TOKENS", {})
    monkeypatch.setattr(player, "_DISMISS_DIRS", {})
    monkeypatch.setattr(player, "QT_SHELL_PROC", None)
    monkeypatch.setattr(player, "MPV_PROC", None)
    monkeypatch.setattr(player, "_drm_qt_enabled", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_supervisor_enabled", lambda: False)
    monkeypatch.setattr(player, "_QT_SHELL_SUPERVISOR_STATE", {})
    monkeypatch.setattr(player, "_effective_audio_device", lambda *args: "")
    monkeypatch.setattr(player, "_pi_hls_options", lambda settings: [])
    monkeypatch.setattr(player.video_profile, "verified_mpv_options", lambda: [])
    monkeypatch.setattr(player, "refresh_display_credentials", dict)
    monkeypatch.setattr(player.tempfile, "tempdir", str(tmp_path))
    # Prevent the orphan scan from targeting a real display on this host.
    monkeypatch.setattr(player.os, "readlink", Mock(side_effect=PermissionError))
    monkeypatch.setenv("RELAYTV_API_TOKEN", "operator-secret")
    client = TestClient(route_app, client=("127.0.0.1", 1234))
    real_popen = subprocess.Popen
    launches = []

    def launch(argv, *, env):
        args = qt_shell_app._parse_cli_args(argv[3:])
        dismiss, control = Path(args.dismiss_token_file), Path(args.control_token_file)
        assert dismiss != control and dismiss.parent == control.parent
        assert stat.S_IMODE(dismiss.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(dismiss.stat().st_mode) == stat.S_IMODE(control.stat().st_mode) == 0o600
        pair = (dismiss.read_text(), control.read_text())
        assert all(pair) and pair[0] != pair[1]
        assert pair == (api_auth.current_dismiss_token(owner), api_auth.current_control_token(owner))
        assert "RELAYTV_API_TOKEN" not in env
        assert all(value not in str((argv, env)) for value in pair)
        launches.append((control.parent, *pair))
        if end == "launch_error":
            raise OSError("failed to start")
        # Exercise the subprocess engine's real argv/env builder with the launch environment.
        child = Mock(return_value=Mock(**{"poll.return_value": None}))
        engine = SubprocessMpvEngine(
            wid=1, mpv_env=env, popen_factory=child, spawn_settle_sec=0,
            extra_args=shlex.split(env.get("RELAYTV_QT_SHELL_MPV_ARGS") or env.get("MPV_ARGS", "")),
            log_file=str(tmp_path / "mpv.log"),
        )
        engine.spawn("https://example.org/video")
        child.assert_called_once()
        for value in (*pair, str(control), str(dismiss)):
            assert value not in str(child.call_args)
        if end == "early_exit":
            return Mock(**{"poll.return_value": 1})
        return real_popen([sys.executable, "-c", "import time; time.sleep(30)"])

    monkeypatch.setattr(subprocess, "Popen", launch)
    if end == "file_error":
        create = player.tempfile.NamedTemporaryFile

        def fail_second_file(**kwargs):
            if list(Path(kwargs["dir"]).iterdir()):
                launches.append((Path(kwargs["dir"]), api_auth.current_dismiss_token(owner),
                                 api_auth.current_control_token(owner)))
                raise OSError("failed to write control file")
            return create(**kwargs)

        monkeypatch.setattr(player.tempfile, "NamedTemporaryFile", fail_second_file)
    try:
        if end == "early_exit":
            assert player._start_qt_shell() is False
        elif end in ("launch_error", "file_error"):
            with pytest.raises(OSError):
                player._start_qt_shell()
        else:
            player._start_qt_shell()
            headers = {api_auth.CONTROL_TOKEN_HEADER: launches[0][2]}
            assert client.get("/x11/overlay/playback_controls", headers=headers).status_code == 200
            if end == "replace":
                player._start_qt_shell()
                assert launches[1][0].is_dir()
                assert api_auth.current_control_token(owner) == launches[1][2]
                assert api_auth.current_dismiss_token(owner) == launches[1][1]
            elif end == "death":
                player.QT_SHELL_PROC.kill()
                player.QT_SHELL_PROC.wait(timeout=5)
                player._qt_shell_supervisor_tick()
            else:
                player._stop_qt_shell()

        directory, dismiss_token, control_token = launches[0]
        assert dismiss_token and control_token and not directory.exists()
        assert not api_auth.dismiss_request_allowed(
            "POST", "/x11/overlay/dismiss", dismiss_token=dismiss_token, client_host="127.0.0.1",
        )
        headers = {api_auth.CONTROL_TOKEN_HEADER: control_token}
        assert client.get("/x11/overlay/playback_controls", headers=headers).status_code == 401
        assert client.post("/x11/overlay/playback_control", headers=headers).status_code == 401
        if end != "replace":
            assert not api_auth.current_control_token(owner)
            assert not api_auth.current_dismiss_token(owner)
    finally:
        player._stop_qt_shell()


def test_status_returns_fresh_playback_runtime_state_not_stale_capabilities_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(routes.state, "persist_session", lambda: None)
    monkeypatch.setattr(routes.state, "QUEUE", [], raising=False)
    monkeypatch.setattr(routes.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(routes.player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "natural_idle_reset_holding", lambda: False)
    monkeypatch.setattr(routes.player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(routes.player, "is_playing", lambda: True)
    monkeypatch.setattr(
        routes.player,
        "mpv_get_many",
        lambda props: {"pause": False, "time-pos": 5.0, "duration": 100.0},
    )
    monkeypatch.setattr(
        routes.state,
        "NOW_PLAYING",
        {"title": "clip", "url": "https://example.com/v.mp4"},
        raising=False,
    )
    monkeypatch.setattr(routes.state, "SESSION_STATE", "playing", raising=False)

    # Seed a stale "buffering" runtime state; _runtime_capabilities reads it
    # before _status_payload updates the state to "playing".
    routes.state.update_playback_runtime_state("buffering", "play_transition")
    monkeypatch.setattr(
        routes,
        "_runtime_capabilities",
        lambda **_: {
            **routes.state.get_playback_runtime_state_info(),
            "player_backend": "qt",
            "qt_runtime_mode_effective": "embedded",
            "native_qt_telemetry_source": "qt_runtime",
            "native_qt_telemetry_freshness": "fresh",
            "backend_ready": True,
        },
    )

    playing_payload = routes.status()
    assert playing_payload["playback_runtime_state"] == "playing"
    assert playing_payload["playback_runtime_state_reason"] == "runtime_active"

    # Transition to closed: /status must immediately return "closed", not lag
    # one poll behind with the prior "playing" state.
    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    monkeypatch.setattr(routes.state, "SESSION_STATE", "closed", raising=False)
    closed_payload = routes.status()
    assert closed_payload["playback_runtime_state"] == "closed"
    assert closed_payload["playback_runtime_state_reason"] == "session_closed"


def test_playback_state_fast_snapshot_reports_playing_once_qt_runtime_active_during_transition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(routes.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(routes.state, "NOW_PLAYING", {"title": "yt"}, raising=False)
    monkeypatch.setattr(routes.state, "QUEUE", [], raising=False)
    monkeypatch.setattr(routes.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(routes.player, "playback_transitioning", lambda: True)
    monkeypatch.setattr(routes.player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "playback_any_intent_loading", lambda: False)
    monkeypatch.setattr(routes.player, "startup_session_restore_pending", lambda: False)
    monkeypatch.setattr(routes.player, "natural_idle_reset_holding", lambda: False)
    monkeypatch.setattr(
        routes.state,
        "update_playback_runtime_state",
        lambda next_state, reason="": {
            "playback_runtime_state": next_state,
            "playback_runtime_state_reason": reason,
        },
    )

    active_qt = {
        "selected": True,
        "available": True,
        "freshness": "fresh",
        "mpv_runtime_playback_active": True,
        "mpv_runtime_playback_started": True,
        "mpv_runtime_core_idle": False,
        "mpv_runtime_paused": False,
        "mpv_runtime_time_pos": 1.4,
        "mpv_runtime_duration": 19.0,
    }
    monkeypatch.setattr(routes.player, "qt_shell_runtime_telemetry", lambda **_: dict(active_qt))

    payload = routes.playback_state()
    assert payload["playback_runtime_state"] == "playing"
    assert payload["transition_in_progress"] is False

    # Genuine buffering (core_idle=True) stays buffering during the transition.
    monkeypatch.setattr(
        routes.player,
        "qt_shell_runtime_telemetry",
        lambda **_: {**active_qt, "mpv_runtime_core_idle": True},
    )
    buffering_payload = routes.playback_state()
    assert buffering_payload["playback_runtime_state"] == "buffering"
    assert buffering_payload["transition_in_progress"] is True

    # An in-flight resolve/load or queue handoff still reports buffering.
    monkeypatch.setattr(routes.player, "qt_shell_runtime_telemetry", lambda **_: dict(active_qt))
    monkeypatch.setattr(routes.player, "playback_any_intent_loading", lambda: True)
    loading_payload = routes.playback_state()
    assert loading_payload["playback_runtime_state"] == "buffering"
    assert loading_payload["transition_in_progress"] is True

    monkeypatch.setattr(routes.player, "playback_any_intent_loading", lambda: False)
    monkeypatch.setattr(routes.player, "auto_next_transitioning", lambda: True)
    handoff_payload = routes.playback_state()
    assert handoff_payload["playback_runtime_state"] == "buffering"
    assert handoff_payload["transition_in_progress"] is True


def test_playback_state_fast_snapshot_reports_playing_once_mpv_ipc_has_position_during_transition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(routes.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(routes.state, "NOW_PLAYING", {"title": "sample"}, raising=False)
    monkeypatch.setattr(routes.state, "QUEUE", [], raising=False)
    monkeypatch.setattr(routes.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(routes.player, "playback_transitioning", lambda: True)
    monkeypatch.setattr(routes.player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(routes.player, "playback_any_intent_loading", lambda: False)
    monkeypatch.setattr(routes.player, "startup_session_restore_pending", lambda: False)
    monkeypatch.setattr(routes.player, "natural_idle_reset_holding", lambda: False)
    monkeypatch.setattr(
        routes.player, "qt_shell_runtime_telemetry", lambda **_: {"selected": False}
    )
    monkeypatch.setattr(
        routes.state,
        "update_playback_runtime_state",
        lambda next_state, reason="": {
            "playback_runtime_state": next_state,
            "playback_runtime_state_reason": reason,
        },
    )

    monkeypatch.setattr(
        routes.player,
        "mpv_get_many",
        lambda props: {"pause": False, "time-pos": 2.5, "duration": 60.0},
    )
    playing_payload = routes.playback_state()
    assert playing_payload["playback_runtime_state"] == "playing"
    assert playing_payload["transition_in_progress"] is False

    # Before mpv IPC has a position, the transition stays buffering.
    monkeypatch.setattr(routes.player, "mpv_get_many", lambda props: {})
    starting_payload = routes.playback_state()
    assert starting_payload["playback_runtime_state"] == "buffering"
    assert starting_payload["transition_in_progress"] is True
