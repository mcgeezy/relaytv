# SPDX-License-Identifier: GPL-3.0-only
"""Run in an isolated Xvfb process: WebEngine must start before QApplication."""

import ctypes
from http.server import BaseHTTPRequestHandler, HTTPServer
import sys
import threading
import time

from PySide6.QtCore import Qt, QTimer, QUrl, qVersion
from PySide6.QtGui import QCursor
from PySide6.QtOpenGLWidgets import QOpenGLWidget
from PySide6.QtTest import QTest
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QApplication, QMainWindow, QWidget

from relaytv_app.qt_shell_app import (
    _configure_web_overlay,
    _make_overlay_stack,
    _setup_cursor_management,
    _DismissDisplay,
)
from relaytv_app.qt_shell_widgets import (
    _CursorActivityFilter,
    _DismissButton,
    _PlaybackControlsBar,
    _ResizeFilter,
    _TrackRow,
)


class _BlueGL(QOpenGLWidget):
    def paintGL(self):  # noqa: N802
        from PySide6.QtGui import QOpenGLContext

        ctx = QOpenGLContext.currentContext()
        if ctx is not None:
            f = ctx.functions()
            f.glClearColor(0x10 / 255.0, 0x20 / 255.0, 0x60 / 255.0, 1.0)
            f.glClear(0x00004000)


blue = "#102060"


class _OverlayHandler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        # Match x11_overlay.html: transparent body so QtWebEngine keeps its
        # alpha RHI layer (WA_AlwaysStackOnTop), with an opaque child layer
        # representing the idle dashboard iframe.
        inner = (
            ""
            if self.path.startswith("/playing")
            else f'<div style="position:fixed;inset:0;background:{blue}"></div>'
        )
        self.wfile.write(f'<body style="margin:0;background:transparent">{inner}</body>'.encode())

    def log_message(self, *_args):
        pass


server = HTTPServer(("127.0.0.1", 0), _OverlayHandler)
port = server.server_address[1]
threading.Thread(target=server.serve_forever, daemon=True).start()

tool = "--tool" in sys.argv
app = QApplication(["dismiss-pixels"])
win = QMainWindow()
video = _BlueGL(win)
win.setCentralWidget(video)
overlay = QWebEngineView(video)
_configure_web_overlay(overlay, qt_ns=Qt, child=True, use_libmpv=True, is_wayland=False)
assert overlay.testAttribute(Qt.WA_AlwaysStackOnTop)
display = _DismissDisplay(drm_qt=False, stream="movie")
button = display.button = _DismissButton(
    win,
    tool_window=tool,
    use_wayland_window_flags=False,
    url="",
    token_file="",
    eligible=lambda: True,
    gl_overlay=not tool,
)
bar = display.controls = _PlaybackControlsBar(
    win,
    tool_window=tool,
    use_wayland_window_flags=False,
    snapshot_url="",
    action_url="",
    token_file="",
    eligible=lambda: display.video,
)
display.sample(
    {
        "mpv_runtime_path": "movie",
        "mpv_runtime_stream_loaded": True,
        "mpv_runtime_playback_started": True,
        "mpv_runtime_time_pos": 30,
        "mpv_runtime_duration": 120,
        "mpv_runtime_track_list": [{"type": "video", "selected": True}],
    }
)
commands = []


def request(callback, *, body=None, discover=False):
    if body:
        commands.append(body)
    else:
        callback(
            200,
            {
                "ok": True,
                "playback_generation": "a",
                "playing": True,
                "has_video": True,
                "seekable": True,
                "can_skip_relative": True,
                "has_next": True,
                "audio_count": 15,
                "subtitle_count": 1,
                "audio_tracks": [
                    {"id": i, "label": f"English {i}", "selected": i == 0} for i in range(15)
                ],
            },
        )
    return True


