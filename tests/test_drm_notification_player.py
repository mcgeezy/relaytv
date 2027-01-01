# SPDX-License-Identifier: GPL-3.0-only
"""Exercise real mpv IPC frames against local sockets, without launching a player."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
from subprocess import Popen
import sys
import threading
from unittest.mock import Mock

import pytest

from relaytv_app import device_identity, playback_service, player, state
from relaytv_app.drm_idle_qr import payload as real_qr_payload


class _Process:
    def __init__(self, args, **kwargs):
        self.args = args
        self.idle_qr = kwargs.get("env", {}).get("RELAYTV_MPV_IDLE_QR")
        self.pid = os.getpid()  # The test process owns the listening socket.
        self.returncode = None

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = 0

    def wait(self, timeout):
        if self.returncode is None:
            raise subprocess.TimeoutExpired(self.args, timeout)
        return self.returncode


@pytest.fixture(autouse=True)
def runtime(monkeypatch, tmp_path):
    settings = {"video_mode": "drm"}
    monkeypatch.setattr(state, "get_settings", lambda: settings.copy())
    monkeypatch.setattr(state, "SESSION_STATE", "idle")
    monkeypatch.setenv("RELAYTV_PLAYER_BACKEND", "mpv")
    monkeypatch.setenv("RELAYTV_SPLASH", "1")
    monkeypatch.setenv("RELAYTV_SPLASH_IMAGE", __file__)
    monkeypatch.setenv("RELAYTV_IDLE_DASHBOARD_ENABLED", "1")
    monkeypatch.setenv("RELAYTV_IDLE_NOTIFICATIONS_ENABLED", "1")
    player.runtime_config.refresh_from_env()
    monkeypatch.setenv("RELAYTV_MODE", "")
    monkeypatch.setenv("RELAYTV_SPLASH_ARGS", "")
    monkeypatch.setenv("MPV_ARGS", "")
    monkeypatch.setenv("RELAYTV_MPV_IDLE_QR", "stale")
    monkeypatch.setattr(player.drm_idle_qr, "payload", lambda: {"size": 168, "rows": ["01", "10"]})
    monkeypatch.setattr(player, "IPC_PATH", str(tmp_path / "play.sock"))
    for name in ("MPV_PROC", "SPLASH_PROC", "_SPLASH_IPC_DIR", "IDLE_BROWSER_PROC"):
        monkeypatch.setattr(player, name, None)
    monkeypatch.setattr(player, "_has_x11_display", lambda: False)
    monkeypatch.setattr(player, "_effective_audio_device", lambda *_: "")
    monkeypatch.setattr(player, "_ensure_private_log_file", lambda *_: None)
    monkeypatch.setattr(player, "refresh_display_credentials", lambda env: env)
    monkeypatch.setattr(player.subprocess, "Popen", _Process)
    yield settings
    player.stop_splash_screen()


def _play(mode="drm"):
    player.MPV_PROC = _Process(player._build_mpv_args("movie.mp4", None, mode))
    state.SESSION_STATE = "playing"
    return player.MPV_PROC


def _splash_path():
    return Path(
        next(
            arg.split("=", 1)[1]
            for arg in player.SPLASH_PROC.args
            if arg.startswith("--input-ipc-server=")
        )
    )


@contextmanager
def _listen(path):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(path))
        server.listen()
        server.settimeout(1)
        yield server


def _in_flight(server, payload):
    return _ipc_in_flight(server, player.send_drm_toast, payload)


@contextmanager
def _ipc_in_flight(server, send, *args):
    with ThreadPoolExecutor(1) as pool:
        sent = pool.submit(send, *args)
        conn, _ = server.accept()
        with conn:
            conn.settimeout(1)
            with conn.makefile("rb") as stream:
                request = json.loads(stream.readline())
            yield conn, request, sent


def test_mode_requires_drm_and_excludes_qt_and_headless(runtime, monkeypatch):
    assert player.drm_notification_mode()
    assert not player.drm_notification_ready()
    assert not player.send_drm_toast({"text": "no process"})
    runtime["video_mode"] = "auto"
    assert not player.drm_notification_mode()
    monkeypatch.setenv("RELAYTV_MODE", "drm")
    assert player.drm_notification_mode()
    _play()
    for mode in ("headless", "headless-remote"):
        monkeypatch.setenv("RELAYTV_MODE", mode)
        assert not player.drm_notification_mode()
    monkeypatch.setenv("RELAYTV_MODE", "drm")
    runtime["video_mode"] = "headless"
    assert not player.drm_notification_mode()
    runtime["video_mode"] = "drm"
    monkeypatch.setenv("RELAYTV_PLAYER_BACKEND", "qt")
    assert not player.drm_notification_mode()


@pytest.mark.parametrize("mode", ["auto", "drm"])
def test_actual_desktop_fallback_wins_over_requested_mode(runtime, mode, monkeypatch):
    runtime["video_mode"] = mode
    monkeypatch.setenv("RELAYTV_QT_CURSOR_MODE", "autohide")
    monkeypatch.setattr(player, "_issue_dismiss_file", lambda owner: "/private/test-token")
    monkeypatch.setattr(player, "_has_x11_display", lambda: True)
    monkeypatch.setattr(player, "stop_mpv", lambda **kw: None)
    monkeypatch.setattr(player, "_mark_playback_transition", lambda: None)
    monkeypatch.setattr(player, "_note_playback_load_started_ts", lambda: None)
    monkeypatch.setattr(player, "_reset_mpv_up_next_state", lambda: None)
    monkeypatch.setattr(player, "_set_mpv_process_start_option_active", lambda *_: None)
    monkeypatch.setattr(player, "_record_startup_audio_volume_state", lambda *_: None)
    monkeypatch.setattr(player, "_apply_startup_mpv_runtime_settings", lambda *_: None)
    monkeypatch.setattr(player, "_recover_audio_output_if_needed", lambda *_: None)
    monkeypatch.setattr(player, "_ACTIVE_HTTP_HEADERS", {})
    monkeypatch.setattr(player, "_ACTIVE_YTDL_OVERRIDES", {})
    monkeypatch.setattr(player, "wait_for_ipc_ready", lambda **kw: True)
    monkeypatch.setattr(player, "_drm_no_video_fallback_allowed", lambda: True)
    seen = []

    def no_video(**kwargs):
        assert player.MPV_PROC.idle_qr is None
        assert f"--script={player._DRM_NOTIFY_SCRIPT}" in player.MPV_PROC.args
        assert f"--script={player._DISMISS_SCRIPT}" not in player.MPV_PROC.args
        seen.append(player.drm_notification_mode())
        return False

    monkeypatch.setattr(player, "_video_output_healthy", no_video)
    player.start_mpv("movie.mp4")
    assert seen == [True]
    assert not player.drm_notification_mode()
    assert player.MPV_PROC.idle_qr is None
    assert f"--script={player._DRM_NOTIFY_SCRIPT}" not in player.MPV_PROC.args
    assert f"--script={player._DISMISS_SCRIPT}" in player.MPV_PROC.args


def test_active_and_paused_readiness_uses_no_ipc(runtime):
    runtime.update(video_mode="auto", idle_notifications_enabled=False)
    proc = _play()
    script = Path(player.__file__).parent / "static" / "overlay" / "relaytv_notify.lua"
    assert f"--script={script}" in proc.args
    assert "--load-scripts=no" in proc.args
    assert not player.drm_notification_ready()
    with _listen(player.IPC_PATH) as server:
        with ThreadPoolExecutor(1) as pool, player.MPV_LOCK, player.SPLASH_LOCK:
            assert pool.submit(player.drm_notification_ready).result(timeout=1)
            state.SESSION_STATE = "paused"
            assert pool.submit(player.drm_notification_ready).result(timeout=1)
        state.SESSION_STATE = "idle"
        assert not player.drm_notification_ready()
        state.SESSION_STATE = "playing"
        proc.terminate()
        assert not player.drm_notification_ready()
        server.setblocking(False)
        with pytest.raises(BlockingIOError):
            server.accept()


def test_playback_wire_is_one_targeted_json_string():
    _play()
    toast = dict(
        title='A "quote"',
        text="مرحبا\nTV",
        level="info",
        icon="bell",
        position="top-right",
        dir="rtl",
        locale="ar",
        duration_ms=2500,
        bitmap={"path": "/private/art.bgra", "w": 96, "h": 96},
    )
    url = "https://example.test/private"
    payload = dict(toast, image_url=url, link_url=url, style={"image": url})
    with _listen(player.IPC_PATH) as server, _in_flight(server, payload) as (conn, request, sent):
        assert player.MPV_LOCK.acquire(blocking=False)
        player.MPV_LOCK.release()
        command = request["command"]
        assert command[:3] == ["script-message-to", "relaytv_notify", "toast"]
        assert len(command) == 4 and json.loads(command[3]) == toast
        conn.sendall(b'{"event":"file-loaded"}\n{"error":"success"}\n')
        assert sent.result(timeout=1)


@pytest.mark.parametrize("reply", [b'{"error":"command error"}\n', b"bad\n", None])
def test_missing_script_bad_reply_or_stall_fails_without_retry(reply):
    _play()
    payload = {"text": "hello", "bitmap": {"path": "https://bad.test/a", "w": 1, "h": 1}}
    with _listen(player.IPC_PATH) as server, _in_flight(server, payload) as (conn, request, sent):
        assert json.loads(request["command"][3]) == {"text": "hello"}
        if reply:
            conn.sendall(reply)
        assert not sent.result(timeout=0.8)
        assert conn.recv(1) == b""
        server.setblocking(False)
        with pytest.raises(BlockingIOError):
            server.accept()


def test_wrong_peer_on_playback_socket_receives_no_toast():
    proc = _play()
    proc.pid += 1  # The listener at the expected pathname belongs to a different process.
    with _listen(player.IPC_PATH) as server:
        assert not player.send_drm_toast({"text": "private"})
        conn, _ = server.accept()
        with conn:
            assert conn.recv(1024) == b""


def test_splash_uses_own_private_socket_and_cleans_up_on_handoff(runtime, monkeypatch):
    monkeypatch.setenv("RELAYTV_SPLASH_ARGS", f"--input-ipc-server {player.IPC_PATH}")
    player.start_splash_screen()
    path = _splash_path()
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert str(path) != player.IPC_PATH
    assert player.IPC_PATH not in player.SPLASH_PROC.args
    assert "--load-scripts=no" in player.SPLASH_PROC.args
    with _listen(player.IPC_PATH), _listen(path) as server:
        assert player.drm_notification_ready()
        with _in_flight(server, {"text": "idle"}) as (conn, request, sent):
            assert json.loads(request["command"][3]) == {"text": "idle"}
            conn.sendall(b'{"error":"success"}\n')
            assert sent.result(timeout=1)
        for flag in ("idle_notifications_enabled", "idle_dashboard_enabled"):
            runtime[flag] = False
            assert not player.drm_notification_ready()
            runtime[flag] = True
        with _in_flight(server, {"text": "idle"}) as (conn, request, sent):
            assert player.SPLASH_LOCK.acquire(blocking=False)
            player.SPLASH_LOCK.release()
            player.stop_splash_screen()
            assert not path.parent.exists()
            _play()
            assert player.drm_notification_ready()
            conn.sendall(b'{"error":"success"}\n')
            assert not sent.result(timeout=1)
        assert Path(player.IPC_PATH).is_socket()


@pytest.mark.parametrize("failure", ["spawn", "early-exit", "late-exit"])
def test_failed_splash_retires_private_endpoint(monkeypatch, failure):
    paths = []
    # Retain the owner so implicit TemporaryDirectory finalization can't
    # conceal a missing explicit cleanup on any of the three exit paths.
    directories = []

    def launch(args, **kwargs):
        directories.append(player._SPLASH_IPC_DIR)
        path = Path(next(a.split("=", 1)[1] for a in args if a.startswith("--input-ipc-server=")))
        paths.append(path)
        path.touch()
        if failure == "spawn":
            raise OSError("failed")
        proc = _Process(args)
        if failure == "early-exit":
            proc.terminate()
        return proc

    monkeypatch.setattr(player.subprocess, "Popen", launch)
    player.start_splash_screen()
    if failure == "late-exit":
        player.SPLASH_PROC.terminate()
        player.start_splash_screen()
        assert paths[0] != paths[1]
    assert not paths[0].parent.exists()


def test_delayed_idle_request_cannot_relaunch_splash_during_playback_start(monkeypatch):
    checking = threading.Event()
    release = threading.Event()

    def delayed_image():
        checking.set()
        assert release.wait(2)
        return __file__

    monkeypatch.setattr(player, "splash_image_path", delayed_image)
    with ThreadPoolExecutor(1) as pool:
        idle = pool.submit(player.start_splash_screen)
        assert checking.wait(1)
        with player.MPV_LOCK:
            player.stop_splash_screen()
            release.set()
            idle.result(timeout=1)
            assert player.SPLASH_PROC is None
            _play()
    player.start_splash_screen()
    assert player.SPLASH_PROC is None


def test_explicit_splash_script_override_keeps_private_ipc(monkeypatch):
    monkeypatch.setenv(
        "RELAYTV_SPLASH_ARGS",
        f"--load-scripts=yes --input-ipc-server={player.IPC_PATH}",
    )
    player.start_splash_screen()
    args = player.SPLASH_PROC.args
    assert "--load-scripts=yes" in args and "--load-scripts=no" not in args
    assert f"--script={player._DRM_NOTIFY_SCRIPT}" in args
    assert [a for a in args if a.startswith("--input-ipc-server=")] == [
        f"--input-ipc-server={player._SPLASH_IPC_DIR.name}/mpv.sock"
    ]


def test_idle_qr_updates_in_place_independently_of_toasts(runtime, monkeypatch):
    runtime["idle_notifications_enabled"] = False
    qr = player.drm_idle_qr.payload()
    player.start_splash_screen()
    splash = player.SPLASH_PROC
    assert json.loads(splash.idle_qr) == qr
    assert os.environ["RELAYTV_MPV_IDLE_QR"] == "stale"
    ipc = Mock(wraps=player.mpv_ipc.mpv_ipc_request)
    monkeypatch.setattr(player.mpv_ipc, "mpv_ipc_request", ipc)
    with _listen(_splash_path()) as server:
        for update in (dict(qr, size=200), {}):
            monkeypatch.setattr(player.drm_idle_qr, "payload", lambda: update)
            with _ipc_in_flight(server, player.refresh_drm_idle_qr) as (conn, request, sent):
                assert player.SPLASH_LOCK.locked()
                assert ipc.call_args.kwargs == {
                    "timeout": 0.25,
                    "attempts": 1,
                    "expected_pid": splash.pid,
                }
                *prefix, message = request["command"]
                assert prefix == ["script-message-to", "relaytv_notify", "idle-qr"]
                assert json.loads(message) == update
                conn.sendall(b'{"error":"success"}\n')
                assert sent.result(timeout=1) is None
        assert player.SPLASH_PROC is splash and splash.poll() is None
        runtime["idle_notifications_enabled"] = True
        with _in_flight(server, {"text": "hello"}) as (conn, request, sent):
            assert request["command"][:3] == ["script-message-to", "relaytv_notify", "toast"]
            conn.sendall(b'{"error":"success"}\n')
            assert sent.result(timeout=1)


@pytest.mark.parametrize("case", ["desktop", "no_ipc", "qr_failure"])
def test_idle_qr_is_optional_and_private(runtime, monkeypatch, case):
    def unavailable(*args, **kwargs):
        raise OSError("unavailable")

    if case == "desktop":
        runtime["video_mode"] = "x11"
    elif case == "no_ipc":
        monkeypatch.setattr(player.tempfile, "TemporaryDirectory", unavailable)
    else:
        monkeypatch.setattr(player.drm_idle_qr, "payload", unavailable)
    player.start_splash_screen()
    assert player.SPLASH_PROC.idle_qr is None
    assert player.SPLASH_PROC.poll() is None


def test_idle_qr_refresh_reports_failure_and_skips_playback(monkeypatch):
    monkeypatch.setattr(player.drm_idle_qr, "payload", lambda: {})
    player.start_splash_screen()
    splash = player.SPLASH_PROC
    assert json.loads(splash.idle_qr) == {}
    with pytest.raises(player.HTTPException):  # No listener yet.
        player.refresh_drm_idle_qr()
    monkeypatch.setattr(player.mpv_ipc, "mpv_ipc_request", lambda *a, **kw: {"error": "failed"})
    with pytest.raises(RuntimeError):
        player.refresh_drm_idle_qr()
    assert player.SPLASH_PROC is splash and splash.poll() is None
    _play()
    assert player.refresh_drm_idle_qr() is None
    player.stop_splash_screen()
    assert player.refresh_drm_idle_qr() is None
    assert player.SPLASH_PROC is None


@pytest.fixture
def qr_network(monkeypatch):
    monkeypatch.setattr(player.drm_idle_qr, "payload", real_qr_payload)
    monkeypatch.delenv("RELAYTV_MDNS_HOST", raising=False)
    for key, value in (("_CACHED_IPV4", ""), ("_CACHED_IPV4_TS", 0), ("_CACHED_IPV4_KEY", None)):
        monkeypatch.setattr(device_identity, key, value)
    lookup = Mock(return_value="127.0.0.1")
    monkeypatch.setattr(device_identity, "_resolve_local_ipv4", lookup)
    send = Mock(return_value={"error": "success"})
    monkeypatch.setattr(player.mpv_ipc, "mpv_ipc_request", send)
    player.start_splash_screen()
    assert json.loads(player.SPLASH_PROC.idle_qr) == {}
    return lookup, send


def test_idle_qr_tracks_address_changes_without_duplicate_messages(qr_network, monkeypatch):
    lookup, send = qr_network
    lookup.assert_not_called()
    splash = player.SPLASH_PROC
    player._session_tracker_tick()
    lookup.assert_called_once()
    send.assert_not_called()

    for address in ("192.168.1.23", "192.168.1.42", "127.0.0.1"):
        lookup.return_value = address
        monkeypatch.setattr(device_identity, "_CACHED_IPV4_TS", float("-inf"))
        player._session_tracker_tick()
        player._session_tracker_tick()
        send.assert_called_once()
        assert send.call_args.kwargs["expected_pid"] == splash.pid
        assert send.call_args.args[1]["command"][-1] == json.dumps(real_qr_payload())
        assert bool(real_qr_payload()) == (address != "127.0.0.1")
        send.reset_mock()


def test_slow_qr_lookup_does_not_block_or_update_a_new_splash(qr_network):
    lookup, send = qr_network
    entered, release = threading.Event(), threading.Event()

    def delayed():
        entered.set()
        assert release.wait(4)
        return "192.168.1.23"

    lookup.side_effect = delayed
    previous = player.SPLASH_PROC
    with ThreadPoolExecutor(2) as pool:
        tick = pool.submit(player._session_tracker_tick)
        try:
            assert entered.wait(2)
            pool.submit(player.stop_splash_screen).result(timeout=1)
            player.start_splash_screen()
            assert player.SPLASH_PROC is not previous
        finally:
            release.set()
        tick.result(timeout=2)
    send.assert_not_called()
    player._session_tracker_tick()
    send.assert_called_once()


@pytest.fixture
def stalled_playback(monkeypatch):
    now = {"history_id": "stall", "started": 123, "title": "Stalled video"}
    monkeypatch.setattr(state, "NOW_PLAYING", now)
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(state, "SESSION_POSITION", 0)
    monkeypatch.setattr(state, "QUEUE", [])
    monkeypatch.setattr(state, "_persist_session_payload", lambda *a, **kw: True)
    monkeypatch.setenv("RELAYTV_PLAYBACK_START_TIMEOUT_SEC", "0.01")
    monkeypatch.setenv("RELAYTV_NATURAL_IDLE_ENSURE_DELAY_SEC", "0.2")
    monkeypatch.setattr(player, "_NATURAL_IDLE_ENSURE_TIMER", None)
    monkeypatch.setattr(player, "_NATURAL_IDLE_RESET_UNTIL", 0)
    monkeypatch.setattr(player, "_PLAYBACK_TRANSITION_UNTIL", 0)
    monkeypatch.setattr(player, "_AUTO_NEXT_TRANSITION", False)
    monkeypatch.setattr(player, "_PLAYBACK_INTENT", 123)
    monkeypatch.setattr(player, "_PLAYBACK_ACTIVE_INTENTS", set())
    monkeypatch.setattr(player, "_PLAYBACK_INFLIGHT_LOAD_INTENT", 0)
    monkeypatch.setattr(player, "_playback_runtime_started", lambda: False)
    monkeypatch.setattr(player, "_qt_mpv_sample", lambda *_: (None, False))
    for attr in (
        "_notify_warn_toast",
        "note_playback_failure_if_no_progress",
        "update_history_progress",
        "_emit_plex_timeline_from_now",
        "_emit_jellyfin_stopped_from_now",
    ):
        monkeypatch.setattr(player, attr, lambda *a, **kw: None)

    # The real child holds its lifetime open on a pipe until EOF or termination.
    # The splash launch remains a test double, so no mpv or display is involved.
    with Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()", "--gpu-context=drm"],
        stdin=subprocess.PIPE,
    ) as child:
        player.MPV_PROC = child
        try:
            yield child
        finally:
            player._cancel_natural_idle_ensure_timer()
            child.stdin.close()


@pytest.mark.parametrize("outcome", ["exit", "linger", "replacement", "new_intent"])
def test_watchdog_restores_splash_only_for_ended_child(stalled_playback, monkeypatch, outcome):
    child = stalled_playback
    entered = threading.Event()
    release = threading.Event()
    done = threading.Event()
    recover = player._restore_drm_splash
    commands = []

    def gated_recovery(proc, intent):
        entered.set()
        if release.wait(2):
            recover(proc, intent)
            done.set()

    monkeypatch.setattr(player, "_restore_drm_splash", gated_recovery)
    monkeypatch.setattr(player, "mpv_command", commands.append)
    player._arm_playback_start_watchdog(state.NOW_PLAYING)
    try:
        assert entered.wait(2)
        timer = player._NATURAL_IDLE_ENSURE_TIMER
        assert timer is not None
        assert commands == [["stop"]]
        assert child.poll() is None
        assert player.SPLASH_PROC is None
        assert playback_service.natural_end() == "already_idle"
        if outcome == "exit":
            child.stdin.close()
            assert child.wait(timeout=1) == 0
        elif outcome == "replacement":
            player.MPV_PROC = _Process(child.args)
        elif outcome == "new_intent":
            # A seamless successor can still be resolving, with no new PID
            # or session publication yet.
            player.claim_playback_intent()
    finally:
        release.set()
    assert done.wait(2)
    timer.join(timeout=1)
    if outcome in ("replacement", "new_intent"):
        assert child.poll() is None and player.MPV_PROC.poll() is None
        assert player.SPLASH_PROC is None
    else:
        assert child.poll() is not None
        assert player.SPLASH_PROC is not None
        with _listen(_splash_path()):
            assert player.drm_notification_ready()
    assert player._NATURAL_IDLE_ENSURE_TIMER is None


@pytest.mark.parametrize("blocked_step", ["toast", "stop"])
def test_watchdog_abandons_recovery_if_new_play_claims_intent(
    stalled_playback, monkeypatch, blocked_step
):
    entered = threading.Event()
    release = threading.Event()
    workers = []
    calls = []

    def record(step):
        calls.append(step)
        if step == blocked_step:
            workers.append(threading.current_thread())
            entered.set()
            release.wait(2)

    monkeypatch.setattr(player, "_notify_warn_toast", lambda text: record("toast"))
    monkeypatch.setattr(player, "mpv_command", lambda cmd: record(cmd[0]))
    player._arm_playback_start_watchdog(state.NOW_PLAYING)
    try:
        assert entered.wait(2)
        player.claim_playback_intent()
    finally:
        release.set()
    workers[0].join(timeout=1)
    assert not workers[0].is_alive()
    assert calls == (["toast"] if blocked_step == "toast" else ["toast", "stop"])
    assert state.SESSION_STATE == "playing"
    assert player._NATURAL_IDLE_ENSURE_TIMER is None
    assert stalled_playback.poll() is None


def test_watchdog_stop_owns_player_while_waiting_for_ipc(stalled_playback, monkeypatch):
    ipc = player.mpv_ipc
    monkeypatch.setattr(player, "_qt_shell_runtime_accepts_mpv_commands", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_runtime_preferred", lambda: False)
    waiting = threading.Event()
    attempted = threading.Event()
    acquired = []
    watchdog = []

    def successor():
        player.claim_playback_intent()
        immediate = player.MPV_LOCK.acquire(blocking=False)
        acquired.append(immediate)
        attempted.set()
        if not immediate:
            assert player.MPV_LOCK.acquire(timeout=2)
        try:
            return player.mpv_command(["loadfile", "next.mp4", "replace"])
        finally:
            player.MPV_LOCK.release()

    def receive(server):
        conn, _ = server.accept()
        conn.settimeout(2)
        with conn.makefile("rb") as stream:
            return conn, json.loads(stream.readline())["command"][0]

    with _listen(player.IPC_PATH) as server, ThreadPoolExecutor(2) as pool:
        busy = pool.submit(player.mpv_command, ["set_property", "pause", False])
        first, name = receive(server)
        with first:
            assert name == "set_property"
            gen, _ = ipc._get_or_rotate_ipc_generation(
                player.IPC_PATH, ipc._stat_ipc_signature(player.IPC_PATH)
            )
            wait = gen.cond.wait

            def track_wait(timeout=None):
                if not waiting.is_set():
                    watchdog.append(threading.current_thread())
                    waiting.set()
                return wait(timeout)

            monkeypatch.setattr(gen.cond, "wait", track_wait)
            player._arm_playback_start_watchdog(state.NOW_PLAYING)
            assert waiting.wait(1)
            load = pool.submit(successor)
            assert attempted.wait(1)
            first.sendall(b'{"error":"success"}\n')
        assert busy.result(timeout=1)["error"] == "success"
        order = []
        for _ in range(2):
            conn, name = receive(server)
            with conn:
                order.append(name)
                conn.sendall(b'{"error":"success"}\n')
        assert load.result(timeout=1)["error"] == "success"
        watchdog[0].join(timeout=1)
        assert not watchdog[0].is_alive()
        assert acquired == [False]
        assert order == ["stop", "loadfile"]
        assert state.SESSION_STATE == "playing"


@pytest.mark.parametrize("step", ["before_idle", "history"])
def test_delayed_watchdog_end_cannot_clear_seamless_successor(stalled_playback, monkeypatch, step):
    entered = threading.Event()
    release = threading.Event()
    workers = []

    def block(*args, **kwargs):
        workers.append(threading.current_thread())
        entered.set()
        release.wait(2)
        return False

    monkeypatch.setattr(player, "mpv_command", lambda cmd: {"error": "success"})
    if step == "before_idle":
        monkeypatch.setattr(playback_service, "complete_temporary_playback_on_natural_end", block)
    else:
        monkeypatch.setattr(player, "update_history_progress", block)
    player._arm_playback_start_watchdog(state.NOW_PLAYING)
    successor = {"history_id": "next", "started": 124}
    try:
        assert entered.wait(2)
        intent = player.claim_playback_intent()
        assert player.MPV_LOCK.acquire(timeout=0.5)
        try:
            assert player.run_if_playback_intent_current(
                intent,
                lambda: state.update_session(
                    now_playing=successor,
                    session_state="playing",
                    session_position=77,
                    persist=False,
                ),
            )
        finally:
            player.MPV_LOCK.release()
    finally:
        release.set()
    workers[0].join(timeout=1)
    assert not workers[0].is_alive()
    assert state.NOW_PLAYING == successor
    assert state.SESSION_STATE == "playing" and state.SESSION_POSITION == 77
    assert player._NATURAL_IDLE_RESET_UNTIL == 0
    assert player._NATURAL_IDLE_ENSURE_TIMER is None
    assert stalled_playback.poll() is None


@pytest.mark.parametrize("outcome", ["released", "cancelled", "superseded"])
def test_idle_recovery_survives_lock_contention(stalled_playback, monkeypatch, outcome):
    waiting = threading.Event()
    acquire = player.MPV_LOCK.acquire

    def track_acquire(*args, **kwargs):
        if threading.current_thread() is timer:
            waiting.set()
        return acquire(*args, **kwargs)

    assert playback_service.natural_end() == "idle"
    timer = player._NATURAL_IDLE_ENSURE_TIMER
    assert timer is not None
    with player.MPV_LOCK:
        monkeypatch.setattr(player.MPV_LOCK, "acquire", track_acquire)
        assert waiting.wait(1)
        if outcome == "released":
            stalled_playback.stdin.close()
            assert stalled_playback.wait(timeout=1) == 0
            timer.join(timeout=1.15)
            assert timer.is_alive()
        else:
            if outcome == "cancelled":
                player._cancel_natural_idle_ensure_timer()
            else:
                player.claim_playback_intent()
            timer.join(timeout=0.6)
            assert not timer.is_alive()
            assert stalled_playback.poll() is None
        assert player.SPLASH_PROC is None
    timer.join(timeout=2)
    assert not timer.is_alive()
    assert player._NATURAL_IDLE_ENSURE_TIMER is None
    assert (player.SPLASH_PROC is not None) == (outcome == "released")


@pytest.mark.parametrize("blocked_step", ["eof", "transition"])
@pytest.mark.parametrize("cold_start", [False, True])
def test_autoplay_eof_cannot_clear_successor(stalled_playback, monkeypatch, blocked_step, cold_start):
    if cold_start:
        # An empty idle queue no longer needs an EOF check. Queue work
        # so the cold-start race still reaches both publication barriers.
        state.QUEUE.append({"url": "https://example.org/queued"})
        player.MPV_PROC = None
        state.NOW_PLAYING = None
        state.SESSION_STATE = "idle"
    entered = threading.Event()
    release = threading.Event()
    stop = threading.Event()
    outcomes = []
    natural_end = playback_service.natural_end

    def check(step):
        if step == blocked_step:
            entered.set()
            assert release.wait(2)
        return step == "eof"

    def record_end(**kwargs):
        outcomes.append(natural_end(**kwargs))

    monkeypatch.setattr(player, "_SESSION_RESTORE_ATTEMPTED", True)
    monkeypatch.setattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0)
    monkeypatch.setattr(player, "_playback_runtime_idle_or_ended", lambda: check("eof"))
    monkeypatch.setattr(player, "playback_transitioning", lambda: check("transition"))
    monkeypatch.setattr(playback_service, "natural_end", record_end)
    successor = {"history_id": "next", "started": 124}

    def publish():
        player.MPV_PROC = stalled_playback
        state.update_session(
            now_playing=successor, session_state="playing", session_position=77, persist=False
        )

    with ThreadPoolExecutor(1) as pool:
        worker = pool.submit(player._autoplay_next_worker, stop)
        try:
            assert entered.wait(2)
            intent = player.claim_playback_intent()
            assert player.apply_playback_intent(intent, publish)
        finally:
            stop.set()
            release.set()
        worker.result(timeout=2)

    assert state.NOW_PLAYING == successor
    assert state.SESSION_STATE == "playing" and state.SESSION_POSITION == 77
    assert player._NATURAL_IDLE_RESET_UNTIL == 0
    assert player._NATURAL_IDLE_ENSURE_TIMER is None
    assert stalled_playback.poll() is None
    assert outcomes == ["superseded"]


def test_drm_idle_without_a_child_can_still_restore_splash(stalled_playback):
    player.MPV_PROC = None
    owner = (None, player.current_playback_intent())
    assert playback_service.natural_end(drm_owner=owner) == "idle"
    assert state.SESSION_STATE == "idle" and state.NOW_PLAYING is None
    assert player.SPLASH_PROC is not None
    assert player._NATURAL_IDLE_ENSURE_TIMER is None
