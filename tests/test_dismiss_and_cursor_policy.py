# SPDX-License-Identifier: GPL-3.0-only
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import threading
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest

from relaytv_app import (
    api_auth,
    config,
    cursor_policy,
    drm_qt,
    playback_service,
    player,
    routes,
    state,
)
from relaytv_app.routes import settings

DISMISS = "/x11/overlay/dismiss"


@pytest.mark.parametrize(
    ("env", "mode", "mpv"),
    [
        ({}, "autohide", "3000"),
        ({"RELAYTV_QT_CURSOR_MODE": " Blank ", "RELAYTV_CURSOR_MODE": "on"}, "hidden", "always"),
        ({"RELAYTV_CURSOR_MODE": "hidden", "RELAYTV_QT_CURSOR_AUTOHIDE": "1"}, "hidden", "always"),
        ({"RELAYTV_CURSOR_MODE": "visible"}, "visible", "no"),
        (
            {"RELAYTV_QT_CURSOR_MODE": "auto-hide", "RELAYTV_QT_CURSOR_AUTOHIDE": "off"},
            "autohide",
            "3000",
        ),
        ({"RELAYTV_QT_CURSOR_AUTOHIDE": "false"}, "visible", "no"),
        (
            {"RELAYTV_QT_CURSOR_AUTOHIDE": "yes", "RELAYTV_QT_CURSOR_HIDE_MS": "1050"},
            "autohide",
            "1050",
        ),
    ],
)
def test_cursor_modes(env, mode, mpv):
    assert cursor_policy.cursor_mode(env) == mode
    assert cursor_policy.dismiss_button_enabled(env) is (mode != "hidden")
    assert cursor_policy.mpv_cursor_autohide_value(env) == mpv


def test_cursor_timers(monkeypatch):
    env = {"RELAYTV_QT_CURSOR_AUTOHIDE_SEC": "1.75"}
    assert cursor_policy.cursor_autohide_timeout_ms(env) == 1750
    env["RELAYTV_QT_CURSOR_HIDE_MS"] = "1"
    assert cursor_policy.cursor_autohide_timeout_ms(env) == 250
    env["RELAYTV_QT_CURSOR_AUTOHIDE_MS"] = "21000"
    assert cursor_policy.cursor_autohide_timeout_ms(env) == 15000
    env["RELAYTV_QT_CURSOR_AUTOHIDE_MS"] = "inf"
    assert cursor_policy.cursor_autohide_timeout_ms(env) == 3000
    assert cursor_policy.cursor_hidden_refresh_ms({}) == 1000
    for raw, expected in [("oops", 1000), ("5", 250), ("15789", 10000)]:
        monkeypatch.setenv("RELAYTV_QT_CURSOR_REFRESH_MS", raw)
        assert cursor_policy.cursor_hidden_refresh_ms() == expected


