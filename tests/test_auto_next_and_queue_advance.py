# SPDX-License-Identifier: GPL-3.0-only
"""Natural playback end, auto-next worker, mpv playlist handoff, queue advancement, and orphan repair."""

import pytest
from relaytv_app import player
from relaytv_app import routes
from smoke_support import _patch_thread_local_sleep

pytestmark = pytest.mark.native


def test_repair_orphan_runtime_playback_ignores_idle_core_with_stale_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "idle")
    monkeypatch.setattr(player.state, "NOW_PLAYING", None)
    monkeypatch.setattr(player.state, "QUEUE", [])

    assert (
        player._repair_orphan_runtime_playback(
            {
                "path": "https://example.com/stale.m3u8",
                "core-idle": True,
                "eof-reached": False,
            }
        )
        is False
    )


def test_repair_orphan_runtime_playback_ignores_explicit_stop_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "idle")
    monkeypatch.setattr(player.state, "NOW_PLAYING", None)
    monkeypatch.setattr(player.state, "QUEUE", [])
    monkeypatch.setattr(player.state, "AUTO_NEXT_SUPPRESS_UNTIL", player.time.time() + 3600.0)

    assert (
        player._repair_orphan_runtime_playback(
            {
                "path": "https://example.com/stale-after-close.m3u8",
                "core-idle": False,
                "eof-reached": False,
            }
        )
        is False
    )


def test_repair_orphan_runtime_playback_ignores_natural_idle_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "idle")
    monkeypatch.setattr(player.state, "NOW_PLAYING", None)
    monkeypatch.setattr(player.state, "QUEUE", [])
    monkeypatch.setattr(player, "natural_idle_reset_holding", lambda: True)

    assert (
        player._repair_orphan_runtime_playback(
            {
                "path": "https://example.com/stale-after-queue-end.m3u8",
                "core-idle": False,
                "eof-reached": False,
            }
        )
        is False
    )


def test_natural_queue_end_keeps_qt_shell_alive_before_idle_overlay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stop_calls: list[bool] = []
    ensure_calls: list[bool] = []
    now_values: list[object] = []
    session_values: list[str] = []
    pos_values: list[object] = []

    class ImmediateTimer:
        daemon = False

        def __init__(self, delay, callback):
            self.delay = delay
            self.callback = callback

        def cancel(self):
            pass

        def start(self):
            self.callback()

    monkeypatch.setenv("RELAYTV_NATURAL_IDLE_SETTLE_SEC", "2")
    monkeypatch.setenv("RELAYTV_NATURAL_IDLE_ENSURE_DELAY_SEC", "0.2")
    monkeypatch.setattr(player.time, "time", lambda: 1000.0)
    monkeypatch.setattr(player, "_NATURAL_IDLE_ENSURE_TIMER", None, raising=False)
    monkeypatch.setattr(player, "_idle_dashboard_enabled", lambda: True)
    monkeypatch.setattr(player, "_emit_jellyfin_stopped_from_now", lambda now: None)
    monkeypatch.setattr(player.state, "NOW_PLAYING", {"title": "Ended"}, raising=False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player.state, "set_now_playing", lambda value: now_values.append(value))
    monkeypatch.setattr(
        player.state, "set_session_state", lambda value: session_values.append(value)
    )
    monkeypatch.setattr(
        player.state, "set_session_position", lambda value: pos_values.append(value)
    )
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(
        player, "stop_mpv", lambda restart_splash=True: stop_calls.append(bool(restart_splash))
    )
    monkeypatch.setattr(
        player, "ensure_qt_shell_idle", lambda force=False: ensure_calls.append(bool(force))
    )
    monkeypatch.setattr(player.threading, "Timer", ImmediateTimer)

    player._handle_playback_idle_no_queue()

    assert now_values == [None]
    assert session_values == ["idle"]
    assert pos_values == [None]
    assert stop_calls == []
    assert ensure_calls == [False]
    assert player._NATURAL_IDLE_RESET_UNTIL == 1002.0