bar.client.request = request
layout, nudge = _make_overlay_stack(
    win=win,
    video_widget=video,
    overlay=overlay,
    overlay_win=None,
    overlay_parent_is_main_window=False,
    native_idle_host=None,
    native_idle_toplevel=False,
    native_toast_host=None,
    native_toast_toplevel=False,
    dismiss=display,
)
win.setGeometry(win.screen().geometry())
win.showFullScreen()
assert QTest.qWaitForWindowExposed(win)
win.activateWindow()
assert QTest.qWaitForWindowActive(win)
layout()


def load_overlay(path):
    loaded = []

    def done(ok):
        loaded.append(ok)

    overlay.loadFinished.connect(done)
    overlay.setUrl(QUrl(f"http://127.0.0.1:{port}{path}"))
    deadline = time.monotonic() + 8
    while not loaded:
        QTest.qWait(50)
        assert time.monotonic() < deadline, path
    overlay.loadFinished.disconnect(done)
    assert loaded[-1]
    QTest.qWait(250)


# Real HTTP navigation triggers QtWebEngine's RHI QQuickWidget WA_AlwaysStackOnTop
# layer; verify the red × stays visible over the opaque idle dashboard across nudges
# and hide/re-show cycles.
load_overlay("/idle")
x, y = win.width() - 45, 45


def check(visible):
    deadline = time.monotonic() + 8
    while True:
        QTest.qWait(50)
        samples = {}
        for name, pixmap in (
            ("win.grab", win.grab()),
            ("screen", win.screen().grabWindow(0)),
        ):
            if tool and name == "win.grab":
                continue
            image = pixmap.toImage()
            # The center is the white glyph. Sample the red disc just beside it.
            samples[name] = [image.pixelColor(x + dx, y).name() for dx in (-50, 0, 15)]
        if all(
            bg == blue
            and fill == ("#dc2626" if visible else blue)
            and (center == "#ffffff" if visible else center == blue)
            for bg, center, fill in samples.values()
        ):
            print(qVersion(), visible, samples, flush=True)
            return
        assert time.monotonic() < deadline, (visible, samples)


check(False)
button.reveal()
assert button.isVisible() and button.isWindow() == tool
assert not overlay.testAttribute(Qt.WA_NativeWindow)
check(True)
button.lower()
nudge()
check(True)
button.hide()
check(False)
button.reveal()
check(True)
button.hide()
check(False)
# During active video playback the WebEngine overlay is transparent over video.
load_overlay("/playing")

state = _setup_cursor_management(
    app=app,
    win=win,
    video_widget=video,
    overlay=overlay,
    overlay_win=None,
    native_idle_host=None,
    native_toast_host=None,
    dismiss_button=button,
    controls=bar,
    headless_qpa=False,
    qpa_platform="xcb",
    is_wayland=False,
    layout_overlay=layout,
    qt_ns=Qt,
    qapp_cls=app,
    qgui_cls=app,
    qcursor_cls=QCursor,
    qwidget_cls=QWidget,
    qtimer_cls=QTimer,
    resize_filter_cls=_ResizeFilter,
    cursor_filter_cls=_CursorActivityFilter,
)
state["hide_cursor"]("startup")
QTest.qWait(100)
x11 = ctypes.CDLL("libX11.so.6")
x11.XOpenDisplay.restype = ctypes.c_void_p
connection = ctypes.c_void_p(x11.XOpenDisplay(None))
assert connection.value
xtest = ctypes.CDLL("libXtst.so.6")


def flush():
    x11.XSync(connection, 0)
    QTest.qWait(80)


def move(widget, fraction=0.5):
    point = widget.mapToGlobal(widget.rect().center())
    xtest.XTestFakeMotionEvent(
        connection, 0, point.x() + int(widget.width() * (fraction - 0.5)), point.y(), 0
    )
    flush()


def press(down, number=1):
    xtest.XTestFakeButtonEvent(connection, number, down, 0)
    flush()


def click(widget, number=1):
    move(widget)
    press(True, number)
    press(False, number)


def capture():
    return (win.screen().grabWindow(0) if tool else win.grab()).toImage()