@pytest.fixture(autouse=True)
def isolated_display(monkeypatch, tmp_path):
    monkeypatch.setenv("RELAYTV_API_TOKEN", "")
    monkeypatch.setenv("RELAYTV_MODE", "x11")
    monkeypatch.setenv("RELAYTV_PORT", "9123")
    monkeypatch.setenv("RELAYTV_IDLE_DASHBOARD_ENABLED", "1")
    config.runtime_config.refresh_from_env()
    monkeypatch.setattr(api_auth, "_DISMISS_TOKENS", {})
    monkeypatch.setattr(player, "_DISMISS_DIRS", {})
    monkeypatch.setattr(player, "_IDLE_BROWSER_PROFILE", None)
    monkeypatch.setattr(player, "_SPLASH_IPC_DIR", None)
    for name in ("MPV_PROC", "QT_SHELL_PROC", "IDLE_BROWSER_PROC", "SPLASH_PROC"):
        monkeypatch.setattr(player, name, None)
    monkeypatch.setattr(player, "_PLAYBACK_ACTIVE_INTENTS", set())
    monkeypatch.setattr(player, "_PLAYBACK_INFLIGHT_LOAD_INTENT", 0)
    monkeypatch.setattr(player, "_PLAYBACK_LOAD_STARTED_INTENT", None)
    monkeypatch.setattr(player, "_PLAYBACK_PUBLISHED_INTENT", None)
    monkeypatch.setattr(player, "_drm_qt_enabled", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(player.video_profile, "verified_mpv_options", lambda: [])
    monkeypatch.setattr(player, "_effective_ytdl_format", lambda *a, **kw: "best")
    monkeypatch.setattr(player, "_pi_hls_options", lambda settings: [])
    monkeypatch.setattr(player, "_persist_runtime_volume_before_stop", lambda: None)
    monkeypatch.setattr(player, "_cleanup_ipc_socket", lambda: None)
    # Never let the orphan sweep signal an unrelated desktop session.
    monkeypatch.setattr(player.os, "readlink", _without_pid_namespace(os.readlink))
    monkeypatch.setattr(player, "IPC_PATH", str(tmp_path / "mpv.sock"))
    monkeypatch.setattr(player, "native_qt_playback_explicitly_ended", lambda: False)
    monkeypatch.setattr(routes.x11_overlay, "stop_overlay", Mock())
    monkeypatch.setattr(routes, "_ensure_notification_surface", Mock())
    monkeypatch.setattr(routes, "_jellyfin_emit_stopped_hint", Mock())
    monkeypatch.setattr(player, "_emit_plex_timeline_from_now", Mock())
    monkeypatch.setattr(player, "update_history_progress", Mock())
    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(
        state, "SETTINGS", {"idle_dashboard_enabled": True, "idle_notifications_enabled": False}
    )
    monkeypatch.setattr(state, "NOW_PLAYING", None)
    monkeypatch.setattr(state, "SESSION_STATE", "idle")
    monkeypatch.setattr(state, "SESSION_POSITION", None)
    monkeypatch.setattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0)
    monkeypatch.setattr(state, "QUEUE", [{"url": "https://example.org/next"}])
    yield
    for owner in list(player._DISMISS_DIRS):
        player._clear_dismiss_file(owner)
    player._clear_idle_browser_profile()


def _without_pid_namespace(readlink):
    def read(path, *args, **kwargs):
        if path == "/proc/self/ns/pid":
            raise PermissionError
        return readlink(path, *args, **kwargs)

    return read


def test_scoped_capabilities_and_middleware(route_app, monkeypatch):
    monkeypatch.setenv("RELAYTV_API_TOKEN", "operator")
    config.runtime_config.refresh_from_env()
    local = TestClient(route_app, client=("127.0.0.1", 1234))
    remote = TestClient(route_app, client=("192.168.1.4", 1234))
    heartbeat = {api_auth.OVERLAY_TOKEN_HEADER: api_auth.overlay_client_token()}
    assert local.post(DISMISS, headers=heartbeat).status_code == 401
    first = api_auth.issue_dismiss_token("qt_shell")
    other = api_auth.issue_dismiss_token("standalone_mpv")
    token = api_auth.issue_dismiss_token("qt_shell")
    assert token != first
    assert api_auth.current_dismiss_token("standalone_mpv") == other
    assert local.post(DISMISS, headers={api_auth.DISMISS_TOKEN_HEADER: first}).status_code == 401
    headers = {api_auth.DISMISS_TOKEN_HEADER: token}
    assert local.post("/close", headers=headers).status_code == 401
    assert local.post("/x11/overlay/client_state", headers=headers).status_code == 401
    assert remote.post(DISMISS, headers=headers).status_code == 401
    assert (
        local.post(DISMISS, headers={**headers, "Sec-Fetch-Site": "cross-site"}).status_code == 403
    )
    assert state.SETTINGS["idle_dashboard_enabled"]
    assert local.post(DISMISS, headers=headers).status_code == 200
    assert api_auth.write_request_allowed(
        "POST", None, path=DISMISS + "/", dismiss_token=token, client_host="::1"
    )
    assert not api_auth.dismiss_request_allowed(
        "PUT", DISMISS, dismiss_token=token, client_host="::1"
    )
    assert not api_auth.dismiss_request_allowed(
        "POST", DISMISS, dismiss_token=token, client_host="testclient"
    )
    assert TestClient(route_app).post(DISMISS, headers=headers).status_code == 200
    api_auth.revoke_dismiss_token("qt_shell")
    assert not api_auth.current_dismiss_token("qt_shell")
    assert local.post(DISMISS, headers=headers).status_code == 401
    assert remote.post(DISMISS, headers={"Authorization": "Bearer operator"}).status_code == 200
    monkeypatch.delenv("RELAYTV_API_TOKEN")
    config.runtime_config.refresh_from_env()
    assert remote.post(DISMISS).status_code == 200


