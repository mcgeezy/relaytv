# SPDX-License-Identifier: GPL-3.0-only
"""Run in an isolated Xvfb process: WebEngine must start before QApplication."""

import time

from PySide6.QtCore import Qt, qVersion
from PySide6.QtOpenGLWidgets import QOpenGLWidget
from PySide6.QtTest import QTest
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QApplication, QMainWindow

from relaytv_app.qt_shell_app import _configure_web_overlay, _make_overlay_stack
from relaytv_app.qt_shell_widgets import _DismissButton


app = QApplication(["dismiss-pixels"])
win = QMainWindow()
video = QOpenGLWidget(win)
win.setCentralWidget(video)
overlay = QWebEngineView(video)
_configure_web_overlay(overlay, qt_ns=Qt, child=True, use_libmpv=True, is_wayland=False)
assert overlay.testAttribute(Qt.WA_AlwaysStackOnTop)
button = _DismissButton(
    win, tool_window=False, use_wayland_window_flags=False,
    url="", token_file="", eligible=lambda: True,
)
layout, nudge = _make_overlay_stack(
    win=win, video_widget=video, overlay=overlay, overlay_win=None,
    overlay_parent_is_main_window=False, native_idle_host=None, native_idle_toplevel=False,
    native_toast_host=None, native_toast_toplevel=False, dismiss=button,
)
win.showFullScreen()
assert QTest.qWaitForWindowExposed(win)
layout()
blue = "#102060"
overlay.setHtml(f'<body style="background:{blue}"></body>')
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
            image = pixmap.toImage()
            # The center is the white glyph. Sample the red disc just beside it.
            samples[name] = [image.pixelColor(x + dx, y).name() for dx in (-50, 0, 15)]
        if all(
            bg == blue and fill == ("#dc2626" if visible else blue)
            and (center == "#ffffff" if visible else center == blue)
            for bg, center, fill in samples.values()
        ):
            print(qVersion(), visible, samples, flush=True)
            return
        assert time.monotonic() < deadline, (visible, samples)


check(False)
button.reveal()
assert button.isVisible() and not button.isWindow()
assert not overlay.testAttribute(Qt.WA_NativeWindow)
check(True)
button.lower()
nudge()
check(True)
button.hide()
check(False)
win.close()
