# SPDX-License-Identifier: GPL-3.0-only
"""Revert-proof tests for Wave 2: mpv_options, qt_shell_widgets, fresh LibMpv IPC, and peek_proxy_url."""

from __future__ import annotations

import ast
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib
import inspect
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
from types import ModuleType, SimpleNamespace

import pytest

import relaytv_app
from relaytv_app import mpv_options, player, qt_shell_app, qt_shell_engine, youtube_stream
from relaytv_app.qt_shell_engine import LibMpvEngine


SOURCE_AUDIO = "https://rr1.googlevideo.com/videoplayback?mime=audio%2Fwebm&clen=800000&sig=s1"
SOURCE_VIDEO = "https://rr2.googlevideo.com/videoplayback?mime=video%2Fmp4&clen=1200000&sig=s2"
SOURCE_OTHER = "https://rr3.googlevideo.com/videoplayback?mime=video%2Fmp4&clen=900000&sig=s3"


class _UnixMpvIpcServer:
    """Minimal AF_UNIX mock mpv IPC server for live fresh=True testing."""

    def __init__(self, sock_path: Path, props: dict[str, object]) -> None:
        self.sock_path = sock_path
        self.props = dict(props)
        self.connection_count = 0
        self.received_commands: list[list[object]] = []
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        if sock_path.exists():
            sock_path.unlink()
        self._sock.bind(str(sock_path))
        self._sock.listen(4)
        self._sock.settimeout(0.05)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            self.connection_count += 1
            with conn:
                conn.settimeout(0.2)
                buf = b""
                while not self._stop.is_set():
                    try:
                        chunk = conn.recv(65536)
                    except (TimeoutError, OSError):
                        break
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        if not line.strip():
                            continue
                        req = json.loads(line.decode("utf-8"))
                        cmd = list(req.get("command") or [])
                        rid = req.get("request_id")
                        self.received_commands.append(cmd)
                        resp: dict[str, object] = {"error": "success"}
                        if rid is not None:
                            resp["request_id"] = rid
                        if cmd and cmd[0] == "get_property" and len(cmd) >= 2:
                            prop = str(cmd[1])
                            if prop in self.props:
                                resp["data"] = self.props[prop]
                            else:
                                resp["error"] = "property unavailable"
                        conn.sendall(json.dumps(resp).encode("utf-8") + b"\n")

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)
        try:
            if self.sock_path.exists():
                self.sock_path.unlink()
        except OSError:
            pass


# --- 1. Protected mpv structural flags & unified option policy --------------