def test_idle_dismiss_terminates_owned_processes(route_app, monkeypatch):
    # Real processes blocked on a pipe stand in for fullscreen display children.
    def child():
        return subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE
        )

    with child() as browser, child() as splash, child() as shell:
        try:
            monkeypatch.setattr(player, "IDLE_BROWSER_PROC", browser)
            monkeypatch.setattr(player, "SPLASH_PROC", splash)
            monkeypatch.setattr(player, "QT_SHELL_PROC", shell)
            assert TestClient(route_app).post(DISMISS).json()["closed_playback"] is False
            assert all(proc.poll() is not None for proc in (browser, splash, shell))
            assert player.SPLASH_PROC is player.IDLE_BROWSER_PROC is player.QT_SHELL_PROC is None
        finally:
            for proc in (browser, splash, shell):
                if proc.poll() is None:
                    proc.kill()


@pytest.mark.parametrize("browser", [True, False])
def test_dismiss_during_idle_launch(monkeypatch, browser, tmp_path):
    ready, release = threading.Event(), threading.Event()

    def prepare():
        ready.set()
        assert release.wait(5)
        return "chromium" if browser else str(tmp_path)

    monkeypatch.setattr(player, "_has_x11_display", lambda: browser)
    monkeypatch.setattr(
        player, "_idle_browser_command" if browser else "splash_image_path", prepare
    )
    monkeypatch.setattr(player, "splash_enabled", lambda: True)
    monkeypatch.setattr(player, "_splash_video_mode", lambda: "x11")
    monkeypatch.setattr(subprocess, "Popen", Mock(side_effect=AssertionError("unexpected launch")))
    with ThreadPoolExecutor() as pool:
        launch = pool.submit(player._start_idle_browser if browser else player.start_splash_screen)
        assert ready.wait(5)
        try:
            routes.x11_overlay_dismiss()
        finally:
            release.set()
        launch.result(5)
    subprocess.Popen.assert_not_called()


def test_kiosk_profile_token_and_env(monkeypatch):
    monkeypatch.setenv("RELAYTV_API_TOKEN", "private")
    monkeypatch.delenv("RELAYTV_IDLE_URL", raising=False)
    monkeypatch.setattr(player, "_has_x11_display", lambda: True)
    monkeypatch.setattr(player, "_idle_browser_command", lambda: "chromium")
    proc = Mock()
    proc.poll.return_value = None
    proc.wait.side_effect = [subprocess.TimeoutExpired("chromium", 0.8), 0]
    monkeypatch.setattr(subprocess, "Popen", Mock(return_value=proc))
    assert player._start_idle_browser()
    args = subprocess.Popen.call_args.args[0]
    assert "--app=http://127.0.0.1:9123/idle?kiosk=1" in args
    profile = Path(next(a.split("=", 1)[1] for a in args if a.startswith("--user-data-dir=")))
    assert profile.is_dir()
    token = api_auth.current_dismiss_token("idle_browser")
    assert token and token not in str(subprocess.Popen.call_args)
    assert "RELAYTV_API_TOKEN" not in subprocess.Popen.call_args.kwargs["env"]
    player._stop_idle_browser()
    proc.terminate.assert_called_once()
    assert not profile.exists()
    assert not api_auth.current_dismiss_token("idle_browser")


