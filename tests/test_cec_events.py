# SPDX-License-Identifier: GPL-3.0-only
"""Input and standby observations must stay responsive and own their playback."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from queue import Queue
from types import SimpleNamespace
import threading

import pytest

from relaytv_app import cec_controller, cec_events, playback_service, player, state

pytestmark = pytest.mark.native


@pytest.fixture
def media(monkeypatch):
    runtime = SimpleNamespace(paused=False, commands=[], hints=[], ack=True)
    settings = {"tv_auto_resume_on_return": "1"}
    monkeypatch.setenv("RELAYTV_CEC_PHYS_ADDR", "1000")
    monkeypatch.setattr(state, "get_settings", lambda: settings)
    monkeypatch.setattr(state, "TV_STATE", state.get_tv_state())
    monkeypatch.setattr(state, "NOW_PLAYING", {"url": "https://example.test/a"})
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(state, "SESSION_PAUSE_REASON", None)
    monkeypatch.setattr(state, "SESSION_POSITION", 0.0)
    monkeypatch.setattr(state, "SESSION_CONTROL_REVISION", 0)
    monkeypatch.setattr(state, "SESSION_PAUSE_REVISION", 0)
    monkeypatch.setattr(state, "persist_session", lambda: True)
    monkeypatch.setattr(state, "_persist_session_payload", lambda *args: True)
    monkeypatch.setattr(playback_service, "_CEC_PAUSE_OWNER", None)
    monkeypatch.setattr(player, "_PLAYBACK_INTENT", 10)
    monkeypatch.setattr(player, "maybe_take_over_tv", lambda *a, **kw: None)
    monkeypatch.setattr(player, "cec_monitor_enabled", lambda: True)
    monkeypatch.setattr(player, "_is_playing", lambda: True)
    monkeypatch.setattr(player, "_cec_notify_timelines", lambda *args: runtime.hints.append(args))
    monkeypatch.setattr(
        player, "_CEC_CONTROLLER_STATUS", cec_controller.default_controller_status()
    )
    monkeypatch.setattr(player, "_CEC_CONTROLLER_PROC", None)
    monkeypatch.setattr(player, "_CEC_MONITOR_STOP", threading.Event())
    monkeypatch.setattr(
        player,
        "_CEC_EVENTS",
        cec_events.CecEvents(player._CEC_EVENTS._target, player._apply_cec_event),
    )

    def sample(keys, *, fresh):
        assert fresh
        return {"pause": runtime.paused, "time-pos": 16.5}

    def control(prop, value):
        assert prop == "pause"
        runtime.commands.append(value)
        runtime.paused = value
        return {"error": "success", "ack_observed": runtime.ack}

    monkeypatch.setattr(player, "mpv_get_many", sample)
    monkeypatch.setattr(player, "mpv_set_result", control)
    yield runtime
    player._CEC_EVENTS.stop()


def leave():
    player._handle_tv_source_switch("2000", event="active_source")


def come_back():
    player._handle_tv_source_switch("1000", event="set_stream_path")


@pytest.mark.parametrize("reason", ["user", "temporary", "tv_standby", "input_changed", None])
def test_pause_without_live_ownership_survives_round_trip(media, reason):
    media.paused = True
    state.update_session(session_state="paused", pause_reason=reason)
    leave()
    player._pause_for_tv_standby()
    come_back()
    assert media.commands == media.hints == []
    assert state.get_pause_reason() == reason
    assert state.SESSION_STATE == "paused"


@pytest.mark.parametrize("paused", [True, None])
def test_uncertain_or_already_paused_runtime_is_never_claimed(media, paused):
    media.paused = paused
    leave()
    come_back()
    assert media.commands == media.hints == []


def test_pending_qt_control_grants_no_resume(media):
    media.ack = False
    leave()
    assert media.commands == [True]
    assert media.hints == []
    assert state.SESSION_STATE == "playing"
    assert playback_service._CEC_PAUSE_OWNER is None


def test_manual_pause_supersedes_cec_pause(media):
    leave()
    assert state.get_pause_reason() == "input_changed"
    playback_service.set_paused(True)
    player._pause_for_tv_standby()
    come_back()
    assert media.commands == [True, True]
    assert state.get_pause_reason() == "user"


def test_new_connection_cannot_resume_previous_pause(media):
    leave()
    cec_controller._handle_monitor_line(player._cec_bindings(), "NOTICE: unregistering client:")
    come_back()
    assert media.commands == [True]
    assert state.SESSION_STATE == "paused"


def test_controller_reads_and_coalesces_while_mpv_is_blocked(media, monkeypatch):
    lines = Queue()
    entered, release, observed, resumed = (threading.Event() for _ in range(4))
    proc = SimpleNamespace(pid=43, stdout=SimpleNamespace(readline=lines.get), poll=lambda: 0)
    monkeypatch.setattr(player.subprocess, "Popen", lambda *a, **kw: nullcontext(proc))
    sample = player.mpv_get_many
    observe = state.update_tv_state

    def read(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return sample(*args, **kwargs)

    def update(**patch):
        observe(**patch)
        if patch.get("tv_power_status") == "on":
            observed.set()

    def notify(now, target, position):
        if target == "playing":
            resumed.set()

    monkeypatch.setattr(player, "mpv_get_many", read)
    monkeypatch.setattr(state, "update_tv_state", update)
    monkeypatch.setattr(player, "_cec_notify_timelines", notify)
    monitor = threading.Thread(target=player._cec_monitor_loop, daemon=True)
    monitor.start()
    try:
        lines.put("TRAFFIC: [1] >> 4f:82:20:00")
        assert entered.wait(2)
        for _ in range(100):
            lines.put("TRAFFIC: [2] >> 0f:86:10:00")
            lines.put("TRAFFIC: [3] >> 4f:82:20:00")
        lines.put("TRAFFIC: [4] >> 0f:36")
        lines.put("TRAFFIC: [5] >> 0f:86:10:00")
        lines.put("TRAFFIC: [6] >> 01:90:00")
        assert observed.wait(2), "the monitor stalled behind mpv"
        assert state.get_tv_state()["active_source_phys_addr"] == "1000"
        assert len(player._CEC_EVENTS._pending) <= 3
        release.set()
        assert resumed.wait(2)
        assert media.commands == [True, False]
    finally:
        release.set()
        player._CEC_MONITOR_STOP.set()
        lines.put("")
        monitor.join(3)
    assert not monitor.is_alive()
    assert player._CEC_EVENTS._thread is None


@pytest.mark.parametrize("stage", ["read", "write"])
@pytest.mark.parametrize("retire", ["stop", "disconnect"])
def test_slow_mpv_completion_loses_ownership(media, monkeypatch, stage, retire):
    entered, release = threading.Event(), threading.Event()
    name = "mpv_get_many" if stage == "read" else "mpv_set_result"
    original = getattr(player, name)

    def slow(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(player, name, slow)
    with ThreadPoolExecutor(2) as pool:
        operation = pool.submit(leave)
        try:
            assert entered.wait(2)
            if retire == "stop":
                monkeypatch.setattr(player, "stop_mpv", lambda: None)
                pool.submit(playback_service.stop_all).result(timeout=2)
            else:
                player.stop_cec_monitor()
        finally:
            release.set()
        operation.result(timeout=2)
    assert media.commands == ([] if stage == "read" else [True])
    assert media.hints == []
    assert state.SESSION_STATE == "playing"


@pytest.mark.parametrize("competing", ["manual", "handoff"])
def test_delayed_departure_cannot_pause_new_control(media, monkeypatch, competing):
    entered, release = threading.Event(), threading.Event()
    apply = playback_service.apply_cec_event

    def slow(event):
        entered.set()
        assert release.wait(5)
        apply(event)

    monkeypatch.setattr(playback_service, "apply_cec_event", slow)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(leave)
        try:
            assert entered.wait(2)
            if competing == "manual":
                playback_service.set_paused(True)
                playback_service.set_paused(False)
            else:
                item = {"url": "https://example.test/b", "provider": "generic"}
                monkeypatch.setattr(state, "QUEUE", [item])
                monkeypatch.setattr(state, "persist_queue", lambda: True)
                monkeypatch.setattr(
                    player, "_MPV_UPNEXT_ARMED_ID", player._queue_item_identity(item)
                )
                monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_URL", item["url"])
                monkeypatch.setattr(player, "_add_history_entry", lambda now: None)
                monkeypatch.setattr(player, "update_history_progress", lambda *a, **kw: None)
                monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda **kw: None)
                assert player._consume_mpv_queued_next_if_started(
                    {"path": item["url"], "playlist-pos": 1, "time-pos": 0.5},
                    force_playlist_advance=True,
                )
                assert state.NOW_PLAYING["url"] == item["url"]
        finally:
            release.set()
        pending.result(timeout=2)
    assert player.current_playback_intent() == 10
    assert media.commands == ([True, False] if competing == "manual" else [])
    assert state.SESSION_STATE == "playing"


def test_tracker_cannot_publish_pre_pause_sample(media, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original = player.mpv_get_many

    def slow(keys, *, fresh=False):
        snapshot = original(keys, fresh=True)
        if not fresh:
            entered.set()
            assert release.wait(5)
        return snapshot

    monkeypatch.setattr(player, "mpv_get_many", slow)
    monkeypatch.setattr(player, "_consume_mpv_queued_next_if_started", lambda props: False)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda **kw: None)
    with ThreadPoolExecutor(1) as pool:
        tick = pool.submit(player._session_tracker_tick)
        try:
            assert entered.wait(2)
            leave()
        finally:
            release.set()
        tick.result(timeout=2)
    assert state.get_pause_reason() == "input_changed"
    assert state.SESSION_STATE == "paused"
    come_back()
    assert media.commands == [True, False]


def test_tracker_does_not_claim_mpv_effect_before_cec_commit(media, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original = player.mpv_set_result

    def slow(*args):
        result = original(*args)
        entered.set()
        assert release.wait(5)
        return result

    monkeypatch.setattr(player, "mpv_set_result", slow)
    monkeypatch.setattr(player, "_consume_mpv_queued_next_if_started", lambda props: False)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda **kw: None)
    monkeypatch.setattr(
        player, "mpv_get_many", lambda *a, **kw: {"pause": media.paused, "time-pos": 17.0}
    )
    with ThreadPoolExecutor(1) as pool:
        command = pool.submit(leave)
        try:
            assert entered.wait(2)
            player._session_tracker_tick()
        finally:
            release.set()
        command.result(timeout=2)
    assert state.get_pause_reason() == "input_changed"
    come_back()
    assert media.commands == [True, False]


@pytest.mark.parametrize("interrupt", ["leave", "disable", "stop_restart"])
def test_slow_return_is_cancelled_before_unpause(media, monkeypatch, interrupt):
    leave()
    entered, release, done = (threading.Event() for _ in range(3))
    original = player.mpv_get_many
    worker = player._CEC_EVENTS
    apply = worker._apply

    def slow(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    def observe(event):
        apply(event)
        done.set()

    monkeypatch.setattr(player, "mpv_get_many", slow)
    monkeypatch.setattr(worker, "_apply", observe)
    worker.start()
    worker.submit("returned")
    try:
        assert entered.wait(2)
        if interrupt == "leave":
            worker.submit("input_changed")
        elif interrupt == "disable":
            state.get_settings()["tv_auto_resume_on_return"] = "0"
        else:
            old_thread = worker._thread
            worker.stop(timeout=0)
            worker.start()
            assert worker._thread is not old_thread
    finally:
        release.set()
    assert done.wait(2)
    if interrupt == "stop_restart":
        old_thread.join(2)
        assert not old_thread.is_alive()
    assert media.commands == [True]
    assert state.SESSION_STATE == "paused"


def test_stop_while_persisting_retires_timeline(media, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def slow():
        assert not player.MPV_LOCK.locked()
        entered.set()
        assert release.wait(5)

    monkeypatch.setattr(state, "persist_session", slow)
    monkeypatch.setattr(player, "stop_mpv", lambda: None)
    with ThreadPoolExecutor(1) as pool:
        command = pool.submit(leave)
        try:
            assert entered.wait(2)
            playback_service.stop_all()
        finally:
            release.set()
        command.result(timeout=2)
    assert media.commands == [True]
    assert media.hints == []


@pytest.mark.parametrize("outcome", ["confirmed", "failed", "unrelated", "missing", "disconnect"])
def test_delayed_qt_pause_ack_must_confirm_this_request(media, monkeypatch, outcome):
    """The Pi can finish the original pause after the fast control wait."""
    waiting = threading.Event()
    release = threading.Event()
    control = player.mpv_set_result
    monkeypatch.setenv("RELAYTV_QT_RUNTIME_CONTROL_WAIT_SEC", "0.45")
    monkeypatch.setenv("RELAYTV_QT_RUNTIME_PAUSE_WAIT_SEC", "0.05")

    def pending(prop, value):
        result = control(prop, value)
        if value:
            result.update(ack_observed=False, request_id="cec-pause")
        return result

    def telemetry(**kwargs):
        waiting.set()
        assert release.wait(2)
        return {
            "last_control_request_id": "other" if outcome == "unrelated" else "cec-pause",
            "last_control_handled": 123.0,
            "last_control_ok": None if outcome == "missing" else outcome != "failed",
        }

    monkeypatch.setattr(player, "mpv_set_result", pending)
    monkeypatch.setattr(player, "qt_shell_runtime_telemetry", telemetry)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pause = pool.submit(leave)
        try:
            assert waiting.wait(1)
            assert playback_service._CEC_PAUSE_OWNER is None
            if outcome == "disconnect":
                player._CEC_EVENTS.reset()
        finally:
            release.set()
        pause.result(timeout=2)

    come_back()
    if outcome == "confirmed":
        assert media.commands == [True, False]
        assert [hint[1] for hint in media.hints] == ["paused", "playing"]
    else:
        assert media.commands == [True]
        assert media.hints == []
        assert playback_service._CEC_PAUSE_OWNER is None


@pytest.mark.parametrize(
    "path,duplicate",
    [
        ("https://example.test/video?id=B", False),
        (None, False),
        (" ", False),
        ("https://example.test/video?id=A", True),
    ],
)
def test_cec_during_unpublished_playlist_handoff(media, monkeypatch, path, duplicate):
    """mpv is on B while the tracker prepares the queue and session transition."""
    old = "https://example.test/video?id=A"
    new = old if duplicate else "https://example.test/video?id=B"
    item = {"url": new, "provider": "generic"}
    monkeypatch.setattr(state, "NOW_PLAYING", {"url": old})
    monkeypatch.setattr(state, "QUEUE", [item])
    monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_ID", player._queue_item_identity(item))
    monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_URL", new)
    monkeypatch.setattr(player, "_add_history_entry", lambda now: None)
    monkeypatch.setattr(player, "update_history_progress", lambda *a, **kw: None)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda **kw: None)
    entered, release, completed = (threading.Event() for _ in range(3))

    def prepare_handoff(now):
        entered.set()
        assert release.wait(5)
        return True

    def sample(keys, *, fresh=False):
        # Either field can arrive first. Identical entries can only be
        # distinguished by playlist position while publication is stalled.
        props = {
            "pause": False,
            "playlist-pos": 1 if not fresh or duplicate else None,
            "time-pos": 0.5,
            "path": path if fresh else new,
        }
        return {key: props.get(key) for key in keys}

    apply = playback_service.apply_cec_event

    def observe(event):
        apply(event)
        completed.set()

    monkeypatch.setattr(player, "_natural_end_item_completed", prepare_handoff)
    monkeypatch.setattr(state, "persist_queue", lambda: True)
    monkeypatch.setattr(player, "mpv_get_many", sample)
    monkeypatch.setattr(playback_service, "apply_cec_event", observe)
    player._CEC_EVENTS.start()
    with ThreadPoolExecutor(1) as pool:
        tracker = pool.submit(player._session_tracker_tick)
        try:
            assert entered.wait(2)
            assert state.NOW_PLAYING["url"] == old and state.QUEUE == [item]
            player._CEC_EVENTS.submit("input_changed")
            assert completed.wait(2)
            assert media.commands == media.hints == []
            assert state.SESSION_STATE == "playing" and state.get_pause_reason() is None
        finally:
            release.set()
        tracker.result(timeout=2)
    assert state.NOW_PLAYING["url"] == new and not state.QUEUE
    leave()
    assert media.commands == [True]


@pytest.mark.parametrize(
    "item,path",
    [
        (
            {"url": "https://example.test/video?id=A&token=old"},
            "https://example.test/video?token=new&id=A",
        ),
        (
            {
                "provider": "upload",
                "url": "http://relay.test/uploads/a",
                "stream": "/data/uploads/a.mp4",
            },
            "/data/uploads/a.mp4",
        ),
        ({"provider": "upload", "stream": "/data/uploads/a.mp4"}, None),
    ],
)
def test_cec_accepts_same_media_and_ingest_paths(media, monkeypatch, item, path):
    monkeypatch.setattr(state, "NOW_PLAYING", item)
    monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_ID", "next" if path else "")
    monkeypatch.setattr(
        player, "_MPV_UPNEXT_ARMED_URL", "https://example.test/next" if path else ""
    )
    monkeypatch.setattr(player, "_AUTO_NEXT_TRANSITION", False)
    monkeypatch.setattr(
        player, "mpv_get_many", lambda keys, *, fresh: {"pause": media.paused, "path": path}
    )
    leave()
    come_back()
    assert media.commands == [True, False]


def test_cec_return_rejects_new_video_at_shared_endpoint(media, monkeypatch):
    monkeypatch.setattr(state, "NOW_PLAYING", {"url": "https://example.test/watch?v=first"})
    monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_ID", "next")
    current = {"path": state.NOW_PLAYING["url"]}
    monkeypatch.setattr(
        player, "mpv_get_many", lambda keys, *, fresh: {"pause": media.paused, **current}
    )
    leave()
    current["path"] = "https://example.test/watch?v=second"
    come_back()
    assert media.commands == [True]
    assert state.get_pause_reason() == "input_changed"


def test_cec_needs_a_known_source_during_auto_next(media, monkeypatch):
    monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_ID", "")
    monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_URL", "")
    monkeypatch.setattr(player, "_AUTO_NEXT_TRANSITION", True)
    monkeypatch.setattr(state, "NOW_PLAYING", {"title": "Movie"})
    monkeypatch.setattr(
        player, "mpv_get_many", lambda *a, **kw: {"pause": False, "path": "/data/unknown.mp4"}
    )
    player._pause_for_tv_standby()
    assert media.commands == media.hints == []
    assert state.SESSION_STATE == "playing"


def test_duplicate_playlist_item_needs_position_for_control(media, monkeypatch):
    url = state.NOW_PLAYING["url"]
    monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_URL", url)
    sample = {"path": url, "pause": False}
    monkeypatch.setattr(player, "mpv_get_many", lambda keys, *, fresh: dict(sample))
    leave()
    assert media.commands == []
    sample["playlist-pos"] = 0
    leave()
    assert media.commands == [True]
