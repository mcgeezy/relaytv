# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the EGLFS owner and its real Qt control channel without a display."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from relaytv_app import drm_qt, playback_service, player, qt_control_ipc, routes, state
from relaytv_app.main import create_app


@pytest.fixture
def shell(monkeypatch, tmp_path):
    status = tmp_path / "runtime.json"
    control = str(tmp_path / "control.json")
    settings = {"video_mode": "drm", "drm_connector": "HDMI-A-2", "volume": 55}
    for key in ("DISPLAY", "WAYLAND_DISPLAY", "QT_QPA_EGLFS_KMS_CONFIG", "RELAYTV_QT_OVERLAY_URL"):
        monkeypatch.delenv(key, raising=False)
    for key, value in {
        "RELAYTV_MODE": "drm-qt",
        "RELAYTV_VIDEO_MODE": "drm",
        "QT_QPA_PLATFORM": "eglfs",
        "RELAYTV_PLAYER_BACKEND": "qt",
        "RELAYTV_QT_RUNTIME_MODE": "embed",
        "RELAYTV_QT_LIBMPV": "1",
        "RELAYTV_QT_OVERLAY_ENABLED": "1",
        "RELAYTV_QT_RUNTIME_CONTROL_FILE": control,
        "RELAYTV_QT_RUNTIME_STATUS_FILE": str(status),
        "RELAYTV_QT_SHELL_SUPERVISOR": "1",
        "RELAYTV_QT_SHELL_SUPERVISOR_COOLDOWN_SEC": "0",
        "RELAYTV_MPV_STARTUP_TIMEOUT": "0.2",
        "RELAYTV_SPLASH": "1",
        "RELAYTV_IDLE_DASHBOARD_ENABLED": "1",
        "RELAYTV_IDLE_NOTIFICATIONS_ENABLED": "1",
    }.items():
        monkeypatch.setenv(key, value)
    player.runtime_config.refresh_from_env()
    monkeypatch.setattr(state, "get_settings", lambda: settings.copy())
    monkeypatch.setattr(state, "SESSION_STATE", "idle")
    monkeypatch.setattr(state, "SESSION_POSITION", None)
    monkeypatch.setattr(state, "NOW_PLAYING", None)
    monkeypatch.setattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0)
    monkeypatch.setattr(state, "_persist_session_payload", Mock())
    monkeypatch.setattr(state, "persist_session", Mock())
    monkeypatch.setattr(state, "update_settings", Mock())
    monkeypatch.setattr(player, "IPC_PATH", str(tmp_path / "mpv.sock"))
    for attr in ("QT_SHELL_PROC", "MPV_PROC", "SPLASH_PROC", "IDLE_BROWSER_PROC"):
        monkeypatch.setattr(player, attr, None)
    for attr in (
        "_PLAYBACK_TRANSITION_UNTIL",
        "_QT_SHELL_SUPERVISOR_LAST_RESTART_MONOTONIC",
        "_QT_SHELL_DISPLAY_READY_MONOTONIC",
        "_QT_SHELL_DISPLAY_READY_WALL",
        "_PLAYBACK_INFLIGHT_LOAD_INTENT",
        "_MPV_PROP_CACHE_TS",
        "_PLAYBACK_LOAD_STARTED_TS",
        "_PLAYBACK_INTENT",
        "_MPV_UPNEXT_ARMED_AT",
        "_QT_RUNTIME_ACTIVE_LAST_TS",
    ):
        monkeypatch.setattr(player, attr, 0)
    for attr in (
        "_ACTIVE_HTTP_HEADERS",
        "_ACTIVE_YTDL_OVERRIDES",
        "_ACTIVE_LANG_OVERRIDES",
        "_QT_SHELL_SUPERVISOR_STATE",
        "_QT_SHELL_PLAYBACK_PROGRESS_STATE",
        "_MPV_PROP_CACHE",
        "_MPV_PROP_KEY_TS",
        "_LIVE_STREAM_STALL_STATE",
        "_PLAYBACK_SEEK_STATE",
        "_PLAYBACK_EOF_STATE",
        "_LIVE_STREAM_COMPLETED_STALL",
    ):
        monkeypatch.setattr(player, attr, {})
    for attr in (
        "_ACTIVE_AUDIO_DEVICE",
        "_ACTIVE_VOLUME",
        "_ACTIVE_RUNTIME_OWNER",
        "_LAST_SYNCED_SETTINGS_VOLUME",
        "_LAST_SYNCED_AUDIO_SETTINGS_KEY",
        "_LAST_SYNCED_YTDL_FORMAT",
        "_PLAYBACK_LOAD_STARTED_INTENT",
        "_PLAYBACK_PUBLISHED_INTENT",
        "_QT_RUNTIME_FILE_CACHE",
        "_DRM_QT_OWNER_KMS",
        "_DRM_QT_ATTEMPT_KMS",
    ):
        monkeypatch.setattr(player, attr, None)
    monkeypatch.setattr(player, "_has_x11_display", lambda: False)
    monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_ID", "")
    monkeypatch.setattr(player, "_MPV_UPNEXT_ARMED_URL", "")
    monkeypatch.setattr(player, "_MPV_PROCESS_START_OPTION_ACTIVE", False)
    monkeypatch.setattr(player, "_has_wayland_display", lambda: False)
    monkeypatch.setattr(player, "_effective_audio_device", lambda *_: "")
    monkeypatch.setattr(player, "_qt_shell_fd_diagnostics", lambda pid: {})
    monkeypatch.setattr(player.video_profile, "get_profile", lambda: {})
    monkeypatch.setattr(player.video_profile, "verified_mpv_options", lambda: [])
    monkeypatch.setattr(player, "_qt_shell_boot_grace_remaining", lambda: 45)
    monkeypatch.setattr(player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(player, "_SESSION_RESTORE_ATTEMPTED", True)
    monkeypatch.setattr(player, "refresh_display_credentials", lambda *_: pytest.fail("desktop"))
    monkeypatch.setattr(drm_qt, "connected", lambda s: s == settings)
    configure = Mock(side_effect=lambda env, s: env.update(QT_QPA_EGLFS_KMS_CONFIG="selected.json"))
    monkeypatch.setattr(drm_qt, "configure_kms", configure)

    children = []
    requests = []

    def heartbeat(pid, **extra):
        status.write_text(
            json.dumps(
                {
                    "qt_shell_pid": pid,
                    "alive": True,
                    "ts": time.time(),
                    "control_file": control,
                    "mpv_runtime_initialized": True,
                    "mpv_runtime_core_idle": True,
                    "mpv_runtime_volume": 55,
                    **extra,
                }
            )
        )

    def spawn(args, *, env):
        proc = Mock(pid=1000 + len(children), args=args, env=env)
        proc.poll.return_value = None
        proc.terminate.side_effect = lambda: setattr(proc.poll, "return_value", 0)
        children.append(proc)
        heartbeat(proc.pid)
        return proc

    popen = Mock(side_effect=spawn)
    monkeypatch.setattr(player.subprocess, "Popen", popen)
    dispatch = Mock(side_effect=lambda msg: requests.append(msg) or {"ok": True})
    server = qt_control_ipc.QtControlSocketServer(control_file=control, dispatch_fn=dispatch)
    server.start()
    try:
        yield SimpleNamespace(
            settings=settings,
            children=children,
            requests=requests,
            heartbeat=heartbeat,
            popen=popen,
            configure=configure,
            dispatch=dispatch,
        )
    finally:
        server.stop()


@pytest.mark.parametrize("machine", ["x86_64", "aarch64"])
def test_idle_owns_kms_without_a_desktop(shell, monkeypatch, machine):
    monkeypatch.setattr(player.platform, "machine", lambda: machine)
    monkeypatch.setattr(player, "_splash_video_mode", lambda: pytest.fail("classic splash"))
    player.ensure_qt_shell_idle()
    player.ensure_qt_shell_idle(force=True)
    player.start_splash_screen()
    (proc,) = shell.children
    assert player.QT_SHELL_PROC is proc and player.MPV_PROC is player.SPLASH_PROC is None
    assert proc.args[1:3] == ["-m", "relaytv_app.qt_shell_app"]
    assert any(a.startswith("--overlay-url=http://127.0.0.1:8787/x11/overlay?") for a in proc.args)
    assert not any(a.startswith("--stream=") for a in proc.args)
    shell.configure.assert_called_once_with(proc.env, shell.settings)
    assert proc.env["QT_QPA_EGLFS_KMS_CONFIG"] == "selected.json"
    assert "QT_QPA_EGLFS_KMS_CONFIG" not in os.environ
    assert proc.env["QT_QPA_PLATFORM"] == "eglfs"
    assert proc.env["RELAYTV_VIDEO_MODE"] == "drm"
    assert proc.env["RELAYTV_QT_LIBMPV"] == proc.env["RELAYTV_QT_OVERLAY_ENABLED"] == "1"
    assert not player.drm_notification_mode()
    assert not player._qt_shell_supervisor_tick()
    assert player.qt_shell_supervisor_state()["last_action"] == "ok"


def test_mode_controls_backend_not_qpa_or_video_mode(shell, monkeypatch):
    monkeypatch.setenv("RELAYTV_PLAYER_BACKEND", "mpv")
    monkeypatch.setenv("RELAYTV_QT_RUNTIME_MODE", "external_mpv")
    assert player.qt_shell_backend_enabled() and player.qt_runtime_mode_effective() == "embed"
    monkeypatch.setenv("RELAYTV_MODE", "drm")
    assert not player.qt_shell_backend_enabled()
    assert not player._qt_shell_display_available()
    assert player.drm_notification_mode()
    player.ensure_qt_shell_idle()
    shell.configure.assert_not_called()


def test_idle_play_stop_play_then_shutdown(shell, monkeypatch):
    shell.settings.update(idle_dashboard_enabled=False, idle_notifications_enabled=False)
    monkeypatch.setenv("RELAYTV_MPV_SEAMLESS_REPLACE", "0")
    monkeypatch.setenv("RELAYTV_QT_RESOLVE_PRESTOP", "1")
    assert player.idle_visual_surface_enabled()
    assert not player._qt_shell_resolve_prestop_enabled()
    player.ensure_qt_shell_idle()
    (owner,) = shell.children
    player.start_mpv("one", audio_url="audio", start_pos=42, http_headers={"User-Agent": "tv"})
    player.stop_mpv()
    player.start_mpv("two", video_mode="drm")
    assert player.stop_playback_keep_qt_shell()
    assert player.QT_SHELL_PROC is owner and owner.poll() is None
    assert len(shell.children) == 1
    first, second = [msg for msg in shell.requests if msg["action"] == "load_stream"]
    assert (first["stream"], first["audio"], first["start_pos"]) == ("one", "audio", 42)
    assert first["options"]["user_agent"] == "tv"
    assert second["stream"] == "two" and second["options"]["user_agent"] == ""
    assert sum(msg.get("command") == ["stop"] for msg in shell.requests) == 2
    player.stop_mpv(restart_splash=False)
    owner.terminate.assert_called_once()
    assert player.QT_SHELL_PROC is None


def test_cold_play_requires_ack_and_preserves_owner_on_rejection(shell):
    shell.dispatch.side_effect = lambda msg: {"ok": False, "error": "load rejected"}
    with pytest.raises(HTTPException, match="failed to load stream"):
        player.start_mpv("bad")
    assert shell.dispatch.call_count == 1
    (owner,) = shell.children
    shell.dispatch.side_effect = lambda msg: {"ok": True}
    player.start_mpv("good")
    assert shell.dispatch.call_args.args[0]["stream"] == "good"
    assert player.QT_SHELL_PROC is owner and owner.poll() is None


def test_disconnect_and_hotplug(shell, monkeypatch):
    monkeypatch.setattr(drm_qt, "connected", lambda _: False)
    player.ensure_qt_shell_idle()
    assert not player._qt_shell_supervisor_tick()
    shell.popen.assert_not_called()
    monkeypatch.setattr(drm_qt, "connected", lambda _: True)
    assert player._qt_shell_supervisor_tick()
    shell.popen.assert_called_once()


def test_supervisor_does_not_claim_repair_on_launch_failure(shell):
    shell.configure.side_effect = RuntimeError("no matching connector")
    assert not player._qt_shell_supervisor_tick()
    assert player.qt_shell_supervisor_state()["last_action"] == "repair_failed"
    assert not player._qt_shell_supervisor_tick()
    shell.configure.assert_called_once()
    shell.popen.assert_not_called()


def test_hung_owner_must_exit_before_replacement(shell):
    player.ensure_qt_shell_idle()
    (owner,) = shell.children
    owner.terminate.side_effect = None
    owner.wait.side_effect = player.subprocess.TimeoutExpired("qt", 3)
    shell.heartbeat(owner.pid, ts=time.time() - 60)
    player._QT_SHELL_SUPERVISOR_LAST_RESTART_MONOTONIC -= 30
    assert not player._qt_shell_supervisor_tick()
    assert not player._qt_shell_supervisor_tick()
    owner.kill.assert_called_once()
    assert player.QT_SHELL_PROC is owner
    assert len(shell.children) == 1


@pytest.mark.parametrize("failure", ["kms", "spawn", "abort"])
def test_failed_idle_launch_is_retryable_but_rate_limited(shell, failure):
    configure, spawn = shell.configure.side_effect, shell.popen.side_effect
    if failure == "kms":
        shell.configure.side_effect = RuntimeError("HDMI unplugged after probe")
    elif failure == "spawn":
        shell.popen.side_effect = OSError("no executable")
    else:
        shell.popen.side_effect = lambda *a, **kw: Mock(**{"poll.return_value": -6})
    player.ensure_qt_shell_idle()
    assert player.qt_shell_supervisor_state()["last_action"] == "repair_failed"
    assert not player._qt_shell_running()
    shell.configure.side_effect, shell.popen.side_effect = configure, spawn
    player.ensure_qt_shell_idle(force=True)
    assert not player._qt_shell_supervisor_tick()
    assert shell.configure.call_count == 1
    assert not shell.children
    player._QT_SHELL_SUPERVISOR_LAST_RESTART_MONOTONIC -= 30
    assert player._qt_shell_supervisor_tick()
    assert player._qt_shell_running()
    assert player.qt_shell_supervisor_state()["restart_count"] == 1


def test_reject_fresh_heartbeat_from_old_child_and_uninitialized_engine(shell):
    player.ensure_qt_shell_idle()
    (proc,) = shell.children
    shell.heartbeat(proc.pid - 1)
    assert not player.wait_for_ipc_ready(timeout=0.1)
    assert not player._load_stream_in_existing_mpv("wrong owner")
    shell.heartbeat(proc.pid, mpv_runtime_initialized=False)
    assert not player._qt_shell_runtime_startup_ready()
    shell.heartbeat(proc.pid)
    proc.poll.return_value = 1
    assert not player._load_stream_in_existing_mpv("dead owner")
    assert not shell.requests


@pytest.fixture
def status_client(shell, monkeypatch):
    monkeypatch.setattr(routes, "_runtime_capabilities", lambda **_: {})
    monkeypatch.setattr(state, "QUEUE", [])
    return TestClient(create_app(testing=True))


@pytest.mark.parametrize("poll", [False, True])
@pytest.mark.parametrize("session", ["playing", "paused"])
@pytest.mark.parametrize("failure", ["crash", "hang"])
def test_crash_recovers_current_item_not_idle_or_next(
    shell, status_client, monkeypatch, session, failure, poll
):
    player.ensure_qt_shell_idle()
    (proc,) = shell.children
    if failure == "crash":
        proc.poll.return_value = -6
    else:
        shell.heartbeat(proc.pid, ts=time.time() - 60)
    monkeypatch.setattr(state, "SESSION_STATE", session)
    monkeypatch.setattr(state, "NOW_PLAYING", {"url": "movie", "stream": "movie", "started": 1})
    monkeypatch.setattr(state, "SESSION_POSITION", 47)
    monkeypatch.setattr(player, "_runtime_gap_completion_plausible", lambda *a, **kw: True)
    monkeypatch.setattr(player, "_PLAYBACK_IDLE_CANDIDATE_SINCE", time.time() - 10)
    if poll:
        response = status_client.get("/status")
        assert response.status_code == 200
        assert response.json()["state"] == session
        assert state.SESSION_STATE == session
        assert state.SESSION_POSITION == 47
    assert not player._playback_runtime_idle_or_ended()
    assert not player._qt_shell_supervisor_tick()
    player._QT_SHELL_SUPERVISOR_LAST_RESTART_MONOTONIC -= 30
    player.ensure_qt_shell_idle(force=True)
    assert len(shell.children) == 1
    assert player._qt_shell_supervisor_tick()
    assert len(shell.children) == 2
    assert proc.poll() is not None
    assert shell.requests[0]["stream"] == "movie" and shell.requests[0]["start_pos"] == 47
    assert shell.requests[0]["pause"] is (session == "paused")
    assert state.SESSION_STATE == session
    assert state.NOW_PLAYING["mode"] == "supervisor_recover"
    assert player.qt_shell_supervisor_state()["last_action"] == "restarted_active_playback"


@pytest.mark.parametrize("action", ["stop", "close", "eof"])
def test_status_does_not_resurrect_ended_playback(shell, status_client, monkeypatch, action):
    player.ensure_qt_shell_idle()
    (owner,) = shell.children
    monkeypatch.setattr(player, "_emit_plex_timeline_from_now", Mock())
    monkeypatch.setattr(player, "update_history_progress", Mock())
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    item = {"url": "movie", "stream": "movie", "started": 1, "duration_sec": 90, "resume_pos": 90}
    monkeypatch.setattr(state, "NOW_PLAYING", item)
    if action == "eof":
        shell.heartbeat(owner.pid, mpv_runtime_eof_reached=True, mpv_runtime_core_idle=True)
        assert player._playback_runtime_idle_or_ended()
    else:
        owner.poll.return_value = -6
        if action == "stop":
            playback_service.stop_current()
        else:
            playback_service.close_current(idle_surface_enabled=True, keep_shell_allowed=True)
    expected = "closed" if action == "close" else "idle"
    assert status_client.get("/status").json()["state"] == expected
    assert state.SESSION_STATE == expected
    player._QT_SHELL_SUPERVISOR_LAST_RESTART_MONOTONIC -= 30
    player._qt_shell_supervisor_tick()
    assert not [msg for msg in shell.requests if msg["action"] == "load_stream"]


@pytest.mark.parametrize("video", [None, "albumart", "failed_vo", "selected"])
def test_missing_video_output_only_reloads_video(shell, monkeypatch, video):
    player.ensure_qt_shell_idle()
    (owner,) = shell.children
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(state, "NOW_PLAYING", {"url": "media", "stream": "media", "started": 1})
    tracks = [{"type": "audio", "id": 1, "selected": True}]
    if video:
        tracks.append(
            {
                "type": "video",
                "id": 1,
                # mpv can deselect the video track when VO initialization fails.
                "selected": video != "failed_vo",
                "albumart": video == "albumart",
            }
        )
    for pos in (38, 41):
        shell.heartbeat(
            owner.pid,
            mpv_runtime_core_idle=False,
            mpv_runtime_paused=False,
            mpv_runtime_playback_active=True,
            mpv_runtime_playback_started=True,
            mpv_runtime_current_ao="alsa",
            mpv_runtime_current_vo="",
            mpv_runtime_aid=1,
            mpv_runtime_track_list=tracks,
            mpv_runtime_time_pos=pos,
            mpv_runtime_path="media",
        )
        player._QT_SHELL_SUPERVISOR_LAST_RESTART_MONOTONIC -= 30
        restarted = player._qt_shell_supervisor_tick()
        if restarted:
            break
    loads = [msg["stream"] for msg in shell.requests if msg["action"] == "load_stream"]
    assert loads == (["media"] if video in ("selected", "failed_vo") else [])


@pytest.fixture
def closed(shell, monkeypatch):
    player.ensure_qt_shell_idle()
    monkeypatch.setattr(state, "SESSION_STATE", "closed")
    monkeypatch.setattr(state, "NOW_PLAYING", {"url": "movie", "stream": "movie", "closed": True})
    monkeypatch.setattr(state, "SESSION_POSITION", 47)
    monkeypatch.setattr(player, "note_playback_started", Mock())
    monkeypatch.setenv("RELAYTV_MPV_STARTUP_TIMEOUT", "5")
    monkeypatch.setenv("RELAYTV_QT_RUNTIME_CONTROL_WAIT_SEC", "1.5")
    return shell


def test_late_resume_ack_loads_once(closed):
    (owner,) = closed.children

    def delayed(msg):
        closed.requests.append(msg)
        if len(closed.requests) == 1:
            time.sleep(1.65)  # Beyond a routine control timeout, within the startup budget.
            closed.heartbeat(owner.pid)
        return {"ok": True}

    closed.dispatch.side_effect = delayed
    playback_service.resume_session()
    (load,) = [msg for msg in closed.requests if msg["action"] == "load_stream"]
    assert (load["stream"], load["start_pos"]) == ("movie", 47)
    assert player.QT_SHELL_PROC is owner and state.SESSION_STATE == "playing"


def test_unacknowledged_resume_is_not_replayed_on_live_owner(closed, monkeypatch):
    # Keep the shell busy until the real socket client times out. A second
    # request would have its own ID and succeed, hiding the ambiguous result.
    timed_out = threading.Event()
    send = qt_control_ipc.send_control_command_socket

    def send_short(control_file, payload, timeout_sec):
        result = send(control_file, payload, timeout_sec=0.1)
        if result.get("timed_out"):
            timed_out.set()
        return result

    def hold_first(msg):
        closed.requests.append(msg)
        assert timed_out.wait(3)
        return {"ok": True}

    monkeypatch.setattr(qt_control_ipc, "send_control_command_socket", send_short)
    closed.dispatch.side_effect = hold_first
    with pytest.raises(HTTPException, match="failed to load stream"):
        playback_service.resume_session()
    assert timed_out.is_set()
    assert sum(msg["action"] == "load_stream" for msg in closed.requests) == 1
    assert closed.requests[-1].get("command") == ["stop"]
    assert not player.has_uncommitted_playback_load()
    assert state.SESSION_STATE == "closed"
    assert state.NOW_PLAYING["closed"] and state.SESSION_POSITION == 47


@pytest.mark.parametrize("exit_during_load", [False, True])
def test_resume_falls_back_only_after_owner_exits(closed, exit_during_load):
    (owner,) = closed.children
    player._QT_SHELL_SUPERVISOR_LAST_RESTART_MONOTONIC -= 30

    def reject_first(msg):
        closed.requests.append(msg)
        if len(closed.requests) == 1:
            if exit_during_load:
                owner.poll.return_value = -6
            return {"ok": False, "error": "load failed"}
        return {"ok": True}

    closed.dispatch.side_effect = reject_first
    if exit_during_load:
        playback_service.resume_session()
        assert state.SESSION_STATE == "playing"
        assert player.QT_SHELL_PROC is not owner
    else:
        with pytest.raises(HTTPException, match="failed to load stream"):
            playback_service.resume_session()
        assert state.SESSION_STATE == "closed"
        assert player.QT_SHELL_PROC is owner
    loads = [msg["start_pos"] for msg in closed.requests if msg["action"] == "load_stream"]
    assert loads == ([47, 47] if exit_during_load else [47])


def test_stale_idle_repair_cannot_take_down_new_owner(shell, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    repair = player._repair_idle_qt_shell

    def blocked_repair(reason):
        entered.set()
        assert release.wait(3)
        return repair(reason)

    monkeypatch.setattr(player, "_repair_idle_qt_shell", blocked_repair)
    with ThreadPoolExecutor(max_workers=1) as worker:
        pending = worker.submit(player._qt_shell_supervisor_tick)
        try:
            assert entered.wait(3)
            player.ensure_qt_shell_idle(force=True)
            (owner,) = shell.children
        finally:
            release.set()
        assert not pending.result(timeout=3)
    assert player.QT_SHELL_PROC is owner and owner.poll() is None


@pytest.fixture
def playback(shell, monkeypatch):
    from relaytv_app import x11_overlay

    monkeypatch.setattr(player, "_our_phys_addr", lambda: "")
    monkeypatch.setattr(player, "cec_auto_on_switch", lambda *_: False)
    monkeypatch.setattr(player, "validate_user_url", lambda url: url)
    monkeypatch.setattr(player, "_wait_for_resolved_media_availability", Mock())
    monkeypatch.setattr(player, "note_playback_started", Mock())
    monkeypatch.setattr(x11_overlay, "stop_overlay", Mock())
    monkeypatch.setattr(state, "update_session", Mock())
    monkeypatch.setattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0)
    monkeypatch.setattr(player, "make_item", lambda url, **kw: {"url": url, "title": "demo"})
    monkeypatch.setenv("RELAYTV_MPV_YTDL", "1")
    monkeypatch.setattr(player, "resolve_streams", lambda *_: pytest.fail("unexpected resolver"))
    for fn in (
        "_add_history_entry",
        "update_history_progress",
        "_arm_playback_start_watchdog",
        "_prime_mpv_up_next_from_queue",
        "prefetch_now_playing_metadata",
        "_emit_plex_timeline_from_now",
    ):
        monkeypatch.setattr(player, fn, Mock())
    player.ensure_qt_shell_idle()
    return shell


@pytest.fixture
def active(playback, monkeypatch):
    item = {"url": "https://example.test/media.mp4", "started": 1, "title": "demo"}
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(state, "NOW_PLAYING", item)
    playback.heartbeat(
        player.QT_SHELL_PROC.pid,
        mpv_runtime_path=item["url"],
        mpv_runtime_core_idle=False,
        mpv_runtime_playback_active=True,
        mpv_runtime_time_pos=31,
    )
    return playback


def test_apply_now_reconfigures_before_loading_and_keeps_position(active):
    (owner,) = active.children
    active.settings["drm_mode"] = "1920x1080@60"
    assert player.restart_current()
    assert owner.poll() is not None
    assert len(active.children) == 2
    assert active.configure.call_args.args[1]["drm_mode"] == "1920x1080@60"
    assert active.requests[0]["start_pos"] == 31
    active.settings["volume"] = 60
    assert player.restart_current()
    assert len(active.children) == 2


def test_next_play_from_idle_moves_to_new_connector(playback):
    (owner,) = playback.children
    playback.settings["drm_connector"] = "DP-1"
    assert not player._load_stream_in_existing_mpv("wrong output")
    assert not playback.requests
    player.play_item(
        {"url": "https://example.test/media.mp4", "title": "demo"},
        use_resolver=False,
        cec=False,
        clear_queue=False,
        mode="play",
    )
    assert owner.poll() is not None
    assert len(playback.children) == 2
    assert playback.configure.call_args.args[1]["drm_connector"] == "DP-1"
    assert playback.requests[0]["stream"] == "https://example.test/media.mp4"


def test_invalid_output_keeps_old_stream_and_throttles_retries(active):
    (owner,) = active.children
    active.settings["drm_connector"] = "DP-2"
    active.configure.side_effect = RuntimeError("unplugged")
    assert player.restart_current() is None
    assert player.restart_current() is None
    assert active.configure.call_count == 2
    assert player.QT_SHELL_PROC is owner and owner.poll() is None
    assert not active.requests
    state.update_session.assert_not_called()


def test_disconnected_request_preserves_owner_until_output_returns(active, monkeypatch):
    (owner,) = active.children
    active.settings["drm_connector"] = "DP-2"
    monkeypatch.setattr(drm_qt, "connected", lambda _: False)
    assert player.restart_current() is None
    active.configure.assert_called_once()
    assert player.QT_SHELL_PROC is owner and owner.poll() is None
    monkeypatch.setattr(drm_qt, "connected", lambda _: True)
    assert player.restart_current()
    assert player.QT_SHELL_PROC is not owner and owner.poll() is not None


def test_output_change_timeout_reaps_only_unready_child(active):
    active.settings["drm_mode"] = "highest"
    spawn = active.popen.side_effect

    def unready(*args, **kwargs):
        proc = spawn(*args, **kwargs)
        active.heartbeat(proc.pid, mpv_runtime_initialized=False)
        return proc

    active.popen.side_effect = unready
    assert player.restart_current() is None
    assert player.QT_SHELL_PROC is None
    assert all(child.poll() is not None for child in active.children)
    assert player.restart_current() is None
    assert len(active.children) == 2
    assert not active.requests


def test_failed_output_spawn_does_not_claim_success_or_loop(active):
    active.settings["drm_mode"] = "highest"
    active.popen.side_effect = OSError("spawn failed")
    assert player.restart_current() is None
    assert not player._qt_shell_running()
    assert player.restart_current() is None
    assert active.popen.call_count == 2
    assert not active.requests
    state.update_session.assert_not_called()


def test_failed_play_item_does_not_relaunch_or_repeat_load(playback):
    shell = playback
    (owner,) = shell.children

    def reject_load(msg):
        shell.requests.append(msg)
        return {"ok": msg["action"] != "load_stream"}

    shell.dispatch.side_effect = reject_load
    with pytest.raises(HTTPException, match="failed to load stream"):
        player.play_item(
            {"url": "https://example.test/media.mp4", "title": "demo"},
            use_resolver=False,
            cec=False,
            clear_queue=False,
            mode="resume",
            pause=True,
        )
    (load,) = [msg for msg in shell.requests if msg["action"] == "load_stream"]
    assert load["pause"] is True
    assert shell.requests[-1]["command"] == ["stop"]
    assert player.QT_SHELL_PROC is owner and owner.poll() is None
    state.update_session.assert_not_called()


def test_pi4_loads_hls_selector_into_shell(shell, monkeypatch):
    monkeypatch.setenv("RELAYTV_PI_GENERATION", "4")
    shell.settings["quality_cap"] = "720"
    player.ensure_qt_shell_idle()
    (proc,) = shell.children
    options = proc.env["RELAYTV_QT_SHELL_MPV_ARGS"]
    assert "relaytv_pi_hls.lua" in options
    assert "relaytv_pi_hls-height=720" in options


def test_next_load_updates_pi_hls_cap(shell, monkeypatch):
    monkeypatch.setenv("RELAYTV_PI_GENERATION", "4")
    shell.settings["quality_cap"] = "1080"
    player.ensure_qt_shell_idle()
    player.start_mpv("one.m3u8")
    shell.settings["quality_cap"] = "480"
    player.start_mpv("two.m3u8")
    assert len(shell.children) == 1
    loads = [msg for msg in shell.requests if msg["action"] == "load_stream"]
    assert [msg["options"]["pi_hls_height"] for msg in loads] == [1080, 480]


def test_drm_qt_syncs_provider_ytdl_format_across_seamless_loads(shell, monkeypatch):
    monkeypatch.setenv("RELAYTV_PI_GENERATION", "4")
    monkeypatch.setenv("YTDLP_FORMAT_TWITCH", "best[height<=720][fps<=60]/best")
    monkeypatch.setattr(
        player.video_profile,
        "get_profile",
        lambda: {"pi_generation": 4, "decode_profile": "arm_safe", "display_cap_height": 1080},
    )
    player.ensure_qt_shell_idle()
    (proc,) = shell.children
    startup_fmt = next(a.split("=", 1)[1] for a in proc.args if a.startswith("--ytdl-format="))
    assert startup_fmt != "best[height<=720][fps<=60]/best"

    # First Twitch load must push the Twitch-specific selector into the persistent shell.
    player.start_mpv("https://m.twitch.tv/asmongold247")
    # Second Twitch load with the same effective selector does not re-send redundantly.
    player.start_mpv("https://www.twitch.tv/anotherchannel")
    # Invalidating while staying on the SAME provider forces a re-sync on the next load.
    player.invalidate_synced_ytdl_format()
    player.start_mpv("https://m.twitch.tv/asmongold247")
    # Switching back to a non-Twitch stream restores the default provider selector.
    player.start_mpv("https://example.test/live.m3u8")
    # Runtime owner change marks format state unknown/dirty and forces a sync.
    player._ACTIVE_RUNTIME_OWNER = ("stale-owner", 999999)
    player._sync_active_runtime_owner()
    player.start_mpv("https://example.test/live2.m3u8")

    loads = [msg for msg in shell.requests if msg["action"] == "load_stream"]
    assert [msg.get("options", {}).get("ytdl_format") for msg in loads] == [
        "best[height<=720][fps<=60]/best",
        None,
        "best[height<=720][fps<=60]/best",
        startup_fmt,
        startup_fmt,
    ]


def test_rejected_drm_connector_does_not_teardown_active_plex_stream(active, monkeypatch):
    from relaytv_app.integrations import plex_service

    stopped: list[str] = []
    state.NOW_PLAYING = {
        "provider": "plex",
        "plex_item_id": "plex-active",
        "url": "http://127.0.0.1:8787/plex/stream/active",
        "stream": "http://127.0.0.1:8787/plex/stream/active",
        "title": "Active Movie",
    }
    state.SESSION_STATE = "playing"
    active.settings["drm_connector"] = "DP-2"
    active.configure.side_effect = RuntimeError("unplugged")
    monkeypatch.setattr(
        plex_service.catalog_service,
        "resolve_playback_item",
        lambda item, start_pos=None: dict(item),
    )
    monkeypatch.setattr(
        player,
        "_emit_plex_timeline_from_now",
        lambda now, st, **kw: stopped.append(f"{now.get('plex_item_id')}:{st}"),
    )

    with pytest.raises(HTTPException):
        player.play_item(
            {
                "provider": "plex",
                "plex_item_id": "plex-next",
                "url": "http://127.0.0.1:8787/plex/stream/next",
                "title": "Next Movie",
            },
            use_resolver=False,
            cec=False,
            clear_queue=True,
            mode="plex_play",
        )
    assert stopped == []
    assert state.NOW_PLAYING["plex_item_id"] == "plex-active"