@pytest.mark.parametrize("backend", ["qt_shell", "mpv", "external"])
def test_private_display_launch(monkeypatch, backend):
    monkeypatch.setenv("RELAYTV_API_TOKEN", "private")
    monkeypatch.setenv("RELAYTV_QT_OVERLAY_URL", "https://other.test/overlay")
    monkeypatch.setenv("RELAYTV_QT_CURSOR_MODE", "auto")
    monkeypatch.setenv("RELAYTV_QT_CURSOR_AUTOHIDE_MS", "4500")
    monkeypatch.setenv("RELAYTV_MPV_YTDL", "1")
    cap = "--script-opts-append=relaytv_pi_hls-height=720"
    monkeypatch.setattr(player, "_pi_hls_options", lambda settings: [cap])
    monkeypatch.setenv("MPV_ARGS", "")
    monkeypatch.setattr(player, "_effective_audio_device", lambda *a: "")
    monkeypatch.setattr(player, "_apply_startup_mpv_runtime_settings", lambda *a: None)
    monkeypatch.setattr(player, "_recover_audio_output_if_needed", lambda *a: None)
    monkeypatch.setattr(player, "wait_for_ipc_ready", lambda **kw: True)
    monkeypatch.setattr(player, "_qt_external_video_healthy_with_grace", lambda: True)
    monkeypatch.setattr(player, "_qt_runtime_uses_external_mpv", lambda: backend == "external")
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: backend != "mpv")
    script = Path(player.__file__).parent / "static/overlay/relaytv_dismiss.lua"
    assert script.is_file()
    proc = Mock()
    proc.poll.return_value = None
    monkeypatch.setattr(subprocess, "Popen", Mock(return_value=proc))
    player.start_mpv("https://example.org/video", video_mode="x11", start_pos=12)
    args = subprocess.Popen.call_args.args[0]
    env = subprocess.Popen.call_args.kwargs["env"]
    assert "RELAYTV_API_TOKEN" not in env and os.environ["RELAYTV_API_TOKEN"] == "private"
    assert "RELAYTV_API_TOKEN" not in player._mpv_launch_env()
    url = "http://127.0.0.1:9123" + DISMISS
    if backend == "qt_shell":
        owner = "qt_shell"
        assert f"--dismiss-url={url}" in args
        path = Path(next(a.split("=", 1)[1] for a in args if a.startswith("--dismiss-token-file=")))
    else:
        owner = "standalone_mpv"
        assert "--cursor-autohide=4500" in args
        prefix = args[:args.index("--{")]
        (opts,) = [a for a in prefix if a.startswith("--script-opts=")]
        assert opts.startswith("--script-opts=ytdl_hook-ytdl_path=")
        assert prefix.index(opts) < prefix.index(cap) < prefix.index(f"--script={script}")
        dismiss = "--script-opts-append=relaytv_dismiss-"
        assert f"{dismiss}dismiss_url={url}" in prefix
        assert f"{dismiss}timeout_ms=4500" in prefix
        path = Path(next(a.split("=", 2)[2] for a in prefix if a.startswith(dismiss + "token_file=")))
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    token = api_auth.current_dismiss_token(owner)
    assert token and path.read_text() == token
    assert token not in str(args) and token not in str(env)
    player.stop_mpv(restart_splash=False)
    assert not path.parent.exists()
    assert not api_auth.current_dismiss_token(owner)


@pytest.mark.parametrize("tail", [[], ["--", "movie"]])
def test_mpv_dismiss_preserves_operator_options_without_file_group(monkeypatch, tail):
    monkeypatch.setenv("RELAYTV_QT_CURSOR_MODE", "auto")
    monkeypatch.setattr(subprocess, "Popen", Mock())
    prefix = ["mpv", "--script-opts=a=1", "--script-opts=b=2"]
    player._spawn_standalone_mpv(prefix + tail, {}, "x11")
    args = subprocess.Popen.call_args.args[0]
    assert args[:len(prefix)] == prefix
    assert args[len(prefix)] == f"--script={player._DISMISS_SCRIPT}"
    assert args[len(prefix) + 4:] == tail