def test_natural_queue_end_keeps_qt_shell_for_idle_notifications_without_x11(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stop_calls: list[bool] = []
    ensure_calls: list[bool] = []

    class ImmediateTimer:
        daemon = False

        def __init__(self, delay, callback):
            self.delay = delay
            self.callback = callback

        def cancel(self):
            pass

        def start(self):
            self.callback()

    monkeypatch.setenv("RELAYTV_NATURAL_IDLE_SETTLE_SEC", "2")
    monkeypatch.setattr(player.time, "time", lambda: 1500.0)
    monkeypatch.setattr(player, "_NATURAL_IDLE_ENSURE_TIMER", None, raising=False)
    monkeypatch.setattr(player, "_emit_jellyfin_stopped_from_now", lambda now: None)
    monkeypatch.setattr(player.state, "NOW_PLAYING", {"title": "Ended"}, raising=False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player.state, "set_now_playing", lambda value: None)
    monkeypatch.setattr(player.state, "set_session_state", lambda value: None)
    monkeypatch.setattr(player.state, "set_session_position", lambda value: None)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_idle_dashboard_enabled", lambda: False)
    monkeypatch.setattr(player, "_idle_notifications_enabled", lambda: True)
    monkeypatch.setattr(player, "_x11_idle_notifications_available", lambda: False)
    monkeypatch.setattr(
        player, "stop_mpv", lambda restart_splash=True: stop_calls.append(bool(restart_splash))
    )
    monkeypatch.setattr(
        player, "ensure_qt_shell_idle", lambda force=False: ensure_calls.append(bool(force))
    )
    monkeypatch.setattr(player.threading, "Timer", ImmediateTimer)

    player._handle_playback_idle_no_queue()

    assert stop_calls == []
    assert ensure_calls == [False]
    assert player._NATURAL_IDLE_RESET_UNTIL == 1502.0


def test_natural_queue_end_stops_qt_shell_when_idle_visual_surface_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stop_calls: list[bool] = []

    monkeypatch.setenv("RELAYTV_NATURAL_IDLE_SETTLE_SEC", "2")
    monkeypatch.setattr(player.time, "time", lambda: 1600.0)
    monkeypatch.setattr(player, "_emit_jellyfin_stopped_from_now", lambda now: None)
    monkeypatch.setattr(player.state, "NOW_PLAYING", {"title": "Ended"}, raising=False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player.state, "set_now_playing", lambda value: None)
    monkeypatch.setattr(player.state, "set_session_state", lambda value: None)
    monkeypatch.setattr(player.state, "set_session_position", lambda value: None)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_idle_dashboard_enabled", lambda: False)
    monkeypatch.setattr(player, "_idle_notifications_enabled", lambda: False)
    monkeypatch.setattr(
        player, "stop_mpv", lambda restart_splash=True: stop_calls.append(bool(restart_splash))
    )

    player._handle_playback_idle_no_queue()

    assert stop_calls == [False]
    assert player._NATURAL_IDLE_RESET_UNTIL == 1602.0


def test_natural_queue_end_starts_splash_for_non_qt_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    splash_calls: list[bool] = []
    stop_calls: list[bool] = []

    monkeypatch.setenv("RELAYTV_NATURAL_IDLE_SETTLE_SEC", "2")
    monkeypatch.setattr(player.time, "time", lambda: 2000.0)
    monkeypatch.setattr(player, "_emit_jellyfin_stopped_from_now", lambda now: None)
    monkeypatch.setattr(player.state, "NOW_PLAYING", {"title": "Ended"}, raising=False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player.state, "set_now_playing", lambda value: None)
    monkeypatch.setattr(player.state, "set_session_state", lambda value: None)
    monkeypatch.setattr(player.state, "set_session_position", lambda value: None)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(
        player, "stop_mpv", lambda restart_splash=True: stop_calls.append(bool(restart_splash))
    )
    monkeypatch.setattr(player, "start_splash_screen", lambda: splash_calls.append(True))

    player._handle_playback_idle_no_queue()

    assert stop_calls == []
    assert splash_calls == [True]
    assert player._NATURAL_IDLE_RESET_UNTIL == 2002.0


def test_playback_runtime_idle_or_ended_ignores_active_play_transition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(player, "_is_playing", lambda: False)
    monkeypatch.setattr(player, "playback_transitioning", lambda: True)
    monkeypatch.setattr(player, "auto_next_transitioning", lambda: False)

    assert player._playback_runtime_idle_or_ended() is False


def test_playback_runtime_idle_or_ended_holds_incomplete_runtime_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now_ts = player.time.time()
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(
        player.state,
        "NOW_PLAYING",
        {
            "title": "Shared stream",
            "resume_pos": 12.0,
            "duration_sec": 120.0,
            "started": now_ts - 20.0,
        },
        raising=False,
    )
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(player, "_is_playing", lambda: False)
    monkeypatch.setenv("RELAYTV_PLAYBACK_RUNTIME_GAP_CONFIRM_SEC", "1.0")
    monkeypatch.setattr(
        player, "_PLAYBACK_IDLE_CANDIDATE_SINCE", player.time.time() - 2.0, raising=False
    )

    assert player._playback_runtime_idle_or_ended() is False
    assert player._PLAYBACK_IDLE_CANDIDATE_SINCE == 0.0


def test_playback_runtime_idle_or_ended_holds_implausible_completed_runtime_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now_ts = player.time.time()
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(
        player.state,
        "NOW_PLAYING",
        {
            "title": "Shared stream",
            "resume_pos": 120.0,
            "duration_sec": 120.0,
            "started": now_ts - 20.0,
        },
        raising=False,
    )
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(player, "_is_playing", lambda: False)
    monkeypatch.setenv("RELAYTV_PLAYBACK_RUNTIME_GAP_CONFIRM_SEC", "1.0")
    monkeypatch.setattr(player, "_PLAYBACK_IDLE_CANDIDATE_SINCE", now_ts - 2.0, raising=False)

    assert player._playback_runtime_idle_or_ended() is False
    assert player._PLAYBACK_IDLE_CANDIDATE_SINCE == 0.0


def test_playback_runtime_idle_or_ended_recovers_completed_runtime_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now_ts = player.time.time()
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(
        player.state,
        "NOW_PLAYING",
        {
            "title": "Shared stream",
            "resume_pos": 119.0,
            "duration_sec": 120.0,
            "started": now_ts - 121.0,
        },
        raising=False,
    )
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(player, "_is_playing", lambda: False)
    monkeypatch.setenv("RELAYTV_PLAYBACK_RUNTIME_GAP_CONFIRM_SEC", "1.0")
    monkeypatch.setattr(player, "_PLAYBACK_IDLE_CANDIDATE_SINCE", 0.0, raising=False)

    assert player._playback_runtime_idle_or_ended() is False

    monkeypatch.setattr(
        player, "_PLAYBACK_IDLE_CANDIDATE_SINCE", player.time.time() - 2.0, raising=False
    )

    assert player._playback_runtime_idle_or_ended() is True
    assert player._PLAYBACK_IDLE_CANDIDATE_SINCE == 0.0


def test_runtime_gap_completion_uses_started_position_for_resumed_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now_ts = player.time.time()
    now = {
        "title": "Resumed movie",
        "resume_pos": 120.0,
        "duration_sec": 120.0,
        "started": now_ts - 11.0,
        "_playback_started_pos": 110.0,
    }

    assert player._runtime_gap_completion_plausible(now) is True


def test_playback_runtime_idle_or_ended_holds_implausible_qt_eof(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now_ts = player.time.time()
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(
        player.state,
        "NOW_PLAYING",
        {
            "title": "Shared stream",
            "resume_pos": 120.0,
            "duration_sec": 120.0,
            "started": now_ts - 20.0,
        },
        raising=False,
    )
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(player, "_is_playing", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "native_qt_playback_explicitly_ended", lambda: False)
    monkeypatch.setattr(
        player,
        "mpv_get_many",
        lambda props: {
            "core-idle": True,
            "eof-reached": True,
            "pause": False,
            "path": "",
            "time-pos": 120.0,
            "duration": 120.0,
        },
    )
    monkeypatch.setattr(player, "_PLAYBACK_IDLE_CANDIDATE_SINCE", now_ts - 2.0, raising=False)

    assert player._playback_runtime_idle_or_ended() is False
    assert player._PLAYBACK_IDLE_CANDIDATE_SINCE == 0.0


def test_playback_runtime_idle_or_ended_holds_implausible_native_qt_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now_ts = player.time.time()
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(
        player.state,
        "NOW_PLAYING",
        {
            "title": "Shared stream",
            "resume_pos": 120.0,
            "duration_sec": 120.0,
            "started": now_ts - 20.0,
        },
        raising=False,
    )
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(player, "_is_playing", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "native_qt_playback_explicitly_ended", lambda: True)
    monkeypatch.setattr(player, "_PLAYBACK_IDLE_CANDIDATE_SINCE", now_ts - 2.0, raising=False)

    assert player._playback_runtime_idle_or_ended() is False
    assert player._PLAYBACK_IDLE_CANDIDATE_SINCE == 0.0


def test_playback_runtime_idle_or_ended_ignores_iptv_live_window_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now_ts = player.time.time()
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(
        player.state,
        "NOW_PLAYING",
        {
            "title": "Live channel",
            "provider": "iptv",
            "resume_pos": 29.5,
            "duration_sec": 30.0,
            "started": now_ts - 120.0,
        },
        raising=False,
    )
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(player, "_is_playing", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "native_qt_playback_explicitly_ended", lambda: False)
    monkeypatch.setattr(
        player,
        "mpv_get_many",
        lambda props: {
            "core-idle": True,
            "eof-reached": False,
            "pause": False,
            "path": "https://example.com/live.m3u8",
            "time-pos": 29.5,
            "duration": 30.0,
        },
    )
    monkeypatch.setattr(player, "_PLAYBACK_IDLE_CANDIDATE_SINCE", now_ts - 2.0, raising=False)

    assert player._playback_runtime_idle_or_ended() is False
    assert player._PLAYBACK_IDLE_CANDIDATE_SINCE == 0.0


def test_playback_runtime_idle_or_ended_holds_live_telemetry_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now_ts = player.time.time()
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(
        player.state,
        "NOW_PLAYING",
        {
            "title": "Live channel",
            "provider": "iptv",
            "resume_pos": 29.5,
            "duration_sec": 30.0,
            "started": now_ts - 120.0,
        },
        raising=False,
    )
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(player, "_is_playing", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(player, "native_qt_playback_explicitly_ended", lambda: False)
    monkeypatch.setattr(player, "_PLAYBACK_IDLE_CANDIDATE_SINCE", now_ts - 5.0, raising=False)

    assert player._playback_runtime_idle_or_ended() is False
    assert player._PLAYBACK_IDLE_CANDIDATE_SINCE == 0.0


def test_mpv_up_next_skips_catalog_references_and_header_bearing_items() -> None:
    # Catalog items need re-resolution + redaction and header-bearing items
    # need their per-channel headers, so both bypass mpv's direct handoff.
    assert (
        routes.player._mpv_up_next_eligible_item(
            {
                "url": "https://cdn.example/live.m3u8",
                "provider": "iptv",
                "iptv_source_id": "s",
                "iptv_channel_id": "c",
            }
        )
        is False
    )
    assert (
        routes.player._mpv_up_next_eligible_item(
            {
                "url": "https://plex.invalid/item",
                "provider": "plex",
                "plex_item_id": "opaque",
            }
        )
        is False
    )
    assert (
        routes.player._mpv_up_next_eligible_item(
            {
                "url": "https://cdn.example/vod.mp4",
                "provider": "jellyfin",
                "http_headers": {"User-Agent": "x"},
            }
        )
        is False
    )


def test_interrupt_preserved_queue_item_is_not_mpv_primed() -> None:
    assert (
        player._mpv_up_next_load_target(
            {
                "url": "https://example.com/interrupted.mp4",
                "_relaytv_interrupt_preserved": True,
                "_resolved_stream": "https://cdn.example.com/interrupted.mp4",
            }
        )
        is None
    )


def test_auto_next_does_not_dequeue_interrupted_item_after_incomplete_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    persisted: list[dict] = []
    play_calls: list[object] = []
    now_ts = player.time.time()

    monkeypatch.setattr(
        player.state,
        "NOW_PLAYING",
        {
            "url": "https://example.com/share.mp4",
            "resume_pos": 15.0,
            "duration_sec": 120.0,
            "started": now_ts - 20.0,
        },
        raising=False,
    )
    monkeypatch.setattr(
        player.state,
        "QUEUE",
        [{"url": "https://example.com/interrupted.mp4", "_relaytv_interrupt_preserved": True}],
        raising=False,
    )
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(
        player.state, "persist_queue_payload", lambda payload: persisted.append(dict(payload))
    )
    monkeypatch.setattr(player, "play_item", lambda *args, **kwargs: play_calls.append(args) or {})

    with pytest.raises(player.QueueAdvanceSuppressedError):
        player.advance_queue_playback(mode="auto_next", prefer_playlist_next=False)

    assert player.state.QUEUE == [
        {"url": "https://example.com/interrupted.mp4", "_relaytv_interrupt_preserved": True}
    ]
    assert persisted == []
    assert play_calls == []


def test_manual_next_can_dequeue_interrupted_item(monkeypatch: pytest.MonkeyPatch) -> None:
    persisted: list[dict] = []
    play_calls: list[dict[str, object]] = []

    monkeypatch.setattr(
        player.state, "NOW_PLAYING", {"url": "https://example.com/share.mp4"}, raising=False
    )
    monkeypatch.setattr(
        player.state,
        "QUEUE",
        [
            {
                "url": "https://example.com/interrupted.mp4",
                "_relaytv_interrupt_preserved": True,
                "resume_pos": 12.5,
            }
        ],
        raising=False,
    )
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(
        player.state, "persist_queue_payload", lambda payload: persisted.append(dict(payload))
    )
    monkeypatch.setattr(player, "update_history_progress", lambda *args, **kwargs: None)
    monkeypatch.setattr(player, "_emit_jellyfin_stopped_from_now", lambda now: None)
    monkeypatch.setattr(
        player,
        "play_item",
        lambda item, **kwargs: play_calls.append({"item": item, **kwargs}) or {"url": item["url"]},
    )

    result = player.advance_queue_playback(mode="next", prefer_playlist_next=False)

    assert result["status"] == "playing_next"
    assert player.state.QUEUE == []
    assert persisted[-1]["queue"] == []
    assert play_calls[-1]["item"]["url"] == "https://example.com/interrupted.mp4"
    assert play_calls[-1]["start_pos"] == 12.5


def test_auto_next_worker_prefers_mpv_playlist_handoff(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []
    sleep_calls = 0

    def fake_sleep(_seconds: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls > 1:
            raise RuntimeError("stop worker")

    def fake_advance(**kwargs):
        calls.append(dict(kwargs))
        raise RuntimeError("stop worker")

    _patch_thread_local_sleep(monkeypatch, fake_sleep)
    monkeypatch.setattr(player, "_SESSION_RESTORE_ATTEMPTED", True, raising=False)
    monkeypatch.setattr(player.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(
        player.state, "QUEUE", [{"url": "https://example.com/next.mp4"}], raising=False
    )
    monkeypatch.setattr(player, "_playback_runtime_idle_or_ended", lambda: True)
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player, "_set_auto_next_transition", lambda value: None)
    monkeypatch.setattr(player, "advance_queue_playback", fake_advance)

    with pytest.raises(RuntimeError, match="stop worker"):
        player._autoplay_next_worker()

    assert calls == [{"mode": "auto_next", "prefer_playlist_next": True}]


def test_auto_next_unconfirmed_playlist_handoff_is_retired_after_eof(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[list[object]] = []

    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(
        player,
        "prime_mpv_up_next_from_queue",
        lambda force=False: (_ for _ in ()).throw(
            AssertionError("already armed EOF handoff should not re-prime")
        ),
    )
    monkeypatch.setattr(
        player.state, "QUEUE", [{"url": "https://example.com/next.mp4"}], raising=False
    )
    monkeypatch.setattr(
        player,
        "_MPV_UPNEXT_ARMED_ID",
        player._queue_item_identity(player.state.QUEUE[0]),
        raising=False,
    )
    monkeypatch.setattr(
        player, "_MPV_UPNEXT_ARMED_URL", "https://example.com/next.mp4", raising=False
    )
    monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_AT", 123.0, raising=False)
    monkeypatch.setattr(
        player,
        "mpv_command",
        lambda command: commands.append(list(command)) or {"error": "success"},
    )
    monkeypatch.setattr(
        player,
        "mpv_get_many",
        lambda props, **kwargs: {
            "playlist-pos": 0,
            "playlist-count": 2,
            "time-pos": None,
            "path": "",
            "pause": False,
        },
    )

    method = player._attempt_playlist_next_handoff(poll_sleep=lambda _seconds: None)

    assert method is None
    assert commands == [["playlist-next", "force"], ["playlist-clear"]]
    assert player._MPV_UPNEXT_ARMED_ID == ""
    assert player._MPV_UPNEXT_ARMED_URL == ""


def test_auto_next_delayed_playlist_handoff_stays_seamless(monkeypatch: pytest.MonkeyPatch) -> None:
    commands: list[list[object]] = []
    consumed: list[dict[str, object]] = []
    samples = iter(
        [
            {"playlist-pos": 0, "playlist-count": 2, "time-pos": None, "path": "", "pause": False},
            {
                "playlist-pos": 1,
                "playlist-count": 2,
                "time-pos": 0.1,
                "path": "https://example.com/next.mp4",
                "pause": False,
            },
        ]
    )

    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(
        player.state, "QUEUE", [{"url": "https://example.com/next.mp4"}], raising=False
    )
    monkeypatch.setattr(
        player,
        "_MPV_UPNEXT_ARMED_ID",
        player._queue_item_identity(player.state.QUEUE[0]),
        raising=False,
    )
    monkeypatch.setattr(
        player, "_MPV_UPNEXT_ARMED_URL", "https://example.com/next.mp4", raising=False
    )
    monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_AT", 123.0, raising=False)
    monkeypatch.setattr(
        player,
        "mpv_command",
        lambda command: commands.append(list(command)) or {"error": "success"},
    )

    def fresh_sample(props, *, fresh=False):
        assert fresh is True
        return next(samples)

    monkeypatch.setattr(player, "mpv_get_many", fresh_sample)
    monkeypatch.setattr(
        player,
        "_consume_mpv_queued_next_if_started",
        lambda props, **kwargs: consumed.append(dict(props)) or props["playlist-pos"] == 1,
    )

    method = player._attempt_playlist_next_handoff(poll_sleep=lambda _seconds: None)

    assert method == "mpv_playlist_next"
    assert commands == [["playlist-next", "force"]]
    assert [sample["playlist-pos"] for sample in consumed] == [0, 1]


def test_auto_next_unconfirmed_playlist_handoff_falls_back_without_looping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[list[object]] = []
    persisted: list[dict[str, object]] = []
    played: list[dict[str, object]] = []
    next_item = {"url": "https://example.com/next.mp4", "title": "Next"}

    monkeypatch.setenv("RELAYTV_QUEUE_HANDOFF_CONFIRM_POLLS", "2")
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(
        player,
        "prime_mpv_up_next_from_queue",
        lambda force=False: (_ for _ in ()).throw(
            AssertionError("already armed EOF handoff should not re-prime")
        ),
    )
    monkeypatch.setattr(
        player.state, "NOW_PLAYING", {"url": "https://example.com/ended.mp4"}, raising=False
    )
    monkeypatch.setattr(player.state, "QUEUE", [next_item], raising=False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(
        player, "_MPV_UPNEXT_ARMED_ID", player._queue_item_identity(next_item), raising=False
    )
    monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_URL", next_item["url"], raising=False)
    monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_AT", 123.0, raising=False)
    monkeypatch.setattr(
        player,
        "mpv_command",
        lambda command: commands.append(list(command)) or {"error": "success"},
    )
    monkeypatch.setattr(
        player,
        "mpv_get_many",
        lambda props, **kwargs: {
            "playlist-pos": -1,
            "playlist-count": 2,
            "time-pos": None,
            "path": "",
            "pause": False,
        },
    )
    monkeypatch.setattr(
        player.state, "persist_queue_payload", lambda payload: persisted.append(dict(payload))
    )
    monkeypatch.setattr(player, "update_history_progress", lambda *args, **kwargs: None)
    monkeypatch.setattr(player, "_emit_jellyfin_stopped_from_now", lambda now: None)
    monkeypatch.setattr(
        player,
        "play_item",
        lambda item, **kwargs: played.append({"item": item, **kwargs}) or {"url": item["url"]},
    )

    result = player.advance_queue_playback(
        mode="auto_next",
        prefer_playlist_next=True,
        poll_sleep=lambda _seconds: None,
    )

    assert result["method"] == "dequeue_play_item"
    assert commands == [["playlist-next", "force"], ["playlist-clear"]]
    assert player.state.QUEUE == []
    assert persisted[-1]["queue"] == []
    assert [call["item"] for call in played] == [next_item]


def test_auto_next_resumes_interrupted_item_without_dropping_queue_tail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    persisted: list[dict] = []
    play_calls: list[dict[str, object]] = []
    resumed = {
        "url": "https://jellyfin.example/title.m3u8",
        "_relaytv_interrupt_preserved": True,
        "resume_pos": 120.0,
    }
    remaining = {"url": "https://jellyfin.example/next.m3u8", "title": "Next Jellyfin Title"}
    now_ts = player.time.time()

    monkeypatch.setattr(
        player.state,
        "NOW_PLAYING",
        {
            "url": "https://example.com/share.mp4",
            "resume_pos": 119.0,
            "duration_sec": 120.0,
            "started": now_ts - 119.0,
        },
        raising=False,
    )
    monkeypatch.setattr(player.state, "QUEUE", [resumed, remaining], raising=False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(
        player.state, "persist_queue_payload", lambda payload: persisted.append(dict(payload))
    )
    monkeypatch.setattr(player, "update_history_progress", lambda *args, **kwargs: None)
    monkeypatch.setattr(player, "_emit_jellyfin_stopped_from_now", lambda now: None)
    monkeypatch.setattr(
        player,
        "play_item",
        lambda item, **kwargs: play_calls.append({"item": item, **kwargs}) or {"url": item["url"]},
    )

    result = player.advance_queue_playback(mode="auto_next", prefer_playlist_next=False)

    assert result["status"] == "playing_next"
    assert player.state.QUEUE == [remaining]
    assert persisted[-1]["queue"] == [remaining]
    assert play_calls[-1]["item"] == resumed
    assert play_calls[-1]["clear_queue"] is False
    assert play_calls[-1]["start_pos"] == 120.0


def test_auto_next_skips_bot_checked_video_instead_of_retrying(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    persisted: list[dict] = []
    play_calls: list[dict] = []
    toasted: list[object] = []
    bot_item = {"url": "https://www.youtube.com/watch?v=botcheck", "title": "Bot Checked"}
    good_item = {"url": "https://example.com/good.mp4", "title": "Good"}

    monkeypatch.setattr(player.state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(player.state, "QUEUE", [bot_item, good_item], raising=False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(
        player.state, "persist_queue_payload", lambda payload: persisted.append(dict(payload))
    )
    monkeypatch.setattr(player, "update_history_progress", lambda *args, **kwargs: None)
    monkeypatch.setattr(player, "_emit_jellyfin_stopped_from_now", lambda now: None)
    monkeypatch.setattr(player, "_notify_bot_check_skip", lambda item: toasted.append(item))

    def fake_play(item, **kwargs):
        if item is bot_item:
            raise player.YouTubeBotCheckError(
                status_code=400,
                detail="yt-dlp failed: YouTube requires anti-bot verification/cookies.",
            )
        play_calls.append(dict(item))
        return {"url": item["url"]}

    monkeypatch.setattr(player, "play_item", fake_play)

    result = player.advance_queue_playback(mode="auto_next", prefer_playlist_next=False)

    assert result["status"] == "playing_next"
    assert result["skipped_unplayable"] == 1
    assert play_calls == [good_item]
    # Skipped item must NOT be re-queued (re-queueing caused a retry loop).
    assert player.state.QUEUE == []
    assert toasted == [bot_item]


def test_auto_next_skips_post_live_processing_video(monkeypatch: pytest.MonkeyPatch) -> None:
    processing = {"url": "https://youtube.com/watch?v=processing", "title": "Processing Live"}
    ready = {"url": "https://example.com/ready.mp4", "title": "Ready"}
    played: list[dict] = []

    monkeypatch.setattr(player.state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(player.state, "QUEUE", [processing, ready], raising=False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(player.state, "persist_queue_payload", lambda payload: None)
    monkeypatch.setattr(player, "update_history_progress", lambda *args, **kwargs: None)
    monkeypatch.setattr(player, "_emit_jellyfin_stopped_from_now", lambda now: None)

    def fake_play(item, **kwargs):
        if item is processing:
            raise player.YouTubePostLiveProcessingError("Processing Live")
        played.append(dict(item))
        return {"url": item["url"]}

    monkeypatch.setattr(player, "play_item", fake_play)

    result = player.advance_queue_playback(mode="auto_next", prefer_playlist_next=False)

    assert result["status"] == "playing_next"
    assert result["skipped_unplayable"] == 1
    assert played == [ready]
    assert player.state.QUEUE == []


def test_auto_next_skips_upcoming_premiere_video(monkeypatch: pytest.MonkeyPatch) -> None:
    premiere_item = {
        "url": "https://www.youtube.com/watch?v=LOpmhBbWXLQ",
        "title": "Bible Study Premiere",
    }
    good_item = {"url": "https://example.com/good.mp4", "title": "Good"}
    toasted: list[tuple[object, str]] = []
    played: list[dict] = []

    monkeypatch.setattr(player.state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(player.state, "QUEUE", [premiere_item, good_item], raising=False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(player.state, "persist_queue_payload", lambda payload: None)
    monkeypatch.setattr(player, "update_history_progress", lambda *args, **kwargs: None)
    monkeypatch.setattr(player, "_emit_jellyfin_stopped_from_now", lambda now: None)
    monkeypatch.setattr(
        player, "_notify_upcoming_skip", lambda item, reason: toasted.append((item, reason))
    )

    def fake_play(item, **kwargs):
        if item is premiere_item:
            raise player.YouTubeUpcomingError(reason="Premieres in 22 hours", url=item["url"])
        played.append(dict(item))
        return {"url": item["url"]}

    monkeypatch.setattr(player, "play_item", fake_play)

    result = player.advance_queue_playback(mode="auto_next", prefer_playlist_next=False)

    assert result["status"] == "playing_next"
    assert result["skipped_unplayable"] == 1
    assert played == [good_item]
    assert player.state.QUEUE == []
    assert toasted == [(premiere_item, "Premieres in 22 hours")]


def test_notify_upcoming_skip_formatting(monkeypatch: pytest.MonkeyPatch) -> None:
    toasted: list[str] = []
    monkeypatch.setattr(player, "_notify_warn_toast", lambda text: toasted.append(text))
    player._notify_upcoming_skip({"title": "Bible Study Premiere"}, "Premieres in 22 hours")
    assert toasted == ["Skipped (Premieres in 22 hours): Bible Study Premiere"]
    toasted.clear()
    player._notify_upcoming_skip(
        "https://example.com/stream", "This live event will begin in 3 hours"
    )
    assert toasted == [
        "Skipped (This live event will begin in 3 hours): https://example.com/stream"
    ]


def test_auto_next_drops_bot_checked_last_item_without_requeue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot_item = {"url": "https://www.youtube.com/watch?v=botcheck", "title": "Bot Checked"}

    monkeypatch.setattr(player.state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(player.state, "QUEUE", [bot_item], raising=False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(player.state, "persist_queue_payload", lambda payload: None)
    monkeypatch.setattr(player, "update_history_progress", lambda *args, **kwargs: None)
    monkeypatch.setattr(player, "_emit_jellyfin_stopped_from_now", lambda now: None)
    monkeypatch.setattr(player, "_notify_bot_check_skip", lambda item: None)

    def fake_play(item, **kwargs):
        raise player.YouTubeBotCheckError(status_code=400, detail="bot check")

    monkeypatch.setattr(player, "play_item", fake_play)

    with pytest.raises(player.QueueAdvanceEmptyError):
        player.advance_queue_playback(mode="auto_next", prefer_playlist_next=False)

    assert player.state.QUEUE == []


def test_auto_next_drops_unplayable_last_item_without_requeue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from relaytv_app.resolver import YouTubeUnavailableError

    unplayable_item = {"url": "https://youtu.be/93eaZrCX2qA", "title": "Members Only"}
    toasted: list[object] = []

    monkeypatch.setattr(player.state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(player.state, "QUEUE", [unplayable_item], raising=False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(player.state, "persist_queue_payload", lambda payload: None)
    monkeypatch.setattr(player, "update_history_progress", lambda *args, **kwargs: None)
    monkeypatch.setattr(player, "_emit_jellyfin_stopped_from_now", lambda now: None)
    monkeypatch.setattr(player, "_notify_unplayable_skip", lambda item: toasted.append(item))

    def fake_play(item, **kwargs):
        raise YouTubeUnavailableError(status_code=400, detail="yt-dlp failed: Join this channel")

    monkeypatch.setattr(player, "play_item", fake_play)

    with pytest.raises(player.QueueAdvanceEmptyError):
        player.advance_queue_playback(mode="auto_next", prefer_playlist_next=False)

    assert player.state.QUEUE == []
    assert toasted == [unplayable_item]


def test_auto_next_skips_typed_unavailable_item_instead_of_retrying(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from relaytv_app.resolver import YouTubeUnavailableError

    persisted: list[dict] = []
    play_calls: list[dict] = []
    toasted: list[object] = []
    unplayable_item = {
        "url": "https://youtu.be/93eaZrCX2qA",
        "title": "Members Only Video",
    }
    good_item = {"url": "https://example.com/good.mp4", "title": "Good Video"}

    monkeypatch.setattr(player.state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(player.state, "QUEUE", [unplayable_item, good_item], raising=False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(
        player.state, "persist_queue_payload", lambda payload: persisted.append(dict(payload))
    )
    monkeypatch.setattr(player, "update_history_progress", lambda *args, **kwargs: None)
    monkeypatch.setattr(player, "_emit_jellyfin_stopped_from_now", lambda now: None)
    monkeypatch.setattr(
        player, "_notify_unplayable_skip", lambda item: toasted.append(item), raising=False
    )

    def fake_play(item, **kwargs):
        if item is unplayable_item:
            raise YouTubeUnavailableError(
                status_code=400,
                detail="yt-dlp failed: ERROR: [youtube] 93eaZrCX2qA: Join this channel to get access to members-only content",
            )
        play_calls.append(dict(item))
        return {"url": item["url"]}

    monkeypatch.setattr(player, "play_item", fake_play)

    result = player.advance_queue_playback(mode="auto_next", prefer_playlist_next=False)

    assert result["status"] == "playing_next"
    assert result["skipped_unplayable"] == 1
    assert play_calls == [good_item]
    assert player.state.QUEUE == []
    assert toasted == [unplayable_item]


def test_auto_next_still_requeues_runtime_server_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import HTTPException

    flaky_item = {"url": "https://example.com/flaky.mp4", "title": "Flaky"}

    monkeypatch.setattr(player.state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(player.state, "QUEUE", [flaky_item], raising=False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(player.state, "persist_queue_payload", lambda payload: None)
    monkeypatch.setattr(player, "update_history_progress", lambda *args, **kwargs: None)
    monkeypatch.setattr(player, "_emit_jellyfin_stopped_from_now", lambda now: None)

    def fake_play(item, **kwargs):
        raise HTTPException(status_code=500, detail="mpv started but IPC not ready")

    monkeypatch.setattr(player, "play_item", fake_play)

    with pytest.raises(HTTPException):
        player.advance_queue_playback(mode="auto_next", prefer_playlist_next=False)

    assert player.state.QUEUE == [flaky_item]


def test_bot_check_skip_toast_names_video_and_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    toasts: list[dict] = []
    monkeypatch.setattr(routes, "_push_overlay_toast", lambda **kwargs: toasts.append(dict(kwargs)))

    class _SyncThread:
        def __init__(self, target=None, daemon=None, **kwargs):
            self._target = target

        def start(self) -> None:
            self._target()

    monkeypatch.setattr(player.threading, "Thread", _SyncThread)

    player._notify_bot_check_skip({"url": "https://www.youtube.com/watch?v=x", "title": "My Video"})

    assert len(toasts) == 1
    assert "bot check" in toasts[0]["text"].lower()
    assert "My Video" in toasts[0]["text"]
    assert toasts[0]["level"] == "warn"


def test_unplayable_skip_toast_names_video(monkeypatch: pytest.MonkeyPatch) -> None:
    toasts: list[dict] = []
    monkeypatch.setattr(routes, "_push_overlay_toast", lambda **kwargs: toasts.append(dict(kwargs)))

    class _SyncThread:
        def __init__(self, target=None, daemon=None, **kwargs):
            self._target = target

        def start(self) -> None:
            self._target()

    monkeypatch.setattr(player.threading, "Thread", _SyncThread)

    player._notify_unplayable_skip(
        {"url": "https://www.youtube.com/watch?v=x", "title": "My Video"}
    )

    assert len(toasts) == 1
    assert "unplayable" in toasts[0]["text"].lower()
    assert "My Video" in toasts[0]["text"]
    assert toasts[0]["level"] == "warn"


def test_auto_next_skips_stale_iptv_channel_instead_of_blocking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    play_calls: list[dict] = []
    stale_iptv = {
        "url": "https://iptv.invalid/src/chan",
        "title": "Gone Channel",
        "provider": "iptv",
        "iptv_source_id": "src",
        "iptv_channel_id": "chan",
    }
    good_item = {"url": "https://example.com/good.mp4", "title": "Good"}

    monkeypatch.setattr(player.state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(player.state, "QUEUE", [stale_iptv, good_item], raising=False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(player.state, "persist_queue_payload", lambda payload: None)
    monkeypatch.setattr(player, "update_history_progress", lambda *args, **kwargs: None)
    monkeypatch.setattr(player, "_emit_jellyfin_stopped_from_now", lambda now: None)

    def fake_play(item, **kwargs):
        if item is stale_iptv:
            raise player.HTTPException(status_code=404, detail="IPTV channel is unavailable")
        play_calls.append(dict(item))
        return {"url": item["url"]}

    monkeypatch.setattr(player, "play_item", fake_play)

    result = player.advance_queue_playback(mode="auto_next", prefer_playlist_next=False)

    # The stale IPTV item is skipped (not re-queued) so autoplay is not blocked.
    assert result["status"] == "playing_next"
    assert result["skipped_unplayable"] == 1
    assert play_calls == [good_item]
    assert player.state.QUEUE == []


@pytest.mark.parametrize("mode", ["auto_next", "next"])
def test_queue_advance_skips_stale_plex_item_in_every_mode(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    from relaytv_app.integrations.plex_client import PlexError

    play_calls: list[dict] = []
    stale_plex = {
        "url": "https://plex.invalid/item",
        "title": "Deleted Plex title",
        "provider": "plex",
        "plex_item_id": "opaque-deleted-ref",
    }
    good_item = {"url": "https://example.com/good.mp4", "title": "Good"}

    monkeypatch.setattr(player.state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(player.state, "QUEUE", [stale_plex, good_item], raising=False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(player.state, "persist_queue_payload", lambda payload: None)
    monkeypatch.setattr(player, "update_history_progress", lambda *args, **kwargs: None)
    monkeypatch.setattr(player, "_emit_jellyfin_stopped_from_now", lambda now: None)
    monkeypatch.setattr(player, "_emit_plex_timeline_from_now", lambda now, state_name: None)

    def fake_play(item, **kwargs):
        if item is stale_plex:
            raise PlexError(
                "plex_item_not_found",
                "The Plex item is no longer available",
                status_code=404,
            )
        play_calls.append(dict(item))
        return {"url": item["url"]}

    monkeypatch.setattr(player, "play_item", fake_play)

    result = player.advance_queue_playback(mode=mode, prefer_playlist_next=False)

    assert result["status"] == "playing_next"
    assert result["skipped_unplayable"] == 1
    assert play_calls == [good_item]
    assert player.state.QUEUE == []


def test_queue_empty_natural_end_records_failure_once(monkeypatch) -> None:
    """The queue-empty handler owns diagnostics; natural_end must not duplicate it."""
    from relaytv_app import playback_service, player, state

    now = {"title": "Ended", "resume_pos": 0.0}
    seen: list[object] = []
    monkeypatch.setattr(state, "NOW_PLAYING", now, raising=False)
    monkeypatch.setattr(state, "QUEUE", [], raising=False)
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(player, "_session_already_idle_without_queue", lambda: False)
    monkeypatch.setattr(
        player,
        "note_playback_failure_if_no_progress",
        lambda item: seen.append(item) or "",
    )
    monkeypatch.setattr(
        player,
        "_handle_playback_idle_no_queue",
        lambda: player.note_playback_failure_if_no_progress(state.NOW_PLAYING),
    )

    assert playback_service.natural_end() == "idle"
    assert seen == [now]


def test_a_failed_item_is_recorded_even_when_the_queue_advances(monkeypatch) -> None:
    """The common case: a queue is present, so natural_end advances.

    That path never reached the queue-empty handler, and the successor's
    play_item cleared the error, so playlist users saw nothing at all.
    """
    from relaytv_app import playback_service, player, state

    seen: list[object] = []
    monkeypatch.setattr(
        player, "note_playback_failure_if_no_progress", lambda now: seen.append(now)
    )
    monkeypatch.setattr(player, "_set_auto_next_transition", lambda *_a, **_k: None)
    monkeypatch.setattr(playback_service, "advance_queue", lambda **_k: "advanced")
    monkeypatch.setattr(state, "NOW_PLAYING", {"title": "Failed item", "resume_pos": 0.0})

    with state.QUEUE_LOCK:
        state.QUEUE[:] = [{"url": "http://example.com/next"}]
    try:
        assert playback_service.natural_end() == "advanced"
    finally:
        with state.QUEUE_LOCK:
            state.QUEUE.clear()

    assert seen and (seen[0] or {}).get("title") == "Failed item"


def test_a_queued_failure_is_still_visible_while_the_next_item_starts(
    monkeypatch, tmp_path
) -> None:
    """The successor starts within milliseconds of the failure being recorded.

    Clearing on start meant /status never exposed it whenever a queue advanced,
    which is the common case — the earlier natural_end fix alone did not help.
    """
    from relaytv_app import player, state

    log = tmp_path / "mpv.log"
    log.write_text("", encoding="utf-8")
    monkeypatch.setenv("MPV_LOG_FILE", str(log))

    # Item A plays, fails, and its reason is recorded.
    player.note_playback_started(0.0)
    with open(log, "a", encoding="utf-8") as handle:
        handle.write("[ 9.9][e][stream] Failed to open http://a/.\n")
    monkeypatch.setattr(state, "NOW_PLAYING", {"title": "A", "resume_pos": 0.0})
    player.note_playback_failure_if_no_progress(state.NOW_PLAYING)
    assert "Failed to open" in (player.last_playback_error() or "")

    # The queue advances: B starts immediately, before it has played anything.
    player.note_playback_started(0.0)
    monkeypatch.setattr(state, "NOW_PLAYING", {"title": "B", "resume_pos": 0.0})
    assert "Failed to open" in (player.last_playback_error() or ""), (
        "the failure vanished the moment the queue advanced"
    )

    # Once B is genuinely playing, it supersedes A's failure.
    monkeypatch.setattr(state, "NOW_PLAYING", {"title": "B", "resume_pos": 30.0})
    assert player.last_playback_error() is None


def test_consume_mpv_queued_next_preserves_jellyfin_stream_fields_and_applies_startup_tracks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from relaytv_app.integrations import jellyfin_service

    startup_calls: list[dict[str, object]] = []
    start_hints: list[bool] = []
    queued_url = (
        "http://jf.local:8096/Videos/fd21d371452f90b5e2ef6ef16b77801c/stream"
        "?static=true&api_key=tok&mediaSourceId=fd21d371452f90b5e2ef6ef16b77801c"
        "&subtitleStreamIndex=-1"
    )
    queued_item = {
        "url": queued_url,
        "title": "Dune: Part Two",
        "provider": "jellyfin",
        "jellyfin_item_id": "fd21d371452f90b5e2ef6ef16b77801c",
        "jellyfin_media_source_id": "fd21d371452f90b5e2ef6ef16b77801c",
        "jellyfin_stream_mode": "direct",
        "jellyfin_stream_reason": "direct_ok",
        "jellyfin_audio_stream_index": "1",
        "jellyfin_subtitle_stream_index": "-1",
    }

    monkeypatch.setattr(player, "_is_playing", lambda: True)
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(
        player.state,
        "NOW_PLAYING",
        {
            "url": "http://jf.local:8096/Videos/prev/stream?static=true",
            "title": "Dune",
            "provider": "jellyfin",
            "jellyfin_item_id": "prev",
            "resume_pos": 120.0,
        },
        raising=False,
    )
    monkeypatch.setattr(player.state, "QUEUE", [dict(queued_item)], raising=False)
    monkeypatch.setattr(
        player,
        "_MPV_UPNEXT_ARMED_ID",
        player._queue_item_identity(player.state.QUEUE[0]),
        raising=False,
    )
    monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_URL", queued_url, raising=False)
    monkeypatch.setattr(player.state, "persist_queue_payload", lambda payload: True)
    monkeypatch.setattr(player.state, "persist_history", lambda: True)
    monkeypatch.setattr(player.state, "persist_session", lambda: True)
    monkeypatch.setattr(player, "update_history_progress", lambda *args, **kwargs: None)
    monkeypatch.setattr(player, "_emit_jellyfin_stopped_from_now", lambda now: None)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda force=False: None)
    monkeypatch.setattr(
        jellyfin_service,
        "apply_startup_stream_tracks",
        lambda **kwargs: startup_calls.append(dict(kwargs)),
    )
    monkeypatch.setattr(
        jellyfin_service,
        "emit_playback_start_hint",
        lambda: start_hints.append(True),
    )

    consumed = player._consume_mpv_queued_next_if_started(
        {"playlist-pos": 1, "time-pos": 1.2, "path": queued_url},
        force_playlist_advance=True,
    )

    assert consumed is True
    now = player.state.NOW_PLAYING
    assert isinstance(now, dict)
    assert now["jellyfin_item_id"] == "fd21d371452f90b5e2ef6ef16b77801c"
    assert now["jellyfin_stream_mode"] == "direct"
    assert now["jellyfin_stream_reason"] == "direct_ok"
    assert now["jellyfin_audio_stream_index"] == "1"
    assert now["jellyfin_subtitle_stream_index"] == "-1"
    assert startup_calls == [
        {
            "audio_stream_index": "1",
            "subtitle_stream_index": "-1",
            "expected_item_id": "fd21d371452f90b5e2ef6ef16b77801c",
            "playback_intent": player.current_playback_intent(),
        }
    ]
    assert start_hints == [True]
