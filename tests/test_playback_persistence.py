# SPDX-License-Identifier: GPL-3.0-only
"""Ordered persistence without holding up playback and queue mutations."""

from concurrent.futures import ThreadPoolExecutor
import json
import threading
from unittest.mock import Mock

import pytest

from relaytv_app import player, state


@pytest.fixture
def stores(tmp_path, monkeypatch):
    for key in ("queue", "history", "session"):
        path = tmp_path / f"{key}.json"
        publisher = state._Publisher(key, lambda path=path: str(path))
        monkeypatch.setattr(state, f"_{key.upper()}_PUBLISHER", publisher)
    for key in (
        "SESSION_CONTROL_REVISION",
        "SESSION_PAUSE_REVISION",
        "SESSION_PAUSE_REASON",
        "SESSION_STATE",
        "SESSION_POSITION",
        "NOW_PLAYING",
    ):
        monkeypatch.setattr(state, key, getattr(state, key))
    monkeypatch.setattr(state, "HISTORY", [])
    monkeypatch.setattr(state, "QUEUE", [])
    return tmp_path


@pytest.mark.parametrize("key", ["queue", "history"])
def test_normalization_runs_after_versioned_snapshot(monkeypatch, stores, key):
    entries = getattr(state, key.upper())
    lock = getattr(state, key.upper() + "_LOCK")
    entries.append({"url": "https://example.org/film", "title": "old"})
    persist = getattr(state, "persist_" + key)
    attr = f"_persistable_{key}_item"
    normalize = getattr(state, attr)
    entered, release = threading.Event(), threading.Event()
    seen = []

    def blocked(item):
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
            seen.append(item["title"])
        return normalize(item)

    monkeypatch.setattr(state, attr, blocked)
    with ThreadPoolExecutor(1) as pool:
        old = pool.submit(persist)
        try:
            assert entered.wait(2)
            assert lock.acquire(timeout=1)
            try:
                entries[0]["title"] = "new"
            finally:
                lock.release()
            assert persist()
        finally:
            release.set()
        assert not old.result()
    assert seen == ["old"]
    assert json.loads((stores / f"{key}.json").read_text())[key][0]["title"] == "new"


@pytest.mark.parametrize("paused", [True, False], ids=["standby", "rtsp"])
def test_tracker_only_flushes_changes(monkeypatch, stores, paused):
    item = {"url": "rtsp://example.org/cam", "history_id": "cam", "duration_sec": 60}
    position = 7.0 if paused else None
    state.update_session(
        now_playing=item,
        session_state="paused" if paused else "playing",
        pause_reason="cec" if paused else None,
        session_position=position,
        persist=False,
    )
    props = {"pause": paused, "time-pos": position, "duration": 60, "path": item["url"]}
    monkeypatch.setattr(player, "_is_playing", lambda: True)
    monkeypatch.setattr(player, "mpv_get_many", lambda names: props)
    monkeypatch.setattr(player, "_consume_mpv_queued_next_if_started", lambda props: False)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda: None)
    monkeypatch.setattr(player, "update_history_progress", lambda item: None)
    persist = Mock(wraps=state.persist_session)
    monkeypatch.setattr(state, "persist_session", persist)
    for _ in range(3):
        player._session_tracker_tick()
    persist.assert_not_called()
    if paused:
        props["time-pos"] = 7.02
        player._session_tracker_tick()
        persist.assert_not_called()
        props["time-pos"] = 7.06
        player._session_tracker_tick()
        assert state.SESSION_POSITION == 7.06
        props["duration"] = 61
        player._session_tracker_tick()
        assert state.NOW_PLAYING["duration_sec"] == 61
        props["pause"] = False
    else:
        state.update_session(pause_reason="cec", persist=False)
    player._session_tracker_tick()
    player._session_tracker_tick()
    assert state.SESSION_PAUSE_REASON is None
    assert persist.call_count == (3 if paused else 1)


@pytest.mark.parametrize("blocked_store", ["history", "session"])
def test_playback_flush_allows_retirement_and_preserves_newer_session(
    stores, monkeypatch, blocked_store
):
    state.update_session(now_playing=None, session_state="idle", persist=False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(player, "_load_stream_in_existing_mpv", lambda *a, **kw: True)
    monkeypatch.setattr(player, "_arm_playback_start_watchdog", lambda now: None)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda **kw: None)
    monkeypatch.setattr(player, "_mark_playback_transition", lambda: None)
    monkeypatch.setattr(player, "cec_auto_on_switch", lambda cec: False)
    monkeypatch.setattr(player, "_wait_for_resolved_media_availability", lambda item: None)
    entered, release = threading.Event(), threading.Event()
    reserve = state._Publisher.reserve
    publication = []

    def observe(pub):
        publication.append((pub._name, player._INTENT_LOCK.locked()))
        return reserve(pub)

    monkeypatch.setattr(state._Publisher, "reserve", observe)
    publish = state._Publisher.publish

    def blocked(pub, version, payload):
        if pub._name == blocked_store and not entered.is_set():
            entered.set()
            assert release.wait(5)
        return publish(pub, version, payload)

    monkeypatch.setattr(state._Publisher, "publish", blocked)
    with ThreadPoolExecutor(2) as pool:
        play = pool.submit(
            player.play_item,
            {"url": "https://example.org/movie.mp4", "title": "Test"},
            use_resolver=False,
            cec=False,
            clear_queue=False,
            mode="test",
        )
        try:
            assert entered.wait(2)
            assert state.NOW_PLAYING["history_id"] == state.HISTORY[0]["history_id"]
            assert publication == [("history", True), ("session", True)]
            pool.submit(player.retire_playback_intents, "stop").result(timeout=1)
            state.update_session(now_playing=None, session_state="idle")
        finally:
            release.set()
        play.result(timeout=3)
    assert json.loads((stores / "session.json").read_text())["session_state"] == "idle"
    assert json.loads((stores / "history.json").read_text())["history"][0]["title"] == "Test"