def test_protected_structural_flags_survive_operator_mpv_args_across_backends(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    log_path = str(tmp_path / "mpv.log")
    evil_ipc = str(tmp_path / "evil.sock")
    real_ipc = str(tmp_path / "real.sock")
    monkeypatch.setenv("MPV_LOG_FILE", log_path)
    monkeypatch.setattr(player, "IPC_PATH", real_ipc, raising=False)
    monkeypatch.setattr(player.state, "get_settings", lambda: {"volume": 80})
    monkeypatch.setattr(player, "_effective_audio_device", lambda settings=None: "")
    monkeypatch.setattr(player, "_x11_mode_active", lambda selected_mode=None: False)
    monkeypatch.setattr(player, "_x11_overlay_enabled", lambda: False)
    monkeypatch.setattr(player, "_provider_hint_for_stream", lambda *_a, **_k: "generic")
    monkeypatch.setattr(player, "_should_force_ytdl_off", lambda *_a, **_k: False)
    monkeypatch.setattr(player, "_effective_ytdl_format", lambda *_a, **_k: "")

    hostile_args = (
        f"--input-ipc-server={evil_ipc} --input-ipc-server {evil_ipc} --no-input-ipc-server "
        "--wid=999 --wid 999 --idle=no --no-idle --terminal=yes --input-terminal=yes "
        "--hwdec=vaapi --rtsp-transport=udp --volume=42 --osd-level=1 --load-scripts=yes"
    )
    monkeypatch.setenv("MPV_ARGS", hostile_args)
    monkeypatch.setenv("RELAYTV_QT_SHELL_MPV_ARGS", hostile_args)

    # 1. player._build_mpv_args
    p_args = player._build_mpv_args("rtsp://192.168.1.50:554/cam1", None, "x11")
    assert f"--input-ipc-server={real_ipc}" in p_args
    assert f"--input-ipc-server={evil_ipc}" not in p_args
    assert "--no-input-ipc-server" not in p_args
    assert evil_ipc not in p_args
    assert "999" not in p_args
    assert "--wid=999" not in p_args
    assert "--terminal=yes" not in p_args
    assert "--input-terminal=yes" not in p_args
    # Tunable operator flags still override defaults.
    assert "--hwdec=vaapi" in p_args
    assert "--rtsp-transport=udp" in p_args
    assert "--volume=42" in p_args
    assert "--load-scripts=yes" in p_args

    # 2. qt_shell_engine.build_mpv_args and qt_shell_app._build_mpv_args
    qt_args = qt_shell_app._build_mpv_args(
        "rtsp://192.168.1.50:554/cam1",
        wid=12345,
        ipc_path=real_ipc,
        volume=80.0,
    )
    assert f"--input-ipc-server={real_ipc}" in qt_args
    assert f"--input-ipc-server={evil_ipc}" not in qt_args
    assert "--wid=12345" in qt_args
    assert "--wid=999" not in qt_args
    assert "999" not in qt_args
    assert "--idle=yes" in qt_args
    assert "--idle=no" not in qt_args
    assert "--no-idle" not in qt_args
    assert "--no-terminal" in qt_args
    assert "--terminal=yes" not in qt_args
    assert "--hwdec=vaapi" in qt_args
    assert "--rtsp-transport=udp" in qt_args
    assert "--volume=42" in qt_args
    assert "--osd-level=1" in qt_args
    assert "--load-scripts=yes" in qt_args

    # 3. Direct dedupe_mpv_args check
    deduped = qt_shell_engine.dedupe_mpv_args(
        ["mpv", "--wid=77", f"--input-ipc-server={real_ipc}", "--idle=yes", "--volume=80"],
        ["--wid", "999", "--input-ipc-server", evil_ipc, "--idle=no", "--volume=33"],
    )
    assert deduped == ["mpv", "--wid=77", f"--input-ipc-server={real_ipc}", "--idle=yes", "--volume=33"]

    # 4. LibMpvEngine.start drops both structural and libmpv display/vo overrides.
    lib_opts: list[tuple[str, str]] = []

    class _FakeLib:
        @staticmethod
        def mpv_create() -> int:
            return 101

        @staticmethod
        def mpv_initialize(_h: object) -> int:
            return 0

    engine = LibMpvEngine(debug=False, log_file=log_path)
    engine._lib = _FakeLib()
    monkeypatch.setattr(engine, "_bind_api", lambda: None)
    monkeypatch.setattr(engine, "_set_opt", lambda k, v: lib_opts.append((k, v)))
    monkeypatch.setattr(engine, "_set_opt_best_effort", lambda k, v: lib_opts.append((k, v)))

    engine.start(
        stream="",
        audio=None,
        start_pos=None,
        ipc_path=real_ipc,
        audio_device=None,
        sub_lang=None,
        volume=80.0,
        ytdl_enabled=False,
        ytdl_path=None,
        ytdl_format=None,
        ytdl_raw_options=None,
        user_agent=None,
        referrer=None,
        extra_args=[
            f"--input-ipc-server={evil_ipc}",
            "--wid",
            "999",
            "--idle=no",
            "--terminal=yes",
            "--vo=x11",
            "--gpu-context=drm",
            "--gpu-api=vulkan",
            "--hwdec=vaapi",
            "--load-scripts=yes",
        ],
    )
    assert ("vo", "libmpv") in lib_opts
    assert ("gpu-api", "opengl") in lib_opts
    assert ("input-ipc-server", real_ipc) in lib_opts
    assert ("input-ipc-server", evil_ipc) not in lib_opts
    assert ("wid", "999") not in lib_opts
    assert ("idle", "no") not in lib_opts
    assert ("terminal", "yes") not in lib_opts
    assert ("vo", "x11") not in lib_opts
    assert ("gpu-context", "drm") not in lib_opts
    assert ("gpu-api", "vulkan") not in lib_opts
    assert ("hwdec", "vaapi") in lib_opts
    assert ("load-scripts", "yes") in lib_opts


def test_mpv_options_lang_list_and_load_stream_property_updates_delegation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert mpv_options.format_mpv_lang_list("ja,en-US") == player._format_mpv_lang_list("ja,en-US")
    assert player._format_mpv_lang_list("de,fr") == "de,deu,ger,fr,fra,fre"

    updates, next_sub_off = mpv_options.compute_load_stream_property_updates(
        {
            "user_agent": "UA/1",
            "referrer": "https://ref.test/",
            "http_header_fields": ["X-Test: 1"],
            "ytdl_format": "best",
            "ytdl_raw_options": "force-ipv4=",
            "audio_lang": "ja,jpn",
            "sub_lang": "en,eng",
            "sub_off": False,
            "sub_visibility": True,
            "audio_device": "",
            "volume": 55,
            "mute": False,
        },
        sub_forced_off=True,
    )
    assert next_sub_off is False
    assert updates == [
        ("user-agent", "UA/1"),
        ("referrer", "https://ref.test/"),
        ("http-header-fields", ["X-Test: 1"]),
        ("ytdl-format", "best"),
        ("ytdl-raw-options", "force-ipv4="),
        ("alang", "ja,jpn"),
        ("sub-auto", "fuzzy"),
        ("slang", "en,eng"),
        ("sid", "auto"),
        ("sub-visibility", True),
        ("audio-device", "auto"),
        ("volume", 55.0),
        ("mute", False),
    ]

    # Verify classic IPC _load_stream_in_existing_mpv delegates property resets cleanly.
    ipc_sock = tmp_path / "classic.sock"
    ipc_sock.write_text("", encoding="utf-8")
    commands: list[list[object]] = []
    mpv_sets: list[tuple[str, object]] = []
    monkeypatch.setenv("RELAYTV_MPV_SEAMLESS_REPLACE", "1")
    monkeypatch.setattr(player, "IPC_PATH", str(ipc_sock), raising=False)
    monkeypatch.setattr(player, "MPV_PROC", SimpleNamespace(poll=lambda: None), raising=False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_runtime_accepts_mpv_commands", lambda: False)
    monkeypatch.setattr(player, "_ACTIVE_HTTP_HEADERS", {"User-Agent": "OldUA"}, raising=False)
    monkeypatch.setattr(
        player,
        "_ACTIVE_YTDL_OVERRIDES",
        {"ytdl-format": "95", "ytdl-raw-options": "old=1"},
        raising=False,
    )
    monkeypatch.setattr(
        player,
        "_ACTIVE_LANG_OVERRIDES",
        {"audio_lang": "ja", "sub_lang": "off"},
        raising=False,
    )
    monkeypatch.setattr(player, "_LAST_MPV_SUB_FORCED_OFF", True, raising=False)
    monkeypatch.setattr(player.state, "get_settings", lambda: {"audio_lang": "", "sub_lang": ""})
    monkeypatch.setattr(player, "_effective_ytdl_format", lambda *_a, **_k: "best")
    monkeypatch.setattr(player.youtube_stream, "proxy_url", lambda u: u)
    monkeypatch.setattr(
        player, "mpv_command", lambda cmd: commands.append(list(cmd)) or {"error": "success"}
    )
    monkeypatch.setattr(
        player, "mpv_set", lambda k, v: mpv_sets.append((k, v)) or True
    )

    assert player._load_stream_in_existing_mpv("https://cdn.example/next.mp4") is True
    assert ["set_property", "ytdl-format", "best"] in commands
    assert ["set_property", "ytdl-raw-options", ""] in commands
    assert ["set_property", "user-agent", ""] in commands
    assert ["set_property", "referrer", ""] in commands
    assert commands[-2:] == [
        ["loadfile", "https://cdn.example/next.mp4", "replace"],
        ["set_property", "pause", False],
    ]
    assert ("alang", "") in mpv_sets
    assert ("slang", "") in mpv_sets
    assert ("sub-auto", "exact") in mpv_sets
    assert ("sid", "auto") in mpv_sets
    assert player._LAST_MPV_SUB_FORCED_OFF is False


# --- 2. qt_shell_app headless importability & qt_shell_widgets extraction ----


@pytest.fixture
def dismiss_window(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    widgets = pytest.importorskip("PySide6.QtWidgets")
    app = widgets.QApplication.instance() or widgets.QApplication([])
    win = widgets.QMainWindow()
    win.setGeometry(100, 100, 640, 360)
    win.show()
    app.processEvents()
    try:
        yield app, win
    finally:
        win.close()
        win.deleteLater()
        app.processEvents()


def _until(app, done):
    deadline = time.monotonic() + 5
    while not done():
        assert time.monotonic() < deadline
        app.processEvents()
        time.sleep(0.002)


@pytest.mark.parametrize("tool,xwayland", [(False, False), (True, False), (True, True)])
def test_dismiss_widget_placement_and_focus(dismiss_window, tool, xwayland):
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QRegion
    from relaytv_app.qt_shell_widgets import _DismissButton

    app, win = dismiss_window
    button = _DismissButton(win, tool_window=tool, use_wayland_window_flags=xwayland,
                            url="", token_file="", eligible=lambda: True)
    assert button.isHidden()
    assert button.focusPolicy() == Qt.NoFocus
    assert button.cursor().shape() == Qt.PointingHandCursor
    assert button.isWindow() is tool
    if tool:
        flags = button.windowFlags()
        assert flags & Qt.WindowDoesNotAcceptFocus and flags & Qt.WindowStaysOnTopHint
        assert flags & Qt.FramelessWindowHint and button.windowType() == Qt.Tool
        assert bool(flags & Qt.X11BypassWindowManagerHint) is not xwayland
        assert button.testAttribute(Qt.WA_ShowWithoutActivating)
        assert button.testAttribute(Qt.WA_TranslucentBackground)
    else:
        assert button.parentWidget() is win
        assert not button.testAttribute(Qt.WA_NativeWindow)
    button.reveal()
    assert button.isVisible() and not button.hasFocus()
    if tool:
        assert button.mask() == QRegion(button.rect(), QRegion.Ellipse)
        button.setFixedSize(60, 60)
        assert button.mask() == QRegion(button.rect(), QRegion.Ellipse)
        button.hide()
        button.clearMask()
        button.reveal()
        assert button.mask() == QRegion(button.rect(), QRegion.Ellipse)
    else:
        assert button.mask().isEmpty()
    win.move(150, 160)
    win.resize(700, 400)
    button.sync_stack()
    rect = win.frameGeometry() if tool else win.rect()
    assert button.x() + button.width() == rect.right() + 1 - 20
    assert button.y() == rect.y() + 20
    win.showMinimized()
    button.sync_stack()
    assert button.isHidden()


def test_dismiss_tool_accepts_focus_transfer_on_press(dismiss_window, monkeypatch):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from unittest.mock import Mock
    from relaytv_app.qt_shell_widgets import _DismissButton

    app, win = dismiss_window
    button = _DismissButton(win, tool_window=True, use_wayland_window_flags=True,
                            url="http://127.0.0.1:8787/", token_file="", eligible=lambda: True)
    post = Mock()
    monkeypatch.setattr(button._net, "post", post)
    button.reveal()
    QTest.mousePress(button, Qt.LeftButton)
    monkeypatch.setattr(win, "isActiveWindow", lambda: False)
    monkeypatch.setattr(button, "isActiveWindow", lambda: True)
    button.sync_stack()
    QTest.mouseRelease(button, Qt.LeftButton)
    post.assert_called_once()
    assert button.isHidden()


@pytest.mark.parametrize("mode", ["visible", "autohide"])
def test_dismiss_motion_timeout_and_wayland_refresh(dismiss_window, monkeypatch, mode):
    from PySide6.QtCore import Qt, QTimer, QPoint
    from PySide6.QtGui import QCursor
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QWidget
    from relaytv_app.qt_shell_widgets import _CursorActivityFilter, _DismissButton, _ResizeFilter

    app, win = dismiss_window
    monkeypatch.setenv("RELAYTV_QT_CURSOR_MODE", mode)
    monkeypatch.setenv("RELAYTV_QT_CURSOR_AUTOHIDE_MS", "250")
    video, overlay, idle, toast = (QWidget(win) for _ in range(4))
    child = QWidget(overlay)
    child.setMouseTracking(True)
    child.show()
    overlay.show()
    button = _DismissButton(win, tool_window=False, use_wayland_window_flags=True,
                            url="", token_file="", eligible=lambda: True)
    app.setOverrideCursor(Qt.WaitCursor)
    state = qt_shell_app._setup_cursor_management(
        app=app, win=win, video_widget=video, overlay_win=None, overlay=None,
        native_idle_host=idle, native_toast_host=toast, headless_qpa=False,
        qpa_platform="wayland", is_wayland=True, layout_overlay=button.sync_stack,
        qt_ns=Qt, qapp_cls=app, qgui_cls=app, qcursor_cls=QCursor, qwidget_cls=QWidget,
        qtimer_cls=QTimer, resize_filter_cls=_ResizeFilter, cursor_filter_cls=_CursorActivityFilter,
        dismiss_button=button,
    )
    try:
        assert all(w.hasMouseTracking() for w in (win, video, idle, toast, button))
        state["hide_cursor"]("startup")
        expected = Qt.BlankCursor if mode == "autohide" else Qt.WaitCursor
        assert app.overrideCursor().shape() == expected and not button.isVisible()
        refresh = state["timers"][1]
        if refresh:
            assert refresh.isActive()
            refresh.timeout.emit()
        QTest.mouseMove(child, QPoint(11, 12))
        QTest.mouseMove(child, QPoint(13, 14))
        assert button.isVisible()
        if refresh:
            assert not refresh.isActive()
            refresh.timeout.emit()  # an already queued callback
        assert app.overrideCursor().shape() == Qt.WaitCursor
        assert button.cursor().shape() == Qt.PointingHandCursor
        assert button.isVisible()
        _until(app, button.isHidden)
        assert app.overrideCursor().shape() == expected
    finally:
        state["shutdown"]()
        assert app.overrideCursor().shape() == Qt.WaitCursor
        app.restoreOverrideCursor()


def test_dismiss_loopback_post_debounce_redirect_and_retry(dismiss_window, tmp_path):
    from PySide6.QtNetwork import QNetworkReply
    from relaytv_app.qt_shell_widgets import _DismissButton

    app, win = dismiss_window
    release = threading.Event()
    replacement = threading.Event()
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            received.append((self.path, self.headers.get("X-RelayTV-Dismiss-Token")))
            if len(received) == 1:
                release.wait(5)
                self.send_response(307)
                self.send_header("Location", "/unexpected")
            else:
                if len(received) == 4:
                    replacement.wait(5)
                self.send_response(500 if len(received) == 2 else 200)
            self.end_headers()

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        token = tmp_path / "token"
        path = "/x11/overlay/dismiss"
        button = _DismissButton(
            win, tool_window=False, use_wayland_window_flags=False, eligible=lambda: True,
            url=f"http://127.0.0.1:{server.server_port}{path}", token_file=str(token),
        )
        try:
            button.reveal()
            button.click()  # missing file must not fall back to an unauthenticated POST
            assert not button.isVisible() and not button._pending
            token.write_text("first")
            button.reveal()
            button.click()
            assert not button.isVisible()
            _until(app, lambda: bool(received))
            assert button._net.findChild(QNetworkReply).request().transferTimeout() == 4000
            button.reveal()
            assert not button.isVisible()
            button.click()
            release.set()
            _until(app, lambda: not button._pending)
            assert received == [(path, "first")]
            for value in ("second", "third"):
                token.write_text(value)
                button.reveal()
                assert button.isVisible()
                button.click()
                _until(app, lambda: not button._pending)
            assert received == [(path, "first"), (path, "second"), (path, "third")]
            button.reveal()
            assert not button.isVisible()
            button.rearm()
            button.reveal()
            assert button.isVisible()
            button.click()
            _until(app, lambda: len(received) == 4)
            button.rearm()
            button.reveal()
            assert not button.isVisible()
            replacement.set()
            _until(app, lambda: not button._pending)
            button.reveal()
            assert button.isVisible()
        finally:
            release.set()
            replacement.set()
            server.shutdown()
            thread.join(2)


def test_dismiss_watcher_follows_atomic_replacement(dismiss_window, tmp_path, monkeypatch):
    from PySide6.QtCore import QFileSystemWatcher
    from relaytv_app import state
    from relaytv_app.qt_shell_widgets import _DismissButton

    app, win = dismiss_window
    path = tmp_path / "settings.json"
    monkeypatch.setattr(state, "SETTINGS_STATE_FILE", str(path))
    display = qt_shell_app._DismissDisplay(drm_qt=True, stream="")
    button = display.button = _DismissButton(
        win, tool_window=False, use_wayland_window_flags=False, eligible=display.eligible,
        url="", token_file="",
    )
    watcher = QFileSystemWatcher(win)
    qt_shell_app._watch_display_settings(watcher, display.apply_settings)
    for enabled in (False, True, False, True):
        temp = tmp_path / "settings.tmp"
        temp.write_text(json.dumps({"schema_version": 1, "idle_dashboard_enabled": enabled}))
        temp.replace(path)
        _until(app, lambda: display.eligible() is enabled)
        if not enabled:
            assert button.isHidden()
        button.reveal()
        assert button.isVisible() is enabled


def test_qt_shell_app_imports_and_exits_cleanly_without_pyside6_and_main_is_compact() -> None:
    main_lines = inspect.getsourcelines(qt_shell_app.main)[0]
    assert len(main_lines) < 700, f"expected qt_shell_app.main < 700 lines, got {len(main_lines)}"

    widgets_path = Path(qt_shell_app.__file__).with_name("qt_shell_widgets.py")
    assert widgets_path.exists()
    widgets_src = widgets_path.read_text(encoding="utf-8")
    assert "os.getenv" not in widgets_src
    tree = ast.parse(widgets_src)
    imported_modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module)
    assert all("QtWebEngine" not in mod for mod in imported_modules), imported_modules
    top_classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
    assert {
        "_DismissButton",
        "_PlaybackControlsBar",
        "_NativeToastLayer",
        "_NativeIdleLayer",
        "_LibMpvFrameBridge",
        "_LibMpvVideoWidget",
        "_ResizeFilter",
    } <= set(top_classes)
    filter_tree = ast.parse(widgets_path.with_name("qt_cursor_filter.py").read_text())
    top_classes.update({node.name: node for node in filter_tree.body if isinstance(node, ast.ClassDef)})

    # Exercise extracted event filters via AST + lightweight Qt stubs.
    resize_calls: list[str] = []
    hide_calls: list[str] = []
    show_calls: list[str] = []
    ns = {
        "Callable": object,
        "QObject": type("_FakeQObject", (), {"__init__": lambda self, parent=None: None}),
        "QEvent": SimpleNamespace(
            Resize=14,
            Move=13, Show=17, Hide=18, WindowStateChange=105,
            WindowActivate=24, WindowDeactivate=25, ScreenChangeInternal=216,
            MouseMove=5,
            MouseButtonPress=2,
            MouseButtonRelease=3,
            Wheel=31,
            FocusIn=8,
        ),
    }
    mod = ast.Module(
        body=[top_classes["_ResizeFilter"], top_classes["_CursorActivityFilter"]],
        type_ignores=[],
    )
    exec(compile(mod, "<qt_filters>", "exec"), ns)

    resize_filter = ns["_ResizeFilter"](lambda: resize_calls.append("resized"))
    assert resize_filter.eventFilter(None, SimpleNamespace(type=lambda: 14)) is False
    assert resize_filter.eventFilter(None, SimpleNamespace(type=lambda: 8)) is False
    for code in (13, 17, 18, 105, 24, 25, 216):
        resize_filter.eventFilter(None, SimpleNamespace(type=lambda: code))
    assert resize_calls == ["resized"] * 8

    autohide_filter = ns["_CursorActivityFilter"](
        persistent_hidden=False,
        on_hide=hide_calls.append,
        on_show=show_calls.append,
    )
    assert (
        autohide_filter.eventFilter(
            None, SimpleNamespace(type=lambda: 5, spontaneous=lambda: False)
        )
        is False
    )
    assert (
        autohide_filter.eventFilter(
            None, SimpleNamespace(type=lambda: 5, spontaneous=lambda: True)
        )
        is False
    )
    assert show_calls == ["event:5"]
    assert hide_calls == []

    # Real subprocess check with PySide6 completely blocked.
    repo_root = Path(__file__).resolve().parent.parent
    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo_root / "app")
    env["RELAYTV_QT_OVERLAY_ENABLED"] = "1"
    env["RELAYTV_QT_OVERLAY_SOFTWARE"] = "1"
    env.pop("QTWEBENGINE_CHROMIUM_FLAGS", None)
    code = (
        "import json, os, sys; "
        "sys.modules['PySide6'] = None; "
        "from relaytv_app import qt_shell_app; "
        "rc = qt_shell_app.main([]); "
        "print(json.dumps({'rc': rc, 'flags': os.environ.get('QTWEBENGINE_CHROMIUM_FLAGS', '')}))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    assert result["rc"] == 2
    assert "--disable-gpu" in result["flags"]


# --- 3. mpv_get_many(..., fresh=True) live IPC on LibMpvEngine --------------


def test_mpv_get_many_fresh_queries_live_ipc_on_initialized_libmpv_engine(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sock_path = tmp_path / "mpv.sock"
    srv = _UnixMpvIpcServer(sock_path, {"time-pos": 58.25, "pause": True})
    try:
        monkeypatch.setattr(player, "IPC_PATH", str(sock_path), raising=False)
        monkeypatch.setattr(player, "_MPV_PROP_CACHE", {}, raising=False)
        monkeypatch.setattr(player, "_MPV_PROP_CACHE_TS", 0.0, raising=False)
        stale_snap = {
            "alive": True,
            "mpv_runtime_initialized": True,
            "mpv_runtime_sample_detail": "",
            "mpv_runtime_time_pos": 10.0,
            "mpv_runtime_paused": False,
        }
        monkeypatch.setattr(player, "_qt_shell_runtime_read", lambda: (dict(stale_snap), 0.01, "ok"))

        # fresh=False uses host snapshot without touching IPC socket.
        cached = player.mpv_get_many(["time-pos", "pause"], fresh=False)
        assert cached == {"time-pos": 10.0, "pause": False}
        assert srv.connection_count == 0

        # fresh=True on initialized LibMpvEngine hits live IPC socket instead of stale 300ms JSON.
        fresh = player.mpv_get_many(["time-pos", "pause"], fresh=True)
        assert fresh == {"time-pos": 58.25, "pause": True}
        assert srv.connection_count == 1
        assert ["get_property", "time-pos"] in srv.received_commands
        assert ["get_property", "pause"] in srv.received_commands
        with player._MPV_PROP_CACHE_LOCK:
            assert player._MPV_PROP_CACHE["time-pos"] == 58.25
            assert player._MPV_PROP_CACHE["pause"] is True

        # Mock-only fallback: when IPC_PATH does not exist, fresh=True falls back gracefully to host.
        monkeypatch.setattr(player, "IPC_PATH", str(tmp_path / "missing.sock"), raising=False)
        fallback = player.mpv_get_many(["time-pos", "pause"], fresh=True)
        assert fallback == {"time-pos": 10.0, "pause": False}
    finally:
        srv.close()


# --- 4. Read-only youtube_stream.peek_proxy_url in telemetry matching -------


def test_telemetry_matches_active_playback_path_uses_readonly_peek_proxy_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [100.0]
    monkeypatch.setattr(youtube_stream, "_SOURCES", OrderedDict())
    monkeypatch.setattr(youtube_stream.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(youtube_stream.config, "server_port", lambda: 8787)

    proxied_a = youtube_stream.proxy_url(SOURCE_AUDIO)
    proxied_v = youtube_stream.proxy_url(SOURCE_VIDEO)
    assert proxied_a and proxied_v
    assert youtube_stream.peek_proxy_url(SOURCE_AUDIO) == proxied_a
    assert youtube_stream.peek_proxy_url(SOURCE_OTHER) is None

    order_before = list(youtube_stream._SOURCES.keys())
    expiry_before = {tok: src.expires_at for tok, src in youtube_stream._SOURCES.items()}

    # Advance clock (still valid) and verify telemetry match mutates neither LRU nor expiry.
    now[0] = 250.0
    assert (
        player._telemetry_matches_active_playback_path(
            proxied_a,
            {"stream": SOURCE_AUDIO},
        )
        is True
    )
    assert list(youtube_stream._SOURCES.keys()) == order_before
    assert {tok: src.expires_at for tok, src in youtube_stream._SOURCES.items()} == expiry_before

    # Unregistered googlevideo URL must NOT mint a new token during telemetry check.
    assert (
        player._telemetry_matches_active_playback_path(
            "http://127.0.0.1:8787/youtube-stream/nonexistent-token",
            {"stream": SOURCE_OTHER},
        )
        is False
    )
    assert list(youtube_stream._SOURCES.keys()) == order_before
    assert len(youtube_stream._SOURCES) == 2

    # Expired source returns None from peek_proxy_url without mutating _SOURCES.
    now[0] = 100.0 + youtube_stream.SOURCE_TTL
    assert youtube_stream.peek_proxy_url(SOURCE_AUDIO) is None
    assert list(youtube_stream._SOURCES.keys()) == order_before


# --- 5. Cold-start base-wins precedence, __main__ single-import, stubbed PySide6 ---


def test_player_build_mpv_args_preserves_base_wins_cold_start_precedence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    log_path = str(tmp_path / "mpv.log")
    real_ipc = str(tmp_path / "real.sock")
    evil_ipc = str(tmp_path / "evil.sock")
    monkeypatch.setenv("MPV_LOG_FILE", log_path)
    monkeypatch.setattr(player, "IPC_PATH", real_ipc, raising=False)
    monkeypatch.setattr(player.state, "get_settings", lambda: {"volume": 80, "audio_lang": "ja", "sub_lang": "en"})
    monkeypatch.setattr(player, "_effective_audio_device", lambda settings=None: "")
    monkeypatch.setattr(player, "_x11_mode_active", lambda selected_mode=None: False)
    monkeypatch.setattr(player, "_x11_overlay_enabled", lambda: False)
    monkeypatch.setattr(player, "_provider_hint_for_stream", lambda *_a, **_k: "generic")
    monkeypatch.setattr(player, "_should_force_ytdl_off", lambda *_a, **_k: False)
    monkeypatch.setattr(player, "_effective_ytdl_format", lambda *_a, **_k: "default_fmt")
    monkeypatch.setattr(player, "normalize_drm_connector", lambda v: "")
    monkeypatch.setattr(player, "normalize_drm_mode", lambda v: "")

    monkeypatch.setenv(
        "MPV_ARGS",
        (
            f"--input-ipc-server={evil_ipc} --wid=999 --idle=no --terminal=yes "
            "--user-agent=GlobalUA --referrer=https://global.invalid/ "
            "--ytdl-format=worst --alang=de --slang=fr --vo=x11 --gpu-context=x11 "
            "--hwdec=vaapi --rtsp-transport=udp --profile=p1 --profile=p2"
        ),
    )

    args = player._build_mpv_args(
        "https://cdn.example/video.mp4",
        None,
        mode="drm",
        http_headers={
            "User-Agent": "ItemUA/2",
            "Referer": "https://item.example/",
        },
        ytdl_format_override="bestvideo+bestaudio",
    )

    assert f"--input-ipc-server={real_ipc}" in args
    assert f"--input-ipc-server={evil_ipc}" not in args
    assert "--wid=999" not in args
    assert "--idle=no" not in args
    assert "--terminal=yes" not in args

    # Base per-item, settings, and DRM flags win over conflicting global MPV_ARGS.
    assert "--user-agent=ItemUA/2" in args
    assert "--user-agent=GlobalUA" not in args
    assert "--referrer=https://item.example/" in args
    assert "--referrer=https://global.invalid/" not in args
    assert "--ytdl-format=bestvideo+bestaudio" in args
    assert "--ytdl-format=worst" not in args
    assert "--alang=ja,jpn" in args
    assert "--alang=de" not in args
    assert "--slang=en,eng" in args
    assert "--slang=fr" not in args
    assert "--vo=gpu" in args
    assert "--vo=x11" not in args
    assert "--gpu-context=drm" in args
    assert "--gpu-context=x11" not in args

    # Operator --hwdec / --rtsp-transport pass through when app defers to MPV_ARGS, and
    # --profile stays repeatable across both backends.
    assert "--hwdec=vaapi" in args
    assert "--rtsp-transport=udp" in args
    assert "--profile=p1" in args and "--profile=p2" in args

    # sub_lang="off" preserves base --sid=no over MPV_ARGS --sid=1.
    monkeypatch.setattr(player.state, "get_settings", lambda: {"volume": 80, "sub_lang": "off"})
    monkeypatch.setenv("MPV_ARGS", "--sid=1 --script-opts=a=1 --script-opts=b=2")
    off_args = player._build_mpv_args("https://cdn.example/video.mp4", None, mode="x11")
    assert "--sid=no" in off_args
    assert "--sid=1" not in off_args
    assert "--script-opts=a=1" in off_args and "--script-opts=b=2" in off_args

    # qt_shell_engine.dedupe_mpv_args also keeps --profile repeatable rather than singleton.
    qt_deduped = qt_shell_engine.dedupe_mpv_args(
        ["mpv", "--profile=fast"],
        ["--profile=custom"],
    )
    assert qt_deduped == ["mpv", "--profile=fast", "--profile=custom"]


def test_qt_shell_app_main_module_registers_single_instance_for_widgets_import() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo_root / "app")
    env["RELAYTV_QT_OVERLAY_ENABLED"] = "0"
    env["RELAYTV_QT_LIBMPV"] = "0"
    env["QT_QPA_PLATFORM"] = "offscreen"

    script = r"""
import json, runpy, sys
from types import ModuleType

class _StopAfterWidgetsImport(RuntimeError):
    pass

captured = {}

def _make_stub_mod(name):
    m = ModuleType(name)
    return m

class _DummyObj:
    def __init__(self, *a, **k):
        pass

class _SignalDesc:
    def __get__(self, inst, owner=None):
        if inst is None:
            return self
        return SimpleSignal()

class SimpleSignal:
    def connect(self, *_a, **_k):
        pass
    def emit(self, *_a, **_k):
        pass

class _DummyQt:
    LeftToRight = 0
    RightToLeft = 1
    AlignTop = 1
    AlignBottom = 2
    AlignLeft = 4
    AlignRight = 8
    AlignHCenter = 16
    AlignVCenter = 32
    WA_TranslucentBackground = 1
    WA_TransparentForMouseEvents = 2
    WA_NativeWindow = 3
    WA_AlwaysStackOnTop = 4
    QueuedConnection = 2
    BlankCursor = 10
    transparent = 0
    FramelessWindowHint = 1

class _StubQApp:
    def __init__(self, *_a, **_k):
        captured["same_main"] = sys.modules.get("relaytv_app.qt_shell_app") is sys.modules.get("__main__")
        captured["same_player"] = (
            sys.modules["relaytv_app.qt_shell_widgets"]._QtLibMpvPlayer
            is sys.modules["__main__"]._QtLibMpvPlayer
        )
        captured["widgets_loaded"] = "relaytv_app.qt_shell_widgets" in sys.modules
        raise _StopAfterWidgetsImport()

qt_root = _make_stub_mod("PySide6")
qt_core = _make_stub_mod("PySide6.QtCore")
qt_core.QEvent = type("QEvent", (), {"Resize": 14, "MouseMove": 5, "MouseButtonPress": 2, "MouseButtonRelease": 3, "Wheel": 31})
qt_core.QObject = _DummyObj
qt_core.QProcess = _DummyObj
qt_core.QSocketNotifier = _DummyObj
qt_core.QTimer = _DummyObj
qt_core.QFileSystemWatcher = _DummyObj
qt_core.Qt = _DummyQt
qt_core.QUrl = _DummyObj
qt_core.Signal = lambda *_a, **_k: _SignalDesc()

qt_gui = _make_stub_mod("PySide6.QtGui")
qt_gui.QCursor = _DummyObj
qt_gui.QGuiApplication = _DummyObj
qt_gui.QOpenGLContext = _DummyObj
qt_gui.QColor = qt_gui.QPainterPath = _DummyObj
qt_gui.QPainter = _DummyObj
qt_gui.QPixmap = _DummyObj
qt_gui.QRegion = _DummyObj

qt_net = _make_stub_mod("PySide6.QtNetwork")
qt_net.QNetworkAccessManager = _DummyObj
qt_net.QNetworkProxy = _DummyObj
qt_net.QNetworkRequest = _DummyObj

qt_gl = _make_stub_mod("PySide6.QtOpenGLWidgets")
qt_gl.QOpenGLWidget = _DummyObj

qt_widgets = _make_stub_mod("PySide6.QtWidgets")
qt_widgets.QApplication = _StubQApp
qt_widgets.QMainWindow = _DummyObj
qt_widgets.QWidget = _DummyObj
qt_widgets.QPushButton = _DummyObj
qt_widgets.QScrollArea = qt_widgets.QSlider = _DummyObj
qt_widgets.QFrame = _DummyObj
qt_widgets.QLabel = _DummyObj
qt_widgets.QHBoxLayout = _DummyObj
qt_widgets.QVBoxLayout = _DummyObj
qt_widgets.QSizePolicy = _DummyObj

sys.modules["PySide6"] = qt_root
sys.modules["PySide6.QtCore"] = qt_core
sys.modules["PySide6.QtGui"] = qt_gui
sys.modules["PySide6.QtNetwork"] = qt_net
sys.modules["PySide6.QtOpenGLWidgets"] = qt_gl
sys.modules["PySide6.QtWidgets"] = qt_widgets

sys.argv = ["relaytv_app.qt_shell_app", "--window-title", "SingleInstanceTest"]
try:
    runpy.run_module("relaytv_app.qt_shell_app", run_name="__main__", alter_sys=True)
except _StopAfterWidgetsImport:
    pass

print(json.dumps(captured))
"""
    # Keep the module name out of /proc/<pid>/cmdline. Concurrent player
    # cleanup would otherwise identify this import probe as an orphaned shell.
    proc = subprocess.run(
        [sys.executable, "-"],
        input=script,
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data == {"same_main": True, "same_player": True, "widgets_loaded": True}


def test_qt_shell_widgets_imports_and_instantiates_with_stubbed_pyside6(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _SignalInst:
        def __init__(self) -> None:
            self._slots: list[object] = []

        def connect(self, slot, *_a, **_k) -> None:
            self._slots.append(slot)

        def emit(self, *args, **kwargs) -> None:
            for slot in list(self._slots):
                slot(*args, **kwargs)

    class _SignalDesc:
        def __init__(self) -> None:
            self._attr = f"_sig_{id(self)}"

        def __get__(self, inst, _owner=None):
            if inst is None:
                return self
            sig = inst.__dict__.get(self._attr)
            if sig is None:
                sig = _SignalInst()
                inst.__dict__[self._attr] = sig
            return sig

    class _StubQObject:
        def __init__(self, parent=None) -> None:
            self._parent = parent

    class _StubQWidget(_StubQObject):
        def __init__(self, parent=None) -> None:
            super().__init__(parent)
            self._object_name = ""
            self._updates = 0

        def setObjectName(self, name: str) -> None:
            self._object_name = name

        def setStyleSheet(self, _style: str) -> None:
            pass

        def setAttribute(self, *_a) -> None:
            pass

        def setLayoutDirection(self, *_a) -> None:
            pass

        def update(self) -> None:
            self._updates += 1

        def closeEvent(self, _ev) -> None:
            pass

    class _StubQTimer(_StubQObject):
        def __init__(self, parent=None) -> None:
            super().__init__(parent)
            self.timeout = _SignalInst()
            self.interval = 0
            self.started = False

        def setInterval(self, ms: int) -> None:
            self.interval = ms

        def start(self) -> None:
            self.started = True

        def stop(self) -> None:
            self.started = False

    qt_root = ModuleType("PySide6")
    qt_core = ModuleType("PySide6.QtCore")
    qt_core.QEvent = SimpleNamespace(
        Resize=14,
        Move=13, Show=17, Hide=18, WindowStateChange=105,
        WindowActivate=24, WindowDeactivate=25, ScreenChangeInternal=216,
        MouseMove=5,
        MouseButtonPress=2,
        MouseButtonRelease=3,
        Wheel=31,
    )
    qt_core.QObject = _StubQObject
    qt_core.QTimer = _StubQTimer
    qt_core.Qt = SimpleNamespace(QueuedConnection=2)
    qt_core.QUrl = object
    qt_core.Signal = lambda *_a, **_k: _SignalDesc()

    qt_gui = ModuleType("PySide6.QtGui")
    qt_gui.QGuiApplication = SimpleNamespace(platformName=lambda: "xcb")
    qt_gui.QOpenGLContext = type("QOpenGLContext", (), {"currentContext": staticmethod(lambda: None)})
    qt_gui.QColor = qt_gui.QPainterPath = object
    qt_gui.QPainter = object
    qt_gui.QPixmap = object
    qt_gui.QRegion = object

    qt_net = ModuleType("PySide6.QtNetwork")
    qt_net.QNetworkAccessManager = _StubQObject
    qt_net.QNetworkProxy = _StubQObject
    qt_net.QNetworkRequest = object

    qt_gl = ModuleType("PySide6.QtOpenGLWidgets")
    qt_gl.QOpenGLWidget = _StubQWidget

    qt_widgets = ModuleType("PySide6.QtWidgets")
    qt_widgets.QSlider = qt_widgets.QScrollArea = _StubQWidget
    qt_widgets.QFrame = _StubQWidget
    qt_widgets.QHBoxLayout = _StubQObject
    qt_widgets.QLabel = _StubQWidget
    qt_widgets.QSizePolicy = SimpleNamespace()
    qt_widgets.QVBoxLayout = _StubQObject
    qt_widgets.QWidget = _StubQWidget
    qt_widgets.QPushButton = _StubQWidget

    monkeypatch.setitem(sys.modules, "PySide6", qt_root)
    monkeypatch.setitem(sys.modules, "PySide6.QtCore", qt_core)
    monkeypatch.setitem(sys.modules, "PySide6.QtGui", qt_gui)
    monkeypatch.setitem(sys.modules, "PySide6.QtNetwork", qt_net)
    monkeypatch.setitem(sys.modules, "PySide6.QtOpenGLWidgets", qt_gl)
    monkeypatch.setitem(sys.modules, "PySide6.QtWidgets", qt_widgets)
    monkeypatch.delitem(sys.modules, "relaytv_app.qt_cursor_filter", raising=False)

    try:
        sys.modules.pop("relaytv_app.qt_shell_widgets", None)
        if hasattr(relaytv_app, "qt_shell_widgets"):
            delattr(relaytv_app, "qt_shell_widgets")

        widgets = importlib.import_module("relaytv_app.qt_shell_widgets")

        for cls_name in (
            "_NativeToastLayer",
            "NativeToastLayer",
            "_NativeIdleLayer",
            "NativeIdleLayer",
            "_LibMpvFrameBridge",
            "LibMpvFrameBridge",
            "_LibMpvVideoWidget",
            "LibMpvVideoWidget",
            "_ResizeFilter",
            "ResizeFilter",
            "_CursorActivityFilter",
            "CursorActivityFilter",
        ):
            assert hasattr(widgets, cls_name)

        resized: list[str] = []
        rfilter = widgets.ResizeFilter(lambda: resized.append("r"))
        assert rfilter.eventFilter(None, SimpleNamespace(type=lambda: 14)) is False
        assert resized == ["r"]

        shown: list[str] = []
        cfilter = widgets.CursorActivityFilter(
            persistent_hidden=False,
            on_hide=lambda _s: None,
            on_show=shown.append,
        )
        assert cfilter.eventFilter(None, SimpleNamespace(type=lambda: 5, spontaneous=lambda: True)) is False
        assert shown == ["event:5"]

        bridge = widgets.LibMpvFrameBridge()
        called: list[str] = []
        bridge.frame_ready.connect(lambda: called.append("frame"))
        bridge.frame_ready.emit()
        assert called == ["frame"]

        video = widgets.LibMpvVideoWidget(None, SimpleNamespace())
        video._notify_mpv_frame_ready()
        assert video._updates == 1
        assert video._frame_scheduled is False
    finally:
        sys.modules.pop("relaytv_app.qt_shell_widgets", None)
        sys.modules.pop("relaytv_app.qt_cursor_filter", None)
        if hasattr(relaytv_app, "qt_shell_widgets"):
            delattr(relaytv_app, "qt_shell_widgets")
