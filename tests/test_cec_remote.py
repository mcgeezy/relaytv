# SPDX-License-Identifier: GPL-3.0-only
"""TV controls through the real consumer, session service and mpv command adapters."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from queue import Queue
import threading
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from relaytv_app import (
    cec_controller,
    cec_events,
    cec_policy,
    cec_remote,
    playback_service,
    player,
    state,
)
from relaytv_app.integrations import jellyfin_service
from relaytv_app.main import create_app

pytestmark = pytest.mark.native
PLAY, STOP, PAUSE, BACK, FORWARD, TOGGLE = 0x44, 0x45, 0x46, 0x48, 0x49, 0x61
URL = "https://example.test/movie.mp4"


@pytest.fixture
def media(monkeypatch):
    for name in ("RELAYTV_CEC", "RELAYTV_CEC_ENABLED", "RELAYTV_CEC_MONITOR"):
        monkeypatch.delenv(name, raising=False)
    settings = {"cec_enabled": "1", "tv_remote_enabled": "1", "tv_auto_resume_on_return": "1"}
    runtime = SimpleNamespace(
        settings=settings,
        writes=[],
        reads=[],
        hints=[],
        takeovers=[],
        saved=[],
        ack=True,
        props={
            "path": URL,
            "playlist-pos": 0,
            "time-pos": 25.0,
            "duration": 100.0,
            "pause": False,
            "eof-reached": False,
            "seekable": True,
        },
        done=Queue(),
    )
    for name, value in {
        "SETTINGS": settings,
        "NOW_PLAYING": {"url": URL, "started": 1},
        "SESSION_STATE": "playing",
        "SESSION_PAUSE_REASON": None,
        "SESSION_POSITION": None,
        "SESSION_CONTROL_REVISION": 0,
        "SESSION_PAUSE_REVISION": 0,
        "AUTO_NEXT_SUPPRESS_UNTIL": 0,
    }.items():
        monkeypatch.setattr(state, name, value)
    monkeypatch.setattr(state, "persist_session", lambda: runtime.saved.append(state.SESSION_STATE))
    monkeypatch.setattr(state, "_persist_session_payload", lambda *args: True)
    monkeypatch.setattr(playback_service, "_CEC_PAUSE_OWNER", None)
    monkeypatch.setattr(playback_service, "_TEMP_PLAYBACK_STACK", [])
    for name, value in {
        "MPV_PROC": SimpleNamespace(poll=lambda: None),
        "IPC_PATH": "",
        "_PLAYBACK_INTENT": 10,
        "_PLAYBACK_TRANSITION_UNTIL": 0.0,
        "_RECENT_JELLYFIN_STOP": {},
        "_PLAYBACK_LOAD_STARTED_INTENT": 10,
        "_PLAYBACK_PUBLISHED_INTENT": 10,
        "_PLAYBACK_ACTIVE_INTENTS": set(),
        "_PLAYBACK_SEEK_STATE": {},
        "_MPV_UPNEXT_ARMED_ID": None,
        "_MPV_UPNEXT_ARMED_URL": None,
        "_MPV_PROP_CACHE": {},
        "_MPV_PROP_KEY_TS": {},
        "_MPV_PROP_CACHE_TS": 0.0,
        "_CEC_EVENTS": cec_events.CecEvents(player._CEC_EVENTS._target, player._apply_cec_event),
    }.items():
        monkeypatch.setattr(player, name, value)

    def sample(batch, **kwargs):
        runtime.reads.append(threading.current_thread())
        return [{"error": "success", "data": runtime.props.get(p["command"][1])} for p in batch]

    def write(cmd, **kwargs):
        runtime.writes.append(cmd)
        if cmd[0] == "seek":
            runtime.props["time-pos"] = cmd[1]
        else:
            runtime.props[cmd[1]] = cmd[2]
        return {"error": "success", "ack_observed": runtime.ack}

    def timeline(now, target, **kwargs):
        runtime.hints.append((target, player.MPV_LOCK.owned_by_current_thread()))

    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(player, "_qt_mpv_sample", lambda keys: (None, False))
    monkeypatch.setattr(player, "_mpv_ipc_request_many", sample)
    monkeypatch.setattr(player, "_qt_shell_runtime_accepts_mpv_commands", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_runtime_submit_command", write)
    monkeypatch.setattr(player, "_emit_plex_timeline_from_now", timeline)
    monkeypatch.setattr(player, "maybe_take_over_tv", lambda *a, **k: runtime.takeovers.append(a))
    monkeypatch.setattr(player, "cec_send", runtime.takeovers.append)
    monkeypatch.setattr(player, "stop_playback_keep_qt_shell", lambda: False)
    monkeypatch.setattr(player, "stop_mpv", lambda: runtime.writes.append(["stop"]))
    monkeypatch.setattr(player, "close_postlive_relay_for_item", lambda *a, **k: None)
    monkeypatch.setattr(player, "update_history_progress", lambda *a, **k: None)

    apply = playback_service.apply_cec_remote

    def observed(press):
        try:
            apply(press)
        except Exception as exc:
            runtime.done.put(exc)
            raise
        else:
            runtime.done.put(press.button)

    monkeypatch.setattr(playback_service, "apply_cec_remote", observed)
    cec_remote.start()
    yield runtime
    thread = cec_remote._thread
    cec_remote.stop()
    if thread:
        thread.join(3)
        assert not thread.is_alive()
    assert runtime.takeovers == []


def completed(media):
    result = media.done.get(timeout=2)
    if isinstance(result, Exception):
        raise result
    return result


def press(media, key):
    cec_remote.submit(key)
    cec_remote.submit(None)
    return completed(media)


@contextmanager
def blocked(monkeypatch, name, owner=player):
    entered, release = threading.Event(), threading.Event()
    original = getattr(owner, name)

    def slow(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, name, slow)
    try:
        yield entered
    finally:
        release.set()


def test_in_place_controls_and_remapping(media):
    assert cec_remote.DEFAULT_MAPPING is cec_policy.REMOTE_DEFAULT_MAPPING
    assert cec_remote.ACTIONS is cec_policy.REMOTE_ACTIONS
    press(media, PLAY)
    assert not media.writes
    press(media, PAUSE)
    assert state.get_pause_reason() == "user"
    press(media, PLAY)
    assert state.get_pause_reason() is None
    press(media, TOGGLE)
    media.settings["tv_remote_mapping"] = {"rewind": "toggle", "stop": "none"}
    press(media, STOP)
    press(media, BACK)
    assert media.writes == [["set_property", "pause", v] for v in (True, False, True, False)]
    assert media.saved == ["paused", "playing"] * 2
    assert media.hints == [(s, False) for s in media.saved]
    assert player.current_playback_intent() == 10


def test_manual_remote_pause_retires_automatic_resume(media):
    events = player._CEC_EVENTS
    playback_service.apply_cec_event(events.capture("input_changed"))
    assert state.get_pause_reason() == "input_changed"
    press(media, PAUSE)
    playback_service.apply_cec_event(events.capture("returned"))
    assert state.get_pause_reason() == "user"
    assert media.props["pause"] is True
    assert state.SESSION_STATE == "paused"


def test_seek_keeps_manual_pause_and_records_only_confirmed_position(media):
    press(media, PAUSE)
    press(media, BACK)
    assert player.active_playback_seek_baseline()[0] == 15
    press(media, FORWARD)
    assert player.active_playback_seek_baseline()[0] == 25
    media.ack = False
    press(media, FORWARD)
    assert player.active_playback_seek_baseline()[0] == 25
    assert media.writes[1:] == [["set_property", "time-pos", p] for p in (15, 25, 35)]
    assert state.get_pause_reason() == "user"


@pytest.mark.parametrize("case", ["rtsp", "live", "conversion", "unseekable", "unknown", "invalid"])
def test_no_restart_for_unsupported_seek(media, case):
    if case == "rtsp":
        state.NOW_PLAYING.update(provider="rtsp")
    elif case == "live":
        state.NOW_PLAYING.update(is_live=True)
    elif case == "conversion":
        state.NOW_PLAYING.update(provider="plex", plex_stream_mode="transcode", plex_item_id="1")
    elif case == "unseekable":
        media.props["seekable"] = False
    elif case == "unknown":
        media.props["time-pos"] = None
    else:
        media.props["duration"] = float("nan")
    press(media, BACK)
    assert not media.writes
    assert player.active_playback_seek_baseline() is None


def test_stop_closes_once_and_keeps_resume_and_queue(media, monkeypatch):
    monkeypatch.setattr(state, "QUEUE", [{"url": URL}])
    press(media, STOP)
    assert player.current_playback_intent() == 11
    assert state.SESSION_STATE == "closed"
    assert state.NOW_PLAYING["closed"] and state.NOW_PLAYING["resume_pos"] == 25
    assert state.SESSION_POSITION == 25
    assert state.AUTO_NEXT_SUPPRESS_UNTIL > 0 and state.QUEUE == [{"url": URL}]
    assert media.hints == [("stopped", False)]
    assert media.writes == [["stop"]]
    assert media.saved == ["closed"]


@pytest.mark.parametrize("key", [PLAY, STOP, PAUSE, TOGGLE, BACK, FORWARD])
def test_idle_closed_or_unknown_cannot_schedule_media(media, monkeypatch, key):
    with cec_remote._condition:
        for session in ("closed", "idle"):
            monkeypatch.setattr(state, "SESSION_STATE", session)
            cec_remote.submit(key)
            cec_remote.submit(None)
            assert cec_remote._pending is None
        monkeypatch.setattr(state, "SESSION_STATE", "playing")
        monkeypatch.setattr(state, "NOW_PLAYING", None)
        cec_remote.submit(key)
        assert cec_remote._pending is None
    assert media.reads == media.writes == []


@pytest.mark.parametrize("case", ["default", "disabled", "monitor", "invalid", "none"])
def test_disabled_controls_do_not_even_probe_mpv(media, case):
    if case == "default":
        media.settings.pop("tv_remote_enabled")
    elif case == "disabled":
        media.settings["tv_remote_enabled"] = "0"
    elif case == "monitor":
        media.settings["cec_enabled"] = "0"
    else:
        media.settings["tv_remote_mapping"] = {"stop": case}
    press(media, STOP)
    assert media.reads == media.writes == []


@pytest.mark.parametrize(
    "case", ["gone", "mismatch", "paused", "missing", "eof", "handoff", "loading"]
)
def test_stop_needs_fresh_matching_runtime(media, monkeypatch, case):
    if case == "gone":
        monkeypatch.setattr(player, "MPV_PROC", None)
    elif case == "mismatch":
        media.props["path"] = "https://example.test/other"
    elif case == "paused":
        media.props["pause"] = None
    elif case == "missing":
        media.props["path"] = ""
    elif case == "eof":
        media.props["eof-reached"] = True
    elif case == "handoff":
        monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_URL", URL)
        media.props["playlist-pos"] = 1
    else:
        monkeypatch.setattr(player, "_PLAYBACK_LOAD_STARTED_INTENT", 11)
    player._mpv_cache_update(dict(media.props, path=URL, pause=False, **{"eof-reached": False}))
    press(media, STOP)
    assert not media.writes and not media.saved
    assert player.current_playback_intent() == 10
    assert state.AUTO_NEXT_SUPPRESS_UNTIL == 0


def test_repeat_timeout_runs_from_last_frame_and_release_is_immediate(media, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(cec_remote, "monotonic", lambda: clock[0])
    cec_remote.submit(TOGGLE)
    completed(media)
    with cec_remote._condition:
        for _ in range(20):
            clock[0] += 0.2
            cec_remote.submit(TOGGLE)
            assert cec_remote._pending is None
        clock[0] += 1.0
        cec_remote.submit(TOGGLE)
    completed(media)
    cec_remote.submit(None)
    press(media, TOGGLE)
    assert media.saved == ["paused", "playing", "paused"]


def test_reader_never_waits_for_playback_or_settings_and_pending_is_bounded(media, monkeypatch):
    def flood():
        for _ in range(200):
            cec_remote.submit(BACK)
            cec_remote.submit(FORWARD)
        cec_remote.submit(STOP)

    with ThreadPoolExecutor(1) as pool:
        with blocked(monkeypatch, "_mpv_ipc_request_many") as entered:
            cec_remote.submit(PAUSE)
            assert entered.wait(2)
            with player._INTENT_LOCK, state.SESSION_LOCK, state.SETTINGS_LOCK:
                pool.submit(flood).result(timeout=1)
                assert cec_remote._pending.button == "stop"
                pool.submit(cec_remote.reset).result(timeout=1)
                assert cec_remote._pending is None
                pool.submit(cec_remote.submit, PAUSE).result(timeout=1)
        assert completed(media) == "pause"
        assert completed(media) == "pause"
    assert len(media.reads) == 2 and len(set(media.reads)) == 1
    assert media.writes == [["set_property", "pause", True]]


def test_restart_during_ipc_keeps_one_consumer_and_drops_old_work(media, monkeypatch):
    original = cec_remote._thread
    with blocked(monkeypatch, "_mpv_ipc_request_many") as entered:
        cec_remote.submit(TOGGLE)
        assert entered.wait(2)
        cec_remote.submit(STOP)
        cec_remote.stop()
        cec_remote.submit(PLAY)
        assert cec_remote._pending is None
        cec_remote.start()
        cec_remote.start()
        assert cec_remote._thread is original
        cec_remote.submit(STOP)
    assert completed(media) == "play_pause"
    assert completed(media) == "stop"
    assert media.writes == [["stop"]]


@pytest.mark.parametrize("key", [STOP, PAUSE, FORWARD])
@pytest.mark.parametrize(
    "retire", ["intent", "control", "pause", "identity", "disconnect", "disable", "remap", "expire"]
)
def test_stale_read_cannot_issue_command(media, monkeypatch, key, retire):
    with blocked(monkeypatch, "_mpv_ipc_request_many") as entered:
        cec_remote.submit(key)
        assert entered.wait(2)
        if retire == "intent":
            player.claim_playback_intent()
        elif retire == "control":
            state.update_session(new_control=True, persist=False)
        elif retire == "pause":
            state.update_session(session_state="paused", pause_reason="user", persist=False)
        elif retire == "identity":
            state.update_session(now_playing={"url": URL, "started": 2}, persist=False)
        elif retire == "disconnect":
            cec_remote.reset()
        elif retire == "disable":
            media.settings["tv_remote_enabled"] = "0"
        elif retire == "remap":
            media.settings["tv_remote_mapping"] = dict.fromkeys(cec_remote.DEFAULT_MAPPING, "play")
        else:
            monkeypatch.setattr(cec_remote, "monotonic", lambda: float("inf"))
    completed(media)
    assert media.writes == media.saved == media.hints == []
    assert state.AUTO_NEXT_SUPPRESS_UNTIL == 0
    assert player.current_playback_intent() == (11 if retire == "intent" else 10)


@pytest.mark.parametrize("key", [TOGGLE, BACK])
@pytest.mark.parametrize("retire", ["intent", "disconnect", "disable", "manual", "unconfirmed"])
def test_late_ack_cannot_commit_over_winner(media, monkeypatch, key, retire):
    with blocked(monkeypatch, "_qt_shell_runtime_submit_command") as entered:
        cec_remote.submit(key)
        assert entered.wait(2)
        if retire == "intent":
            player.retire_playback_intents("stop")
        elif retire == "disconnect":
            cec_remote.reset()
        elif retire == "disable":
            media.settings["tv_remote_enabled"] = "0"
        elif retire == "manual":
            state.update_session(new_control=True, persist=False)
        else:
            media.ack = False
    completed(media)
    assert len(media.writes) == 1
    assert media.saved == media.hints == []
    assert state.SESSION_STATE == "playing" and state.get_pause_reason() is None
    assert player.active_playback_seek_baseline() is None


def test_stop_does_not_retire_play_claimed_during_teardown(media, monkeypatch):
    with blocked(monkeypatch, "stop_playback_keep_qt_shell") as entered:
        cec_remote.submit(STOP)
        assert entered.wait(2)
        with ThreadPoolExecutor(1) as pool:
            new_play = pool.submit(player.claim_playback_intent).result(timeout=1)
    completed(media)
    assert media.writes == [["stop"]]
    assert player.current_playback_intent() == new_play == 12


def test_queued_stop_after_manual_pause_is_stale(media):
    with player.MPV_LOCK:
        cec_remote.submit(STOP)
        playback_service.mark_paused(True)
        media.props["pause"] = True
    completed(media)
    assert media.writes == media.reads == []
    assert state.get_pause_reason() == "user"
    assert player.current_playback_intent() == 10


def test_controller_disconnect_while_ack_waits_to_commit(media, monkeypatch):
    monkeypatch.setattr(
        player, "_CEC_CONTROLLER_STATUS", cec_controller.default_controller_status()
    )
    monkeypatch.setattr(player, "_CEC_MONITOR_STOP", threading.Event())
    bus = player._cec_bindings()
    bus.on_tv_state = lambda **kwargs: None

    def line(text):
        cec_controller._handle_monitor_line(bus, text)

    register = "NOTICE: CEC client registered: logical address(es) = Playback 1 (4), physical address: 1.0.0.0"
    line(register)
    with blocked(monkeypatch, "run_if_playback_intent_current") as entered:
        line("TRAFFIC: [1] >> 04:44:46")
        assert entered.wait(2)
        line("NOTICE: unregistering client: Playback 1 (4)")
    completed(media)
    assert media.saved == media.hints == []
    assert state.SESSION_STATE == "playing"
    line(register)
    media.props["pause"] = False
    line("TRAFFIC: [2] >> 04:44:46")
    line("TRAFFIC: [3] >> 04:45")
    completed(media)
    assert media.saved == ["paused"]


def test_disabled_press_cannot_be_enabled_while_waiting_for_settings(media, monkeypatch):
    media.settings["tv_remote_enabled"] = "0"
    monkeypatch.setattr(state, "_SETTINGS_MUTATION_VERSION", 4)
    monkeypatch.setattr(state, "_SETTINGS_BASE_SNAPSHOT", None)
    monkeypatch.setattr(
        state,
        "_SETTINGS_PUBLISHER",
        SimpleNamespace(
            reserve=lambda: 5,
            publish=lambda *args: True,
        ),
    )
    with blocked(monkeypatch, "get_settings", owner=state) as waiting:
        cec_remote.submit(STOP)
        assert waiting.wait(2)
        state.update_settings({"tv_remote_enabled": "1"})
    completed(media)
    assert state.get_settings()["tv_remote_enabled"] == "1"
    assert media.writes == media.reads == []
    press(media, PAUSE)
    assert media.saved == ["paused"]


def test_worker_survives_failed_command_without_exposing_details(media, monkeypatch, caplog):
    original = player._qt_shell_runtime_submit_command

    def fail(cmd, **kw):
        raise RuntimeError("sensitive IPC details")

    monkeypatch.setattr(player, "_qt_shell_runtime_submit_command", fail)
    cec_remote.submit(PAUSE)
    assert isinstance(media.done.get(timeout=2), RuntimeError)
    assert not media.saved
    monkeypatch.setattr(player, "_qt_shell_runtime_submit_command", original)
    cec_remote.submit(None)
    press(media, PAUSE)
    assert media.saved == ["paused"]
    assert "cec_remote_failed error=RuntimeError" in caplog.text
    assert "sensitive IPC details" not in caplog.text


@pytest.mark.parametrize(("key", "expected"), [(BACK, 20.0), (FORWARD, 28.5)])
def test_live_seek_clamps_to_newest_dvr_range(media, key, expected):
    state.NOW_PLAYING.update(is_live=True)
    media.props["duration"] = None
    media.props["demuxer-cache-state"] = {
        "seekable-ranges": [{"start": 0, "end": 16}, {"start": 20, "end": 29}]
    }
    press(media, key)
    assert media.writes == [["set_property", "time-pos", expected]]


def test_stop_does_not_save_a_resume_offset_for_rtsp(media):
    state.NOW_PLAYING.update(provider="rtsp", resume_pos=5.5)
    press(media, STOP)
    assert state.SESSION_STATE == "closed"
    assert state.SESSION_POSITION is None and "resume_pos" not in state.NOW_PLAYING


def test_stop_loses_to_play_at_retirement(media, monkeypatch):
    with blocked(monkeypatch, "_remote_stop", owner=playback_service) as entered:
        cec_remote.submit(STOP)
        assert entered.wait(2)
        new_play = player.claim_playback_intent()
    completed(media)
    assert player.current_playback_intent() == new_play == 11
    assert media.writes == media.saved == media.hints == []
    assert state.SESSION_STATE == "playing" and state.AUTO_NEXT_SUPPRESS_UNTIL == 0


@contextmanager
def delayed_forward_sample(monkeypatch):
    """Hold a completed remote read, leaving HTTP reads and writes free to run."""
    entered, release = threading.Event(), threading.Event()
    sample = player.mpv_get_many

    def slow(*args, **kwargs):
        props = sample(*args, **kwargs)
        if threading.current_thread() is cec_remote._thread:
            entered.set()
            assert release.wait(5)
        return props

    monkeypatch.setattr(player, "mpv_get_many", slow)
    cec_remote.submit(FORWARD)
    try:
        assert entered.wait(2)
        yield
    finally:
        release.set()


@pytest.mark.parametrize("qt", [True, False])
@pytest.mark.parametrize(("path", "sec"), [("/seek_abs", 180), ("/seek", 155)])
def test_newer_http_seek_wins_over_delayed_remote_sample(media, monkeypatch, path, sec, qt):
    media.props["duration"] = 300
    client = TestClient(create_app(testing=True))

    def seek(payload):
        cmd = payload["command"]
        media.writes.append(cmd)
        if cmd[0] == "set_property":
            media.props[cmd[1]] = cmd[2]
        else:
            media.props["time-pos"] = cmd[1] + (25 if cmd[2] == "relative" else 0)
        return {"error": "success"}

    if not qt:
        monkeypatch.setattr(player, "_qt_shell_runtime_accepts_mpv_commands", lambda: False)
        monkeypatch.setattr(player, "_qt_shell_runtime_preferred", lambda: False)
        monkeypatch.setattr(player, "_mpv_ipc_request", seek)
    with delayed_forward_sample(monkeypatch):
        assert client.post(path, json={"sec": sec}).status_code == 200
        assert media.props["time-pos"] == 180
        assert player.active_playback_seek_baseline()[0] == 180
    completed(media)
    assert len(media.writes) == 1
    assert media.props["time-pos"] == 180
    assert player.active_playback_seek_baseline()[0] == 180


def test_live_http_seek_retires_remote_sample_without_a_vod_baseline(media, monkeypatch):
    state.NOW_PLAYING.update(is_live=True)
    media.props["demuxer-cache-state"] = {"seekable-ranges": [{"start": 0, "end": 200}]}
    client = TestClient(create_app(testing=True))
    with delayed_forward_sample(monkeypatch):
        assert client.post("/playback/live").status_code == 200
    completed(media)
    assert media.writes == [["seek", 199.5, "absolute+exact"]]
    assert player.active_playback_seek_baseline() is None


@pytest.mark.parametrize("position", [25.0, None])
def test_remote_stop_reports_captured_jellyfin_session_after_replacement(
    media, monkeypatch, position
):
    state.NOW_PLAYING.update(
        provider="jellyfin",
        jellyfin_item_id="old",
        jellyfin_play_session_id="play-old",
        jellyfin_media_source_id="source-old",
    )
    media.props["time-pos"] = position
    state.SESSION_POSITION = 19.0
    monkeypatch.setenv("RELAYTV_JELLYFIN_RECENT_STOP_SUPPRESS_SEC", "6")
    monkeypatch.setattr(
        jellyfin_service, "_active_configured_server_url", lambda: "https://example.test"
    )
    for name in (
        "_OUTBOUND_REPORT_SEQ",
        "_OUTBOUND_STOPPED_SEQ",
        "_OUTBOUND_STOPPED_TARGET",
        "_OUTBOUND_STOPPED_INTENT",
    ):
        monkeypatch.setattr(jellyfin_service, name, getattr(jellyfin_service, name))
    reports = Queue()
    progress = []

    def stopped(payload):
        reports.put(payload)
        return {"suppressed_duplicate_stopped": True}

    receiver = jellyfin_service.jellyfin_receiver
    monkeypatch.setattr(receiver, "send_progress_payload_once", progress.append)
    monkeypatch.setattr(receiver, "send_playback_stopped_once", stopped)
    with blocked(monkeypatch, "persist_session", owner=state) as entered:
        cec_remote.submit(STOP)
        assert entered.wait(2)
        assert player.claim_playback_intent() == 12
        with player.MPV_LOCK:
            state.update_session(
                session_state="playing",
                session_position=98.0,
                new_control=True,
                persist=False,
                now_playing={"url": URL, "provider": "jellyfin", "jellyfin_item_id": "new"},
            )
    completed(media)
    assert state.NOW_PLAYING["jellyfin_item_id"] == "new"
    assert player.recent_jellyfin_stop_matches(item_id="old", media_source_id="source-old")
    payload = reports.get(timeout=2)
    assert progress == [payload]
    assert payload["ItemId"] == "old" and payload["PlaySessionId"] == "play-old"
    assert payload["MediaSourceId"] == "source-old"
    assert payload["PositionTicks"] == (25 if position is not None else 19) * 10_000_000
    assert payload["RunTimeTicks"] == 100 * 10_000_000
    assert jellyfin_service._OUTBOUND_STOPPED_INTENT == 11


def test_inflight_http_seek_excludes_an_older_remote_write(media, monkeypatch):
    client = TestClient(create_app(testing=True))
    write = player._qt_shell_runtime_submit_command
    writing, release = threading.Event(), threading.Event()

    def hold_http(cmd, **kwargs):
        if cmd == ["set_property", "time-pos", 90.0]:
            writing.set()
            assert release.wait(5)
        return write(cmd, **kwargs)

    monkeypatch.setattr(player, "_qt_shell_runtime_submit_command", hold_http)
    with ThreadPoolExecutor(1) as pool:
        try:
            with delayed_forward_sample(monkeypatch):
                request = pool.submit(client.post, "/seek_abs", json={"sec": 90})
                assert writing.wait(2)
            completed(media)
            assert media.writes == []
        finally:
            release.set()
        assert request.result(timeout=2).status_code == 200
    assert media.writes == [["set_property", "time-pos", 90.0]]
    assert player.active_playback_seek_baseline()[0] == 90.0


def test_http_previous_retires_a_queued_remote_seek(media, monkeypatch):
    client = TestClient(create_app(testing=True))
    monkeypatch.setattr(player, "mpv_get", lambda prop: 25.0)
    with blocked(monkeypatch, "apply_cec_remote", owner=playback_service) as queued:
        cec_remote.submit(FORWARD)
        assert queued.wait(2)
        response = client.post("/previous")
        assert response.status_code == 200 and response.json()["action"] == "restart"
    completed(media)
    assert media.writes == [["seek", 0.0, "absolute"]]
    assert player.active_playback_seek_baseline()[0] == 0.0