@pytest.fixture
def tracker(monkeypatch, stores):
    item = {"url": "rtsp://example.org/cam", "history_id": "cam"}
    state.update_session(now_playing=item, session_state="playing", pause_reason=None,
                         session_position=5)
    props = {"path": item["url"], "pause": True, "time-pos": 10}
    monkeypatch.setattr(player, "_is_playing", lambda: True)
    monkeypatch.setattr(player, "mpv_get_many", lambda names: props)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda: None)
    monkeypatch.setattr(player, "update_history_progress", lambda item: None)
    return props


def test_tracker_retries_failed_paused_write_once(stores, tracker, monkeypatch):
    import errno
    import os

    path = stores / "session.json"
    replace = os.replace
    attempts = []

    def fail_once(src, dst):
        if dst == str(path):
            attempts.append(dst)
            if len(attempts) == 1:
                raise OSError(errno.ENOSPC, "disk full")
        return replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_once)
    player._session_tracker_tick()
    assert state.SESSION_STATE == "paused" and state.SESSION_POSITION == 10
    assert json.loads(path.read_text())["session_position"] == 5
    for _ in range(3):
        player._session_tracker_tick()
    saved = json.loads(path.read_text())
    assert (saved["session_state"], saved["session_position"]) == ("paused", 10)
    assert len(attempts) == 2


@pytest.mark.parametrize("path,idle", [("", True), ("", False), ("rtsp://example.org/cam", True)])
def test_positionless_transition_preserves_paused_session(stores, tracker, path, idle):
    state.update_session(session_state="paused", pause_reason="cec")
    tracker.update({"path": path, "core-idle": idle, "pause": False, "time-pos": None})
    player._session_tracker_tick()
    assert (state.SESSION_STATE, state.SESSION_PAUSE_REASON) == ("paused", "cec")
    saved = json.loads((stores / "session.json").read_text())
    assert (saved["session_state"], saved["pause_reason"]) == ("paused", "cec")
    tracker.update({"path": state.NOW_PLAYING["url"], "core-idle": False})
    player._session_tracker_tick()
    assert (state.SESSION_STATE, state.SESSION_PAUSE_REASON) == ("playing", None)


@pytest.mark.parametrize("action", ["stop", "pause", "replace", "handoff", "start_paused"])
def test_plex_timeline_after_blocked_history_replace(stores, monkeypatch, action):
    import os

    from relaytv_app import playback_service
    from relaytv_app.integrations import plex_service

    state.update_session(now_playing=None, session_state="idle", persist=False)
    monkeypatch.setattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(player, "_load_stream_in_existing_mpv", lambda *a, **kw: True)
    monkeypatch.setattr(player, "_arm_playback_start_watchdog", lambda now: None)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda **kw: None)
    monkeypatch.setattr(player, "_mark_playback_transition", lambda: None)
    monkeypatch.setattr(player, "cec_auto_on_switch", lambda cec: False)
    monkeypatch.setattr(player, "_wait_for_resolved_media_availability", lambda item: None)
    monkeypatch.setattr(player, "update_history_progress", lambda *a, **kw: None)
    monkeypatch.setattr(player, "prefetch_now_playing_metadata", lambda now: None)
    monkeypatch.setattr(player, "mpv_set_result", lambda *a: {"error": "success"})
    monkeypatch.setattr(playback_service, "stop_all", lambda: None)
    monkeypatch.setattr(playback_service, "_sample_active_pos_and_duration",
                        lambda *a, **kw: (5, 50))
    monkeypatch.setattr(plex_service.catalog_service, "resolve_playback_item",
                        lambda item, **kw: dict(item, plex_stream_mode="direct"))
    reports = []
    monkeypatch.setattr(plex_service.catalog_service, "report_timeline",
                        lambda now, **kw: reports.append(kw["playback_state"]))
    entered, release = threading.Event(), threading.Event()
    replace = os.replace

    def blocked(src, dst):
        if dst == str(stores / "history.json"):
            entered.set()
            assert release.wait(8)
        return replace(src, dst)

    monkeypatch.setattr(os, "replace", blocked)
    item = {"url": "https://plex.invalid/movie.mp4", "provider": "plex", "plex_item_id": "film"}
    with ThreadPoolExecutor(2) as pool:
        play = pool.submit(player.play_item, item, use_resolver=False, cec=False,
                           clear_queue=False, mode="plex_play", pause=action == "start_paused")
        try:
            assert entered.wait(3)
            if action == "stop":
                pool.submit(playback_service.stop_current).result(timeout=2)
            elif action == "pause":
                pool.submit(playback_service.set_paused, True).result(timeout=2)
            elif action == "replace":
                player.claim_playback_intent()
            elif action == "handoff":
                state.update_session(now_playing={"url": "https://example.org/next.mp4"})
            assert plex_service.flush_pending_timelines()
        finally:
            release.set()
        play.result(timeout=3)
    assert plex_service.flush_pending_timelines()
    assert reports == {"stop": ["stopped"], "pause": ["paused"],
                       "replace": [], "handoff": [], "start_paused": ["paused"]}[action]


