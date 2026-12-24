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

from relaytv_app import drm_qt, player, qt_control_ipc, state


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


@pytest.mark.parametrize("session", ["playing", "paused"])
@pytest.mark.parametrize("failure", ["crash", "hang"])
def test_crash_recovers_current_item_not_idle_or_next(shell, monkeypatch, session, failure):
    player.ensure_qt_shell_idle()
    (proc,) = shell.children
    if failure == "crash":
        proc.poll.return_value = -6
    else:
        shell.heartbeat(proc.pid, ts=time.time() - 60)
    monkeypatch.setattr(state, "SESSION_STATE", session)
    monkeypatch.setattr(state, "NOW_PLAYING", {"url": "movie", "stream": "movie", "started": 1})
    monkeypatch.setattr(state, "SESSION_POSITION", 47)
    monkeypatch.setattr(state, "update_session", Mock())
    monkeypatch.setattr(player, "_runtime_gap_completion_plausible", lambda *a, **kw: True)
    monkeypatch.setattr(player, "_PLAYBACK_IDLE_CANDIDATE_SINCE", time.time() - 10)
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
    assert state.update_session.call_args.kwargs["session_state"] == session
    assert player.qt_shell_supervisor_state()["last_action"] == "restarted_active_playback"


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
