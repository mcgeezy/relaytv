# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the standalone Qt overlay against a second X11 client on Xvfb."""

import ctypes
import ctypes.util
import importlib.util
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

import pytest


def test_overlay_page_leaves_cursor_to_display_owner():
    from relaytv_app.routes import x11_overlay_page

    html = x11_overlay_page().body.decode()
    assert not re.search(r"cursor\s*:\s*none\s*!important", html, re.I)
    script = re.search(r"<script>(.*?)</script>", html, re.S)
    assert script
    if shutil.which("node"):
        subprocess.run(["node", "--check", "-"], input=script[1], text=True, check=True)


def test_desktop_overlay_passes_pointer_and_keyboard_input():
    if not all(shutil.which(name) for name in ("xvfb-run", "xauth", "xwininfo")):
        pytest.skip("requires Xvfb and X11 tools")
    if not ctypes.util.find_library("Xtst") or not importlib.util.find_spec("PySide6"):
        pytest.skip("requires XTest and PySide6")
    pytest.importorskip("tkinter")
    # Never simulate desktop input on the developer's display.
    subprocess.run(
        ["xvfb-run", "-a", sys.executable, __file__, "--isolated"],
        env={
            **os.environ,
            "QT_QPA_PLATFORM": "xcb",
            "XDG_SESSION_TYPE": "x11",
            "LC_ALL": "C.UTF-8",
        },
        check=True,
        timeout=20,
    )


@pytest.mark.parametrize("software_mode", [False, True])
@pytest.mark.parametrize("tool,scale", [(False, "1"), (True, "1"), (False, "1.5")])
def test_webengine_dismiss_pixels(software_mode, tool, scale):
    if not ctypes.util.find_library("Xtst"):
        pytest.skip("requires XTest")
    if not all(shutil.which(name) for name in ("xvfb-run", "Xvfb", "xauth")):
        pytest.skip("requires Xvfb")
    if not importlib.util.find_spec("PySide6") or not importlib.util.find_spec("PySide6.QtWebEngineWidgets"):
        pytest.skip("requires Qt WebEngine")
    screen = "1200x900x24" if scale == "1.5" else "800x600x24"
    flags = "--disable-gpu --disable-gpu-compositing --disable-gpu-rasterization --disable-zero-copy"
    subprocess.run(
        ["xvfb-run", "-a", "-s", f"-screen 0 {screen}", sys.executable,
         str(Path(__file__).with_name("qt_dismiss_pixels.py")), *(["--tool"] if tool else []),
         *(["--drawer-timeout"] if software_mode else [])],
        env={
            **os.environ, "QT_QPA_PLATFORM": "xcb", "QT_SCALE_FACTOR": scale,
            "RELAYTV_QT_CURSOR_MODE": "autohide", "RELAYTV_QT_CURSOR_AUTOHIDE_MS": "500",
            "LIBGL_ALWAYS_SOFTWARE": "1", "QTWEBENGINE_CHROMIUM_FLAGS": flags if software_mode else "",
        },
        check=True, timeout=40,
    )


def test_webengine_window_filter_sees_motion_and_survives_navigation():
    if not all(shutil.which(name) for name in ("xvfb-run", "xauth")):
        pytest.skip("requires Xvfb")
    if not ctypes.util.find_library("Xtst") or not importlib.util.find_spec("PySide6"):
        pytest.skip("requires XTest and PySide6")
    if not importlib.util.find_spec("PySide6.QtWebEngineWidgets"):
        pytest.skip("requires WebEngine")
    # A Python application filter can crash in Shiboken before eventFilter
    # ever runs. Use a real renderer and isolate both XTest and the Qt process.
    subprocess.run(
        ["xvfb-run", "-a", sys.executable, __file__, "--webengine"],
        env={**os.environ, "QT_QPA_PLATFORM": "xcb", "RELAYTV_QT_CURSOR_MODE": "autohide"},
        check=True,
        timeout=20,
    )


