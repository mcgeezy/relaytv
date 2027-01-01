# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the EGLFS shell startup, rendering and shutdown paths without a display."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import ctypes
import json
from pathlib import Path
from queue import Queue
import runpy
import sys
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from fastapi.testclient import TestClient
from test_qt_shell_engine import native_layers as native_layers

from relaytv_app import player, state
from relaytv_app import qt_shell_app as shell
from relaytv_app import qt_shell_engine as engine
from relaytv_app.main import create_app
from relaytv_app.routes import settings as settings_routes

pytestmark = pytest.mark.native


@pytest.fixture
def qt(monkeypatch, tmp_path):
    # The shell reads the environment, while the in-process API has already
    # captured its paths and may carry a previous player's saved volume.
    monkeypatch.setenv("RELAYTV_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(state, "SETTINGS_STATE_FILE", "settings.json")
    monkeypatch.setattr(state, "SETTINGS", {**state._default_settings(), "volume": 100.0})
    monkeypatch.setattr(player, "_ACTIVE_VOLUME", None)
    monkeypatch.setattr(player, "_LAST_SYNCED_SETTINGS_VOLUME", None)
    # Deliberately conflicting options left by an older desktop installation.
    for k, value in {
        "RELAYTV_MODE": "drm-qt",
        "RELAYTV_VIDEO_MODE": "drm",
        "QT_QPA_PLATFORM": "eglfs",
        "RELAYTV_QT_CURSOR_MODE": "autohide",
        "RELAYTV_QT_LIBMPV": "0",
        "RELAYTV_QT_OVERLAY_ENABLED": "0",
        "RELAYTV_QT_OVERLAY_TOPLEVEL": "1",
        "RELAYTV_QT_LIBMPV_TOPLEVEL_OVERLAY": "1",
        "RELAYTV_QT_NATIVE_TOASTS": "1",
        "RELAYTV_QT_NATIVE_TOASTS_TOPLEVEL": "1",
        "RELAYTV_QT_NATIVE_IDLE": "1",
        "RELAYTV_QT_NATIVE_IDLE_TOPLEVEL": "1",
        "RELAYTV_QT_OVERLAY_URL": "http://127.0.0.1:8787/x11/overlay",
        "RELAYTV_QT_RUNTIME_STATUS_FILE": str(tmp_path / "status.json"),
        "MPV_IPC_PATH": str(tmp_path / "mpv.sock"),
        "QTWEBENGINE_CHROMIUM_FLAGS": "",
    }.items():
        monkeypatch.setenv(k, value)
    monkeypatch.delenv("RELAYTV_QT_OVERLAY_SOFTWARE", raising=False)

    modules = {}
    for name in (
        "PySide6",
        "PySide6.QtCore",
        "PySide6.QtGui",
        "PySide6.QtWidgets",
        "PySide6.QtWebEngineCore",
        "PySide6.QtWebEngineWidgets",
        "relaytv_app.qt_shell_widgets",
    ):
        modules[name] = MagicMock()
        monkeypatch.setitem(sys.modules, name, modules[name])
    core = modules["PySide6.QtCore"]
    widgets = modules["relaytv_app.qt_shell_widgets"]
    ui = modules["PySide6.QtWidgets"]
    video = widgets._LibMpvVideoWidget.return_value
    video.render_failed = False
    video.isValid.return_value = True
    app = ui.QApplication.return_value
    app.exec.return_value = 0
    fake_player = Mock(rendered_frames=0)
    fake_player.render_context_ready.return_value = True
    fake_player.runtime_snapshot.return_value = {}
    signals = Mock(return_value=nullcontext())
    status = Mock()
    subprocess = Mock(side_effect=AssertionError("attempted --wid"))
    lifecycle = Mock(return_value=(Mock(), None))
    monkeypatch.setattr(shell, "locale", Mock())
    monkeypatch.setattr(shell, "_QtLibMpvPlayer", Mock(return_value=fake_player))
    monkeypatch.setattr(shell, "SubprocessMpvEngine", subprocess)
    monkeypatch.setattr(shell, "_install_shutdown_signals", signals)
    monkeypatch.setattr(shell, "_attach_overlay_lifecycle", lifecycle)
    monkeypatch.setattr(shell, "_setup_cursor_management", lambda **kw: {"enabled": False})
    monkeypatch.setattr(shell, "_qt_runtime_control_file", lambda: "")
    monkeypatch.setattr(shell, "_atomic_write_json", status)
    return SimpleNamespace(
        app=app,
        player=fake_player,
        video=video,
        widgets=widgets,
        ui=ui,
        core=core,
        web=modules["PySide6.QtWebEngineWidgets"].QWebEngineView,
        status=status,
        signals=signals,
        lifecycle=lifecycle,
        subprocess=subprocess,
    )


@pytest.mark.parametrize("arch", ["x86_64", "aarch64"])
def test_single_fullscreen_embedded_shell(qt, monkeypatch, arch):
    monkeypatch.setattr(shell.platform, "machine", lambda: arch)
    assert shell.main([]) == 0
    qt.ui.QMainWindow.assert_called_once_with()
    window = qt.ui.QMainWindow.return_value
    window.showFullScreen.assert_called_once_with()
    window.setCentralWidget.assert_called_once_with(qt.video)
    qt.video.winId.assert_not_called()
    assert qt.widgets._DismissButton.call_args.args == (window,)
    assert qt.widgets._DismissButton.call_args.kwargs["tool_window"] is False
    qt.web.assert_called_once_with(qt.video)
    qt.web.return_value.page.return_value.setBackgroundColor.assert_called_once_with(
        qt.core.Qt.transparent
    )
    assert qt.lifecycle.call_args.kwargs["overlay_url"].endswith("/x11/overlay")
    assert qt.lifecycle.call_args.kwargs["overlay_health"]["software_mode"] is True
    qt.widgets._NativeIdleLayer.assert_not_called()
    qt.widgets._NativeToastLayer.assert_not_called()
    qt.subprocess.assert_not_called()


@pytest.mark.parametrize("platform,libmpv,toplevel,tool", [
    ("wayland", True, False, False), ("xcb", True, False, False),
    ("xcb", True, True, True), ("xcb", False, False, True),
])
def test_dismiss_placement_and_overlay_repairs(qt, monkeypatch, platform, libmpv, toplevel, tool):
    monkeypatch.setenv("RELAYTV_MODE", "x11")
    monkeypatch.setenv("QT_QPA_PLATFORM", platform)
    monkeypatch.setenv("RELAYTV_HOST_SESSION_TYPE", "wayland")
    monkeypatch.setenv("RELAYTV_QT_OVERLAY_ENABLED", "1")
    monkeypatch.setenv("RELAYTV_QT_LIBMPV", str(int(libmpv)))
    monkeypatch.setenv("RELAYTV_QT_OVERLAY_TOPLEVEL", str(int(toplevel)))
    monkeypatch.setenv("RELAYTV_QT_NATIVE_TOASTS_TOPLEVEL", "0")
    qt.subprocess.side_effect = None
    stack = []
    layer = qt.ui.QMainWindow.return_value if toplevel else qt.web.return_value
    layer.raise_.side_effect = lambda: stack.append("overlay")
    qt.widgets._NativeToastLayer.return_value.raise_.side_effect = lambda: stack.append("toast")
    qt.widgets._DismissButton.return_value.sync_stack.side_effect = lambda: stack.append("dismiss")

    def run():
        opts = qt.widgets._DismissButton.call_args.kwargs
        assert opts["tool_window"] is tool
        assert opts["use_wayland_window_flags"]
        assert opts["eligible"]()
        layout = qt.lifecycle.call_args.kwargs["layout_overlay"]
        timer = qt.core.QTimer.return_value
        nudge = next(c.args[0] for c in timer.timeout.connect.call_args_list
                     if c.args[0].__name__ == "_nudge_overlay_stack")
        for repair in (layout, nudge):
            stack.clear()
            repair()
            assert stack == ["overlay", "toast", "dismiss"]
        return 0

    qt.app.exec.side_effect = run
    assert shell.main([]) == 0


def test_drm_qt_blank_screen_and_rearm_after_settings_or_playback(qt, tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"idle_dashboard_enabled":false}')
    button = qt.widgets._DismissButton.return_value

    def run():
        eligible = qt.widgets._DismissButton.call_args.kwargs["eligible"]
        assert not eligible()
        heartbeat = qt.core.QTimer.return_value.timeout.connect.call_args.args[0]
        qt.player.runtime_snapshot.return_value = engine.build_runtime_snapshot(
            initialized=True, path="loading", core_idle=True,
        )
        heartbeat()
        assert eligible()
        button.rearm.assert_called_once()
        qt.player.runtime_snapshot.return_value = engine.build_runtime_snapshot(
            initialized=True, path="clip", paused=True, core_idle=True, current_vo="libmpv",
        )
        heartbeat()
        assert eligible()
        button.hide.reset_mock()
        qt.player.runtime_snapshot.return_value = engine.build_runtime_snapshot(
            initialized=True, current_vo="libmpv", core_idle=True,
        )
        heartbeat()
        assert not eligible()
        button.hide.assert_called_once()
        qt.video.update.assert_called_once_with()
        path.write_text('{"idle_dashboard_enabled":true}')
        qt.core.QFileSystemWatcher.return_value.fileChanged.connect.call_args.args[0](str(path))
        assert eligible()
        assert button.rearm.call_count == 2
        return 0

    qt.app.exec.side_effect = run
    assert shell.main([]) == 0


def test_hidden_mode_creates_no_dismiss_control(qt, monkeypatch):
    monkeypatch.setenv("RELAYTV_QT_CURSOR_MODE", "hidden")
    assert shell.main([]) == 0
    qt.widgets._DismissButton.assert_not_called()


def test_classic_drm_does_not_select_qt_policy(qt, monkeypatch):
    monkeypatch.setenv("RELAYTV_MODE", "drm")
    assert not shell._libmpv_enabled()
    assert not shell._embedded_web_overlay_enabled()
    assert shell._native_idle_overlay_enabled()
    assert shell._native_overlay_toasts_enabled()


@pytest.mark.parametrize("failure", ["qpa", "web", "mpv", "context", "widget", "paint"])
def test_no_fallback_or_healthy_idle_after_failed_startup(qt, monkeypatch, failure):
    if failure == "qpa":
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    elif failure == "web":
        monkeypatch.setitem(sys.modules, "PySide6.QtWebEngineWidgets", None)
    elif failure == "mpv":
        qt.player.start.side_effect = RuntimeError("unavailable")
    elif failure == "context":
        qt.player.render_context_ready.return_value = False
    elif failure == "widget":
        qt.video.isValid.return_value = False
    else:
        qt.video.render_failed = True
    assert shell.main([]) != 0
    qt.subprocess.assert_not_called()
    qt.app.exec.assert_not_called()
    qt.status.assert_not_called()
    if failure not in ("qpa", "web"):
        qt.player.terminate.assert_called_once_with()


def test_shutdown_cannot_report_lost_context_on_queued_heartbeat(qt, monkeypatch):
    check_control = Mock(return_value=False)
    monkeypatch.setattr(engine.QtRuntimeController, "handle_control_file", check_control)

    def run():
        timer = qt.core.QTimer.return_value
        heartbeat = timer.timeout.connect.call_args.args[0]
        heartbeat()
        qt.status.assert_called_once()
        qt.signals.call_args.args[0]()  # the SIGTERM handler in the Qt event loop
        timer.stop.assert_called_once()
        qt.video.release_render_context.assert_called_once()
        qt.player.render_context_ready.return_value = False
        heartbeat()  # an already queued event before app.quit takes effect
        return 0

    qt.app.exec.side_effect = run
    assert shell.main([]) == 0
    qt.status.assert_called_once()
    check_control.assert_called_once()
    qt.app.exit.assert_not_called()
    qt.player.terminate.assert_called_once()


def test_failed_initial_load_exits_shell(qt):
    def run():
        for call in qt.core.QTimer.singleShot.call_args_list:
            if call.args[0] == 0:
                call.args[1]()
        return qt.app.exit.call_args.args[0]

    qt.app.exec.side_effect = run
    qt.player.load_stream.side_effect = RuntimeError("loadfile failed")
    assert shell.main(["--stream=clip"]) == 3
    qt.player.load_stream.assert_called_once_with("clip", None, None)
    qt.player.terminate.assert_called_once()


def test_paint_failure_during_playback_exits_shell(qt):
    def run():
        qt.video.render_failed = True
        qt.core.QTimer.return_value.timeout.connect.call_args.args[0]()
        return qt.app.exit.call_args.args[0]

    qt.app.exec.side_effect = run
    assert shell.main(["--stream=clip"]) == 3
    qt.status.assert_not_called()
    qt.player.terminate.assert_called_once()


def test_gl_widget_reports_missing_fbo_and_failed_render(qt, monkeypatch):
    # Exercise the real paint hook with a display-free Qt import.
    monkeypatch.setitem(sys.modules, "relaytv_app.qt_cursor_filter", MagicMock())
    monkeypatch.setitem(sys.modules, "PySide6.QtNetwork", MagicMock())
    monkeypatch.setitem(sys.modules, "PySide6.QtOpenGLWidgets", MagicMock(QOpenGLWidget=object))
    qt.ui.QWidget = qt.core.QObject = object
    widget = runpy.run_path(
        str(Path(shell.__file__).with_name("qt_shell_widgets.py")),
        run_name="relaytv_app.qt_shell_widgets_test",
    )["LibMpvVideoWidget"]
    video = qt.video
    video._player = qt.player
    video.defaultFramebufferObject.return_value = 0
    widget.paintGL(video)
    qt.player.render.assert_not_called()
    assert video.render_failed
    video.render_failed = False
    video.defaultFramebufferObject.return_value = 7
    qt.player.render.side_effect = RuntimeError("GL error")
    widget.paintGL(video)
    qt.player.render.assert_called_once()
    assert video.render_failed


@pytest.mark.parametrize(
    "hwdec,extra,scaler",
    [
        ("vaapi", "--vo=drm --wid=7 --force-window=yes", "bilinear"),
        ("drm-copy", "--cscale=spline36", "spline36"),
    ],
)
def test_gl_output_options_preserve_hwdec_and_explicit_scaler(
    monkeypatch, tmp_path, hwdec, extra, scaler
):
    monkeypatch.setenv("RELAYTV_MODE", "drm-qt")
    monkeypatch.setenv("RELAYTV_MPV_HWDEC", hwdec)
    monkeypatch.setenv("RELAYTV_QT_SHELL_MPV_ARGS", extra)
    monkeypatch.setenv("MPV_LOG_FILE", str(tmp_path / "mpv.log"))
    player = shell._QtLibMpvPlayer()
    player._lib = Mock()
    player._lib.mpv_create.return_value = 1
    player._lib.mpv_set_option_string.return_value = 0
    player._lib.mpv_initialize.return_value = 0
    player.start(
        stream="",
        audio=None,
        start_pos=None,
        ipc_path=None,
        audio_device=None,
        sub_lang=None,
        volume=None,
        ytdl_enabled=False,
        ytdl_path=None,
        ytdl_format=None,
        ytdl_raw_options=None,
        user_agent=None,
        referrer=None,
    )
    opts = {k: v for _, k, v in (c.args for c in player._lib.mpv_set_option_string.call_args_list)}
    assert opts[b"vo"] == b"libmpv" and b"wid" not in opts
    assert opts[b"force-window"] == b"no"
    assert opts[b"hwdec"] == hwdec.encode()
    assert opts[b"cscale"] == scaler.encode()
    control = engine.QtRuntimeController(control_file="", engine=player)
    result = control.handle_control_request(
        {"request_id": "test", "action": "load_stream", "stream": "clip"}
    )
    assert not result["ok"] and "render context" in result["error"]
    player._lib.mpv_command.assert_not_called()


@pytest.mark.parametrize("missing", [False, True])
def test_drm_qt_loads_only_the_patched_libmpv(monkeypatch, missing):
    monkeypatch.setenv("RELAYTV_MODE", "drm-qt")
    lookup = Mock(return_value="libmpv.so.2")
    load = Mock(side_effect=OSError("private library unavailable") if missing else None)
    monkeypatch.setattr(engine, "_find_libmpv", lookup)
    monkeypatch.setattr(engine.ctypes, "CDLL", load)
    player = shell._QtLibMpvPlayer()
    if missing:
        with pytest.raises(OSError, match="private library unavailable"):
            player._bind_api()
    else:
        player._bind_api()
        assert player._lib is load.return_value
    load.assert_called_once_with("/opt/relaytv/libmpv-drm-qt/libmpv.so.2")
    lookup.assert_not_called()


def test_render_progress_requires_successful_frame_update(monkeypatch):
    player = engine.LibMpvEngine()
    lib = Mock()
    monkeypatch.setattr(engine, "_find_libmpv", lambda: "libmpv")
    load = Mock(return_value=lib)
    monkeypatch.setattr(engine.ctypes, "CDLL", load)
    player._bind_api()
    load.assert_called_once_with("libmpv")
    assert lib.mpv_render_context_render.restype is ctypes.c_int
    player._have_render = True
    player._render_ctx = ctypes.c_void_p(1)
    lib.mpv_render_context_update.side_effect = [0, 1, 1]
    lib.mpv_render_context_render.side_effect = [0, 0, -1]
    lib.mpv_error_string.return_value = b"GL error"
    player.render(fbo=1, width=640, height=360)
    assert player.rendered_frames == 0
    player.render(fbo=1, width=640, height=360)
    assert player.rendered_frames == 1
    with pytest.raises(RuntimeError, match="GL error"):
        player.render(fbo=1, width=640, height=360)
    assert player.rendered_frames == 1


def test_watchdog_repaints_once_when_video_output_disappears(qt):
    watchdog = shell._DrmQtRenderWatchdog(qt.player, qt.video)
    for output in ("", "libmpv", "libmpv"):
        assert not watchdog.check({"mpv_runtime_current_vo": output})
    assert not watchdog.check({})
    qt.video.update.assert_not_called()
    assert not watchdog.check({"mpv_runtime_current_vo": ""})
    assert not watchdog.check({"mpv_runtime_current_vo": ""})
    qt.video.update.assert_called_once_with()


def test_watchdog_retries_stalled_video_and_ignores_nonvideo(qt, monkeypatch):
    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(shell, "time", SimpleNamespace(monotonic=lambda: clock.now))
    watchdog = shell._DrmQtRenderWatchdog(qt.player, qt.video)
    track = {"type": "video", "selected": True}
    snap = engine.build_runtime_snapshot(
        initialized=True, paused=False, time_pos=0, path="clip", track_list=[track]
    )

    def sample(t):
        clock.now = t
        snap["mpv_runtime_time_pos"] = t
        return watchdog.check(snap)

    assert not sample(0)
    assert not sample(1)
    qt.video.update.assert_called_once()
    qt.player.rendered_frames += 1
    assert not sample(5)
    assert snap["mpv_runtime_rendered_frames"] == 1
    assert sample(11)
    snap["mpv_runtime_paused"] = True
    assert not sample(12)
    snap["mpv_runtime_paused"] = False
    assert not sample(20)
    track["albumart"] = True
    assert not sample(30)
    track.clear()
    track.update(type="audio", selected=True)
    assert not sample(40)
    assert not sample(50)


def test_drm_qt_reports_physical_screen_dimensions(qt):
    screen = qt.ui.QMainWindow.return_value.screen.return_value
    screen.size.return_value.width.return_value = 960
    screen.size.return_value.height.return_value = 540
    screen.devicePixelRatio.return_value = 2

    def run():
        qt.core.QTimer.return_value.timeout.connect.call_args.args[0]()
        return 0

    qt.app.exec.side_effect = run
    assert shell.main([]) == 0
    assert any(call.args[1].get("qt_screen_mode") == "1920x1080" for call in qt.status.call_args_list)


def test_native_idle_heartbeat_only_dispatches_transitions(qt, monkeypatch):
    monkeypatch.setenv("RELAYTV_MODE", "x11")
    monkeypatch.setenv("QT_QPA_PLATFORM", "xcb")
    monkeypatch.setenv("RELAYTV_QT_LIBMPV", "1")
    idle = qt.widgets._NativeIdleLayer.return_value
    toast = qt.widgets._NativeToastLayer.return_value
    idle.set_idle_active.side_effect = lambda active: setattr(idle.isVisible, "return_value", active)

    def run():
        timer = qt.core.QTimer.return_value
        timer.start.assert_called_with(300)
        heartbeat = timer.timeout.connect.call_args.args[0]
        for playing in (False, False, True, True, False, False):
            qt.player.runtime_snapshot.return_value = {"mpv_runtime_playback_active": playing}
            heartbeat()
        assert [c.args for c in idle.set_idle_active.call_args_list] == [(True,), (False,), (True,)]
        assert toast.clear_all.call_count == 2
        idle.isVisible.return_value = False
        for _ in range(5):
            heartbeat()
        assert idle.isVisible() and idle.set_idle_active.call_count == 4
        assert toast.clear_all.call_count == 2
        return 0

    qt.app.exec.side_effect = run
    assert shell.main([]) == 0


def test_post_settings_refreshes_visible_native_idle_via_qt_socket(
    qt, native_layers, tmp_path, monkeypatch,
):
    monkeypatch.setenv("RELAYTV_MODE", "x11")
    monkeypatch.setenv("QT_QPA_PLATFORM", "xcb")
    monkeypatch.setenv("RELAYTV_QT_LIBMPV", "1")
    control = tmp_path / "control.json"
    monkeypatch.setenv("RELAYTV_QT_RUNTIME_CONTROL_FILE", str(control))
    monkeypatch.setattr(shell, "_qt_runtime_control_file", lambda: str(control))
    monkeypatch.setattr(player, "QT_SHELL_PROC", Mock(poll=lambda: None))
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(player, "can_apply_live_runtime_settings", lambda: False)
    state.SETTINGS.update(device_name="Den", locale="en", clock_format="12h",
                          idle_qr_enabled=True, idle_qr_size=168)
    monkeypatch.setattr(settings_routes.discovery_mdns, "refresh_advertise_async", Mock())
    monkeypatch.setattr(settings_routes.jellyfin_receiver, "set_device_identity", Mock())
    client = TestClient(create_app(testing=True))

    # Keep the real Qt socket server and dispatcher. Pump the queued signal
    # on the shell thread and route the widget's settings GET through ASGI.
    events = Queue()
    qt.core.QObject = object
    wake = qt.core.Signal.return_value
    wake.emit.side_effect = lambda: events.put(wake.connect.call_args.args[0])
    ns, _ = native_layers
    idle = ns["_NativeIdleLayer"](None, overlay_url="http://127.0.0.1:8787/x11/overlay")
    idle.show = lambda: idle.setVisible(True)
    idle.hide = lambda: idle.setVisible(False)
    idle._forecast_box.count = lambda: 0
    qt.widgets._NativeIdleLayer.return_value = idle
    requests = []
    shell_thread = threading.get_ident()

    def fetch(path, callback):
        requests.append((path, threading.get_ident()))
        if path == "/settings":
            callback(client.get(path).json())
        elif path == "/idle/weather":
            callback({"current": {"temperature_2m": 18}})

    idle._request_json = fetch
    send = Mock(wraps=player.qt_control_ipc.send_control_command_socket)
    monkeypatch.setattr(player.qt_control_ipc, "send_control_command_socket", send)

    def run():
        heartbeat = qt.core.QTimer.return_value.timeout.connect.call_args.args[0]
        assert idle.isVisible()
        assert [path for path, _ in requests].count("/settings") == 1
        with ThreadPoolExecutor(1) as pool:
            def save(patch, *, notify=True, visible=True):
                send.reset_mock()
                requests.clear()
                post = pool.submit(client.post, "/settings", json=patch)
                if notify:
                    events.get(timeout=3)()
                assert post.result(timeout=3).is_success
                for _ in range(5):
                    heartbeat()
                assert events.empty()
                assert send.call_count == int(notify)
                if notify:
                    assert send.call_args.args[1] == {"action": "refresh_idle_settings"}
                assert requests.count(("/settings", shell_thread)) == int(notify and visible)
                assert all(tid == shell_thread and path != "/x11/host_urls" for path, tid in requests)

            save({"device_name": "Kitchen"})
            assert idle._device_label.text == "Kitchen"
            save({"locale": "es"})
            assert idle._locale == "es"
            save({"clock_format": "24h"})
            assert idle._clock_format == "24h"
            save({"idle_qr_enabled": False})
            assert not idle._qr_enabled
            save({"idle_qr_size": 223})
            assert idle._qr_size == 223
            save({"weather": {**state.get_settings()["weather"], "location_name": "Home"}})
            assert idle._weather_location.text == "Home"
            assert len(requests) == 1
            save({"idle_panels": {"weather": {"enabled": True, "layout": "minimal"}}})
            assert not idle._weather_location.isVisible()
            assert len(requests) == 1
            for coordinate in ("latitude", "longitude"):
                save({"weather": {**state.get_settings()["weather"], coordinate: 0}})
                assert requests.count(("/idle/weather", shell_thread)) == 1
            multi = {
                "device_name": "Patio", "idle_qr_enabled": True, "seerr_api_key": "private",
                "weather": {"latitude": 37, "longitude": -122, "location_name": "Bay"},
            }
            save(multi)
            assert idle._device_label.text == "Patio" and idle._qr_enabled
            assert requests.count(("/idle/weather", shell_thread)) == 1
            save(multi, notify=False)
            assert state.get_settings()["volume"] == 100.0
            save({"volume": 42}, notify=False)
            assert json.loads((tmp_path / "settings.json").read_text())["volume"] == 42

            qt.player.runtime_snapshot.return_value = {"mpv_runtime_playback_active": True}
            heartbeat()
            assert not idle.isVisible()
            save({"device_name": "Office"}, visible=False)
            assert not requests
            qt.player.runtime_snapshot.return_value = {}
            heartbeat()
            assert requests.count(("/settings", shell_thread)) == 1
            assert idle._device_label.text == "Office"
        return 0

    qt.app.exec.side_effect = run
    assert shell.main([]) == 0
    assert not control.exists()