def test_mpv_dismiss_lua_pointer_and_private_post(tmp_path):
    script = Path(player._DISMISS_SCRIPT)
    source = script.read_text()
    assert '"-K", "-"' in source and "stdin_data" in source
    assert "X-RelayTV-Dismiss-Token: {{token}}" in source
    lua = shutil.which("lua")
    if not lua:
        pytest.skip("Lua interpreter unavailable")
    token_file = tmp_path / "token"
    token_file.write_text("private_token-test")
    # Drive the actual script with mpv's property notifications and callbacks.
    subprocess.run(
        [lua, "-", str(script), str(token_file)],
        check=True,
        input=r"""
local callbacks, overlay, timer = {}, {}, {}
local click, pos, posted, complete, updates
local url = "http://127.0.0.1:9123/x11/overlay/dismiss"
package.loaded["mp.options"] = { read_options = function(opts, name)
    assert(name == "relaytv_dismiss" and opts.timeout_ms == 3000)
    opts.token_file, opts.dismiss_url, opts.timeout_ms = arg[2], url, 99
end }
function overlay:update() updates = (updates or 0) + 1 end
function overlay:remove() updates = nil end
function timer:kill() self.active = false end
function timer:resume() self.active = true end
package.loaded.mp = {
    create_osd_overlay = function(kind) assert(kind == "ass-events"); return overlay end,
    observe_property = function(key, _, fn) callbacks[key] = fn end,
    register_event = function(key, fn) callbacks[key] = fn end,
    add_timeout = function(delay, fn) assert(delay == 0.25); timer.expire = fn; return timer end,
    add_forced_key_binding = function(key, name, fn)
        assert(key == "MBTN_LEFT" and name == "dismiss"); click = fn
    end,
    remove_key_binding = function(name) assert(name == "dismiss"); click = nil end,
    get_property_native = function(key) assert(key == "mouse-pos"); return pos end,
    command_native_async = function(command, fn) posted, complete = command, fn end,
}
dofile(arg[1])
local function move(x)
    pos = {x=x, y=45, hover=true}
    callbacks["mouse-pos"](nil, pos)
end
callbacks["osd-dimensions"](nil, {w=800, h=600})
move(750); move(750)
assert(not updates and not click and not timer.active)
move(200)
assert(updates and timer.active and not click)
move(755)
assert(click and overlay.data:find("pos(730,20)", 1, true))
callbacks["osd-dimensions"](nil, {w=900, h=600})
assert(not click and overlay.data:find("pos(830,20)", 1, true))
move(850)
pos.x = 100
click()
assert(not posted)
timer.expire()
assert(not updates and not click)
move(851)
click()
assert(not updates and not click and not timer.active)
local args = table.concat(posted.args, " ")
assert(posted.name == "subprocess" and posted.args[1] == "curl")
assert(args:find("-X POST", 1, true) and args:find("-K - " .. url, 1, true))
assert(args:find("--max-redirs 0", 1, true) and args:find("--max-time 4", 1, true))
assert(args:find("--variable token@" .. arg[2], 1, true))
assert(not args:find("private_token", 1, true) and not posted.stdin_data:find("private_token", 1, true))
move(852)
assert(not updates and not click)
complete(true, {status=0, stdout="500"})
move(853)
assert(updates and click)
click()
complete(true, {status=0, stdout="200"})
move(854)
assert(not updates and not click)
callbacks["file-loaded"]()
move(855)
assert(updates and click)
click()
local stale = complete
callbacks["file-loaded"]()
move(856)
click()
stale(false)
move(857)
assert(not updates and not click)
""",
        text=True,
    )


def test_cursor_overrides_and_headless(monkeypatch):
    monkeypatch.setattr(player, "_effective_audio_device", lambda *a: "")
    monkeypatch.setenv("RELAYTV_QT_CURSOR_MODE", "hidden")
    monkeypatch.setenv("MPV_ARGS", "")
    assert "--cursor-autohide=always" in player._build_splash_args("image", "x11")
    assert "--cursor-autohide=always" in player._build_mpv_args("movie", None, "wayland")
    monkeypatch.setenv("RELAYTV_QT_EXTERNAL_MPV_ARGS", "--cursor-autohide=no")
    monkeypatch.setenv("RELAYTV_SPLASH_ARGS", "--cursor-autohide=no")
    monkeypatch.setenv("MPV_ARGS", "--cursor-autohide=no")
    for args in (
        player._build_mpv_args("movie", None, "x11"),
        player._build_qt_external_mpv_args("movie", None),
        player._build_splash_args("image", "x11"),
    ):
        assert [a for a in args if a.startswith("--cursor-autohide")] == ["--cursor-autohide=no"]
    monkeypatch.setenv("RELAYTV_MODE", "headless")
    monkeypatch.setenv("MPV_ARGS", "")
    assert not any(
        a.startswith("--cursor-autohide") for a in player._build_mpv_args("movie", None, "x11")
    )


@pytest.mark.parametrize(
    "mode,hidden,installed",
    [
        ("drm", False, True),
        ("headless", False, True),
        ("x11", True, True),
        ("x11", False, False),
    ],
)
def test_no_mpv_capability_without_interactive_script(
    monkeypatch, tmp_path, mode, hidden, installed
):
    script = tmp_path / "relaytv_dismiss.lua"
    if installed:
        script.touch()
    monkeypatch.setattr(player, "_DISMISS_SCRIPT", str(script))
    monkeypatch.setenv("RELAYTV_MODE", mode)
    monkeypatch.setenv("RELAYTV_QT_CURSOR_MODE", "hidden" if hidden else "auto")
    monkeypatch.setattr(subprocess, "Popen", Mock())
    args = ["mpv", "--", "movie"]
    player._spawn_standalone_mpv(args, {}, "drm" if mode == "drm" else "x11")
    assert subprocess.Popen.call_args.args[0] == ["mpv", "--", "movie"]
    assert not api_auth.current_dismiss_token("standalone_mpv")