def _webengine_probe():
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtGui import QCursor
    from PySide6.QtTest import QTest
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from PySide6.QtWidgets import QApplication, QMainWindow, QWidget
    from relaytv_app.qt_shell_app import _setup_cursor_management
    from relaytv_app.qt_shell_widgets import (
        _CursorActivityFilter, _DismissButton, _NativeToastLayer, _ResizeFilter,
    )

    app = QApplication([])
    win = QMainWindow()
    win.setGeometry(0, 0, 800, 600)
    video = QWidget(win)
    win.setCentralWidget(video)
    view = QWebEngineView(video)
    view.resize(800, 600)
    button = _DismissButton(win, tool_window=False, use_wayland_window_flags=False,
                            url="", token_file="", eligible=lambda: True)
    toast = _NativeToastLayer(None, overlay_url="", on_raised=button.sync_stack)
    toast.setGeometry(300, 100, 400, 200)
    toast.hide()
    state = _setup_cursor_management(
        app=app, win=win, video_widget=video, overlay=view, overlay_win=None,
        native_idle_host=None, native_toast_host=toast, dismiss_button=button,
        headless_qpa=False, qpa_platform="xcb", is_wayland=False,
        layout_overlay=button.sync_stack, qt_ns=Qt, qapp_cls=app, qgui_cls=app,
        qcursor_cls=QCursor, qwidget_cls=QWidget, qtimer_cls=QTimer,
        resize_filter_cls=_ResizeFilter, cursor_filter_cls=_CursorActivityFilter,
    )
    state["hide_cursor"]("startup")
    win.show()
    loaded = []
    view.loadFinished.connect(loaded.append)
    view.setHtml("<html><body>Overlay</body></html>")
    deadline = time.monotonic() + 8
    while not loaded and time.monotonic() < deadline:
        QTest.qWait(10)
    assert loaded == [True] and view.hasMouseTracking()
    assert button.isHidden() and state["pointer_timer"] is None
    x11 = ctypes.CDLL("libX11.so.6")
    x11.XOpenDisplay.restype = ctypes.c_void_p
    display = ctypes.c_void_p(x11.XOpenDisplay(None))
    assert display.value
    ctypes.CDLL("libXtst.so.6").XTestFakeMotionEvent(display, 0, 100, 100, 0)
    x11.XSync(display, 0)
    QTest.qWait(100)
    assert button.isVisible() and app.overrideCursor() is None
    toast.show_toast({"text": "Test"})
    assert win.children()[-1] is button
    assert QTest.qWaitForWindowExposed(toast)
    state["hide_cursor"]("timer")
    assert button.isHidden()
    ctypes.CDLL("libXtst.so.6").XTestFakeMotionEvent(display, 0, 450, 150, 0)
    x11.XSync(display, 0)
    QTest.qWait(100)
    assert button.isVisible() and app.overrideCursor() is None
    state["shutdown"]()
    toast.close()
    win.close()


def _probe():
    import tkinter as tk

    root = tk.Tk()
    root.geometry("400x200+0+0")
    entry = tk.Entry(root)
    entry.pack(fill="both", expand=True)
    events = []
    entry.bind("<Button-1>", lambda _: events.append("click"))
    entry.bind("<Button-4>", lambda _: events.append("scroll"))
    entry.bind("<MouseWheel>", lambda _: events.append("scroll"))  # Tk 9
    root.update()
    entry.focus_force()
    root.update()
    overlay = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "from relaytv_app.overlay_app import _run_qt_overlay; "
            "raise SystemExit(_run_qt_overlay('about:blank', click_through=True))",
        ]
    )
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            assert overlay.poll() is None
            window = subprocess.run(
                ["xwininfo", "-name", "RelayTV Overlay"],
                capture_output=True,
                text=True,
            )
            size = f"{root.winfo_screenwidth()}x{root.winfo_screenheight()}+0+0"
            if "IsViewable" in window.stdout and size in window.stdout:
                break
            time.sleep(0.05)
        else:
            pytest.fail("overlay did not cover the test window")

        x11 = ctypes.CDLL("libX11.so.6")
        xtest = ctypes.CDLL("libXtst.so.6")
        x11.XOpenDisplay.restype = ctypes.c_void_p
        display = ctypes.c_void_p(x11.XOpenDisplay(None))
        assert display.value
        xtest.XTestFakeMotionEvent(display, 0, 50, 50, 0)
        for pressed in (1, 0):
            xtest.XTestFakeKeyEvent(display, 38, pressed, 0)  # 'a' on Xvfb
        for button in (1, 4):
            for pressed in (1, 0):
                xtest.XTestFakeButtonEvent(display, button, pressed, 0)
        x11.XSync(display, 0)
        root.update()
        assert overlay.poll() is None
        assert entry.get() == "a"
        assert events == ["click", "scroll"], events
    finally:
        overlay.terminate()
        overlay.wait(timeout=3)
        root.destroy()


if __name__ == "__main__" and sys.argv[1:] == ["--isolated"]:
    _probe()
elif __name__ == "__main__" and sys.argv[1:] == ["--webengine"]:
    _webengine_probe()