@pytest.mark.parametrize("path", ["", "   ", None])
def test_pathless_idle_zero_preserves_pause(tracker, path):
    state.update_session(session_state="paused", pause_reason="user")
    tracker.update({"path": path, "core-idle": True, "pause": False, "time-pos": 0})
    player._session_tracker_tick()
    assert (state.SESSION_STATE, state.SESSION_PAUSE_REASON, state.SESSION_POSITION) == (
        "paused", "user", 5,
    )


@pytest.mark.parametrize("action", ["pause", "stop", "replace", "handoff", "unchanged"])
def test_tracker_timeline_after_history_write(stores, monkeypatch, action):
    import os

    from relaytv_app import playback_service

    item = {"url": "https://plex.invalid/a", "history_id": "hist", "provider": "plex",
            "plex_item_id": "film"}
    state.update_session(now_playing=item, session_state="playing", session_position=5)
    state.HISTORY.append(dict(item))
    monkeypatch.setattr(player, "_HISTORY_PROGRESS_LAST_PERSIST", {})
    monkeypatch.setattr(player, "_is_playing", lambda: True)
    monkeypatch.setattr(player, "mpv_get_many", lambda names: {
        "path": item["url"], "pause": False, "time-pos": 10,
    })
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda: None)
    monkeypatch.setattr(player, "mpv_set_result", lambda *a: {"error": "success"})
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(playback_service, "can_preserve_closed_session", lambda: False)
    monkeypatch.setattr(playback_service, "stop_all", lambda: None)
    monkeypatch.setattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0)
    reports = []
    monkeypatch.setattr(player, "_emit_plex_timeline_from_now",
                        lambda now, status, **kw: reports.append(status))
    entered, release = threading.Event(), threading.Event()
    replace = os.replace

    def blocked(src, dst):
        if dst == str(stores / "history.json"):
            entered.set()
            assert release.wait(5)
        return replace(src, dst)

    monkeypatch.setattr(os, "replace", blocked)
    with ThreadPoolExecutor(2) as pool:
        tick = pool.submit(player._session_tracker_tick)
        try:
            assert entered.wait(2)
            if action == "pause":
                pool.submit(playback_service.set_paused, True).result(timeout=2)
            elif action == "stop":
                pool.submit(playback_service.stop_current).result(timeout=2)
            elif action == "replace":
                player.claim_playback_intent()
            elif action == "handoff":
                state.update_session(now_playing=dict(item, history_id="next"))
        finally:
            release.set()
        tick.result(timeout=2)
    assert reports == {"pause": ["paused"], "stop": ["stopped"], "replace": [],
                       "handoff": [], "unchanged": ["playing"]}[action]


def test_plex_drain_timeout_cleanup_allows_stop(stores, monkeypatch):
    from fastapi import HTTPException

    from relaytv_app import playback_service
    from relaytv_app.integrations import plex_service

    state.update_session(now_playing=None, session_state="idle", persist=False)
    monkeypatch.setattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(player, "_drm_qt_enabled", lambda: False)
    monkeypatch.setattr(player, "_wait_for_resolved_media_availability", lambda item: None)
    monkeypatch.setattr(playback_service, "stop_all", lambda: None)
    monkeypatch.setattr(plex_service.catalog_service, "resolve_playback_item", lambda item, **kw: item)
    monkeypatch.setattr(plex_service, "flush_pending_timelines", lambda: False)
    entered, release = threading.Event(), threading.Event()
    cleaned = []

    def cleanup(url):
        cleaned.append(url)
        entered.set()
        release.wait(5)

    monkeypatch.setattr(plex_service, "stop_transcode_stream", cleanup)
    item = {"provider": "plex", "plex_item_id": "new", "plex_stream_mode": "transcode",
            "url": "http://127.0.0.1:8787/plex/stream/new"}
    with ThreadPoolExecutor(2) as pool:
        play = pool.submit(player.play_item, item, use_resolver=False, cec=False,
                           clear_queue=False, mode="plex_play")
        try:
            assert entered.wait(2)
            pool.submit(playback_service.stop_current).result(timeout=1)
        finally:
            release.set()
        with pytest.raises(HTTPException) as exc:
            play.result(timeout=2)
    assert exc.value.status_code == 503
    assert cleaned == [item["url"]]