@pytest.mark.parametrize("owner", ["idle_browser", "qt_shell", "standalone_mpv"])
def test_failed_launch_revokes_capability(monkeypatch, tmp_path, owner):
    monkeypatch.setattr(player.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(player, "_has_x11_display", lambda: True)
    monkeypatch.setattr(player, "_idle_browser_command", lambda: "chromium")
    monkeypatch.setattr(player, "_effective_audio_device", lambda *a: "")
    monkeypatch.setattr(player, "_DISMISS_SCRIPT", __file__)
    monkeypatch.setenv("RELAYTV_QT_CURSOR_MODE", "auto")
    issued = []

    def fail(args, **kwargs):
        if args[0] in ("mpv", "chromium", sys.executable):
            issued.append(api_auth.current_dismiss_token(owner))
        raise OSError("failed launch")

    monkeypatch.setattr(subprocess, "Popen", fail)
    if owner == "idle_browser":
        assert not player._start_idle_browser()
    else:
        with pytest.raises(OSError, match="failed launch"):
            if owner == "qt_shell":
                player._start_qt_shell()
            else:
                player._spawn_standalone_mpv(["mpv", "--", "movie"], {}, "x11")
    assert len(issued) == 1 and issued[0]
    assert not api_auth.current_dismiss_token(owner)
    assert not list(tmp_path.glob("relaytv-*"))


@pytest.mark.parametrize("session,kms", [("playing", False), ("paused", False), ("paused", True)])
def test_dismiss_resumable_playback(route_app, monkeypatch, tmp_path, session, kms):
    original = {"url": "https://example.org/playing", "resume_pos": 3}
    state.update_session(session_state=session, now_playing=original, persist=False)
    monkeypatch.setattr(drm_qt, "enabled", lambda: kms)
    monkeypatch.setattr(player, "mpv_get", {"time-pos": 42, "duration": 60}.get)
    monkeypatch.setattr(player, "stop_playback_keep_qt_shell", Mock(return_value=True))
    monkeypatch.setattr(player, "stop_mpv", Mock())
    before = player.current_playback_intent()
    client = TestClient(route_app)
    response = client.post(DISMISS)
    assert response.json() == {
        "ok": True,
        "idle_dashboard_enabled": False,
        "closed_playback": True,
        "resume_available": True,
        "position": 42,
        "status": "closed",
    }
    assert json.loads((tmp_path / "settings.json").read_text())["idle_dashboard_enabled"] is False
    assert config.runtime_config.snapshot().raw("RELAYTV_IDLE_DASHBOARD_ENABLED") == "0"
    assert json.loads((tmp_path / "session.json").read_text())["now_playing"]["resume_pos"] == 42
    assert state.SESSION_POSITION == 42 and state.SESSION_STATE == "closed"
    assert state.AUTO_NEXT_SUPPRESS_UNTIL > 0
    assert player.current_playback_intent() == before + 1
    if kms:
        player.stop_playback_keep_qt_shell.assert_called_once_with()
        player.stop_mpv.assert_not_called()
        routes._ensure_notification_surface.assert_not_called()
    else:
        player.stop_playback_keep_qt_shell.assert_not_called()
        player.stop_mpv.assert_called_once_with(restart_splash=False)
        routes._ensure_notification_surface.assert_called_once_with(wait_for_subscriber=False)
    saved = dict(state.NOW_PLAYING)
    monkeypatch.setattr(player, "mpv_get", Mock(return_value=0))
    assert client.post("/close").json()["position"] == 42
    assert client.post(DISMISS).json()["closed_playback"] is False
    player.mpv_get.assert_not_called()
    assert player.current_playback_intent() == before + 1
    assert player.stop_playback_keep_qt_shell.call_count + player.stop_mpv.call_count == 1
    assert state.NOW_PLAYING == saved and state.QUEUE == [{"url": "https://example.org/next"}]
    player.update_history_progress.assert_called_once_with(
        original, position_sec=42, duration_sec=60, force=True
    )
    player._emit_plex_timeline_from_now.assert_called_once_with(
        original, "stopped", position_sec=42, duration_sec=60
    )
    assert player._emit_plex_timeline_from_now.call_args.args[0] is not original
    routes._jellyfin_emit_stopped_hint.assert_called_once_with(
        42, 60, now=original, playback_intent=before + 1
    )


def test_dismiss_during_load_keeps_previous_closed_item(route_app, monkeypatch):
    old = {"url": "https://example.org/previous", "resume_pos": 88, "closed": True}
    state.update_session(
        session_state="closed", now_playing=old, session_position=88, persist=False
    )
    monkeypatch.setattr(player, "mpv_get", Mock(return_value=0))
    monkeypatch.setattr(player, "stop_mpv", Mock())
    intent = player.claim_playback_intent()
    assert player._begin_playback_load(intent)
    try:
        response = TestClient(route_app).post(DISMISS).json()
        assert response["closed_playback"] and response["position"] == 88
        assert not player.playback_intent_current(intent)
        assert state.NOW_PLAYING == old and state.SESSION_POSITION == 88
        player.stop_mpv.assert_called_once_with(restart_splash=False)
        player.mpv_get.assert_not_called()
        player._emit_plex_timeline_from_now.assert_not_called()
        routes._jellyfin_emit_stopped_hint.assert_not_called()
    finally:
        player._end_playback_load(intent)


def test_new_play_during_dashboard_save_is_not_the_dismiss_target(route_app, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    save = state.update_settings

    def blocked_save(patch):
        entered.set()
        assert release.wait(5)
        return save(patch)

    monkeypatch.setattr(state, "update_settings", blocked_save)
    monkeypatch.setattr(player, "stop_mpv", Mock())
    client = TestClient(route_app)
    with ThreadPoolExecutor() as pool:
        dismiss = pool.submit(client.post, DISMISS)
        try:
            assert entered.wait(5)
            replacement = player.claim_playback_intent()
            assert player._begin_playback_load(replacement)
        finally:
            release.set()
        try:
            result = dismiss.result(5).json()
            assert result["status"] == "superseded" and not result["closed_playback"]
            assert not state.SETTINGS["idle_dashboard_enabled"]
            assert player.playback_intent_current(replacement)
            player.stop_mpv.assert_not_called()
        finally:
            player._end_playback_load(replacement)


def test_dismiss_failure_does_not_stop_display(route_app, monkeypatch):
    monkeypatch.setattr(state, "_SETTINGS_PUBLISHER", Mock())
    state._SETTINGS_PUBLISHER.publish.side_effect = OSError("disk full")
    monkeypatch.setattr(player, "stop_splash_screen", Mock())
    monkeypatch.setattr(playback_service, "close_current", Mock())
    assert TestClient(route_app).post(DISMISS).status_code == 500
    assert state.SETTINGS["idle_dashboard_enabled"]
    assert config.runtime_config.snapshot().raw("RELAYTV_IDLE_DASHBOARD_ENABLED") == "1"
    player.stop_splash_screen.assert_not_called()
    playback_service.close_current.assert_not_called()


@pytest.mark.parametrize("second", ["/close", DISMISS])
def test_concurrent_close_and_dismiss_report_once(route_app, monkeypatch, second):
    saving, release = threading.Event(), threading.Event()
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(state, "NOW_PLAYING", {"url": "https://example.org/current"})
    monkeypatch.setattr(player, "stop_mpv", Mock())

    # Block before retiring the intent so the queued request would otherwise
    # snapshot the old generation and incorrectly report "superseded".
    save = state.update_settings

    def blocked_save(patch):
        saving.set()
        assert release.wait(5)
        return save(patch)

    monkeypatch.setattr(state, "update_settings", blocked_save)
    monkeypatch.setattr(player, "mpv_get", {"time-pos": 19}.get)
    client = TestClient(route_app)
    waiting = threading.Event()
    wait_for = settings._effects_changed.wait_for

    def observe(predicate, *args, **kwargs):
        if not predicate():
            waiting.set()
        return wait_for(predicate, *args, **kwargs)

    monkeypatch.setattr(settings._effects_changed, "wait_for", observe)
    with ThreadPoolExecutor() as pool:
        dismiss = pool.submit(client.post, DISMISS)
        try:
            assert saving.wait(5)
            close = pool.submit(client.post, second)
            assert waiting.wait(3)
        finally:
            release.set()
        for request in (dismiss, close):
            result = request.result(5).json()
            assert result["status"] == "closed" and result["resume_available"] is True
            assert result["position"] == 19
    player.stop_mpv.assert_called_once()
    player._emit_plex_timeline_from_now.assert_called_once()
    routes._jellyfin_emit_stopped_hint.assert_called_once()


@pytest.mark.parametrize("endpoint", [DISMISS, "/close"])
def test_close_targets_generation_at_front_of_settings_queue(route_app, monkeypatch, endpoint):
    waiting = threading.Event()
    wait_for = settings._effects_changed.wait_for

    def observe(predicate, *args, **kwargs):
        if not predicate():
            waiting.set()
        return wait_for(predicate, *args, **kwargs)

    monkeypatch.setattr(settings._effects_changed, "wait_for", observe)
    monkeypatch.setattr(player, "mpv_get", {"time-pos": 23}.get)
    monkeypatch.setattr(player, "stop_mpv", Mock())
    monkeypatch.setattr(player, "start_splash_screen", Mock())
    client = TestClient(route_app)
    with ThreadPoolExecutor() as pool:
        with settings.ordered_settings_effects({"idle_dashboard_enabled"}):
            closing = pool.submit(client.post, endpoint)
            assert waiting.wait(5)
            player.claim_playback_intent()
            state.update_session(session_state="playing", now_playing={"url": "new"}, persist=False)
        result = closing.result(5).json()
    assert result["status"] == "closed" and result["position"] == 23
    player.stop_mpv.assert_called_once_with(restart_splash=False)


@pytest.mark.parametrize("qt", [False, True])
def test_idle_restart_allows_new_intent_while_holding_display_lock(monkeypatch, qt):
    entered, release = threading.Event(), threading.Event()

    def startup(**kwargs):
        assert player.MPV_LOCK.owned_by_current_thread()
        assert player.MPV_PROC is None
        entered.set()
        assert release.wait(5)

    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: qt)
    monkeypatch.setattr(player, "_idle_qt_shell_enabled", lambda: True)
    monkeypatch.setattr(player, "ensure_qt_shell_idle" if qt else "start_splash_screen", startup)
    monkeypatch.setattr(player, "MPV_PROC", Mock())
    with ThreadPoolExecutor() as pool:
        closing = pool.submit(
            playback_service.close_current, idle_surface_enabled=True, keep_shell_allowed=False,
        )
        try:
            assert entered.wait(5)
            replacement = pool.submit(player.claim_playback_intent).result(2)
        finally:
            release.set()
        assert closing.result(5)["closed_playback"]
    assert player.playback_intent_current(replacement)


def test_close_skips_idle_restart_after_new_claim(route_app, monkeypatch):
    stopped, release = threading.Event(), threading.Event()
    clear = player.clear_uncommitted_playback_load

    def after_teardown(intent):
        clear(intent)
        stopped.set()
        assert release.wait(5)

    monkeypatch.setattr(player, "clear_uncommitted_playback_load", after_teardown)
    monkeypatch.setattr(player, "start_splash_screen", Mock())
    monkeypatch.setattr(routes, "_idle_visual_surface_enabled_for_player", lambda: True)
    with ThreadPoolExecutor() as pool:
        closing = pool.submit(TestClient(route_app).post, "/close")
        try:
            assert stopped.wait(5)
            player.claim_playback_intent()
        finally:
            release.set()
        assert closing.result(5).status_code == 200
    player.start_splash_screen.assert_not_called()
    routes._ensure_notification_surface.assert_not_called()


def test_concurrent_settings_wait_for_idle_teardown(route_app, monkeypatch):
    entered, release, waiting = threading.Event(), threading.Event(), threading.Event()
    client = TestClient(route_app)
    wait_for = settings._effects_changed.wait_for

    def observe(predicate, *args, **kwargs):
        if not predicate():
            waiting.set()
        return wait_for(predicate, *args, **kwargs)

    def stop():
        entered.set()
        assert release.wait(5)

    monkeypatch.setattr(settings._effects_changed, "wait_for", observe)
    monkeypatch.setattr(player, "stop_splash_screen", stop)
    monkeypatch.setattr(routes, "_ensure_idle_dashboard_surface", Mock())
    with ThreadPoolExecutor() as pool:
        dismiss = pool.submit(client.post, DISMISS)
        try:
            assert entered.wait(5)
            enable = pool.submit(client.post, "/settings", json={"idle_dashboard_enabled": True})
            assert waiting.wait(5)
            assert not state.SETTINGS["idle_dashboard_enabled"]
        finally:
            release.set()
        assert dismiss.result(5).status_code == enable.result(5).status_code == 200
    assert state.SETTINGS["idle_dashboard_enabled"]
    routes._ensure_idle_dashboard_surface.assert_called_once()