def paint():
    QTest.qWait(80)
    image = capture()
    for x in (bar.x(), bar.geometry().right()):
        for y in (bar.y(), bar.geometry().bottom()):
            assert image.pixelColor(x, y).name() == blue
    corner = image.pixelColor(bar.x(), bar.y()).name()
    point = bar.slider.mapToGlobal(bar.slider.rect().center())
    fill = image.pixelColor(point.x() - bar.slider.width() // 3, point.y()).name()
    primary = bar.play.mapToGlobal(bar.play.rect().center())
    icon = image.pixelColor(primary.x() + 5, primary.y()).name()
    # Pause button has no separate blue pill behind it: its center gap matches the charcoal dock.
    pause_gap = image.pixelColor(primary.x(), primary.y())
    assert pause_gap.blue() < 60 and pause_gap.red() < 60, pause_gap.name()
    assert corner == blue and fill == "#38bdf8" and icon == "#ffffff", (corner, fill, icon)
    if bar.drawer_kind:
        row = bar.scroll.widget().findChildren(_TrackRow)[0]
        origin = row.mapToGlobal(row.rect().topLeft())
        assert row.fontMetrics().inFont("✓")
        # RelayTV cyan is reserved for playback progress; active track rows stay monochromatic white.
        assert any(
            image.pixelColor(origin.x() + dx, origin.y() + dy).lightness() > 210
            for dx in range(8, 100)
            for dy in range(5, 30)
        )
        assert not any(
            image.pixelColor(origin.x() + dx, origin.y() + dy).name() == "#38bdf8"
            for dx in range(8, 100)
            for dy in range(5, 30)
        )
    print(
        "tool" if tool else "child",
        "drawer" if bar.drawer_kind else "dock",
        "corner/fill/icon",
        corner,
        fill,
        icon,
        bar.geometry(),
        flush=True,
    )


move(win, 0.2)
assert bar.isVisible() and bar.isWindow() == tool and button.isVisible()
assert tool or (not bar.testAttribute(Qt.WA_NativeWindow) and bar.windowHandle() is None)
paint()
bar.lower()
nudge()
paint()
move(bar.audio)
assert bar.audio.underMouse() and bar.audio.cursor().shape() == Qt.PointingHandCursor
click(bar.audio)
assert bar.drawer_kind == "audio"
paint()
bar.lower()
button.lower()
nudge()
paint()
assert bar.geometry().bottom() == win.height() - 25
click(bar.scroll.viewport(), 5)
scroll = bar.scroll.verticalScrollBar().value()
assert scroll > 0 and not commands
move(win, 0.01)
press(True)
press(False)
assert not bar.drawer_kind
move(bar.slider, 0.2)
press(True)
move(bar.slider, 0.75)
assert bar.slider.isSliderDown() and not commands, (commands, bar.geometry(), QCursor.pos())
QTest.qWait(600)
assert bar.isVisible()
press(False)
assert len(commands) == 1 and commands[0]["action"] == "seek_abs"
assert 89 < commands[0]["sec"] < 92
print("XTest hover/click/scroll/outside/drag", scroll, commands, flush=True)
move(win, 0.25)
QTest.qWait(750)
assert bar.isHidden() and button.isHidden()
# Check actual expiry on a stationary pointer, including a parked drawer.
# The two renderer settings exercise one long timeout each.
move(win, 0.2)
if "--drawer-timeout" in sys.argv:
    click(bar.audio)
    assert bar.drawer_kind == "audio"
    timeout = 10000
else:
    move(bar.audio)
    timeout = 5000
assert state["timers"][0].interval() == timeout
QTest.qWait(900)
assert bar.isVisible()
QTest.qWait(timeout)
assert not bar.drawer_kind and bar.isHidden() and button.isHidden()
print("stationary expiry", timeout, flush=True)
state["shutdown"]()
x11.XCloseDisplay(connection)
win.close()
server.shutdown()
server.server_close()
