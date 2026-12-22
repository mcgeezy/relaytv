# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the standalone Qt overlay against a second X11 client on Xvfb."""

import ctypes
import ctypes.util
import importlib.util
import os
import shutil
import subprocess
import sys
import time

import pytest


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
