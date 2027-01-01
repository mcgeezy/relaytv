# SPDX-License-Identifier: GPL-3.0-only
"""
RelayTV X11 Overlay App (transparent always-on-top browser window).

GTK/WebKitGTK is preferred when installed. Qt WebEngine is used as a fallback
because the RelayTV image already ships the Qt stack for the shell UI.
"""

from __future__ import annotations

import argparse
import os
import platform
import shlex
import sys
from . import cursor_policy
from .config import env_choice as _env_choice

from .debug import get_logger


logger = get_logger("overlay")


def _eprint(*a: object) -> None:
    logger.info(" ".join(str(part) for part in a))


def _append_env_flags(name: str, flags: list[str]) -> None:
    current = (os.getenv(name) or "").strip()
    try:
        parts = shlex.split(current) if current else []
    except Exception:
        parts = current.split() if current else []
    changed = False
    for flag in flags:
        if flag not in parts:
            parts.append(flag)
            changed = True
    if changed or not current:
        os.environ[name] = " ".join(parts).strip()


def _qt_overlay_software_mode_enabled() -> bool:
    override = _env_choice("RELAYTV_QT_OVERLAY_SOFTWARE")
    if override is not None:
        return bool(override)
    arch = (platform.machine() or "").strip().lower()
    return arch in ("aarch64", "arm64", "armv7l", "armv6l")


def _run_qt_overlay(url: str, *, click_through: bool) -> int:
    if _qt_overlay_software_mode_enabled():
        _append_env_flags(
            "QTWEBENGINE_CHROMIUM_FLAGS",
            [
                "--disable-gpu",
                "--disable-gpu-compositing",
                "--disable-gpu-rasterization",
                "--disable-zero-copy",
            ],
        )

    try:
        from PySide6.QtCore import Qt, QTimer, QUrl
        from PySide6.QtGui import QCursor
        from PySide6.QtWidgets import QApplication, QMainWindow
        from PySide6.QtWebEngineCore import QWebEngineProfile, QWebEngineSettings
        from PySide6.QtWebEngineWidgets import QWebEngineView
    except Exception as e:
        _eprint("RelayTV overlay Qt fallback requires PySide6 QtWebEngine.")
        _eprint("Error:", e)
        return 2

    app = QApplication([sys.argv[0]])
    win = QMainWindow()
    win.setWindowTitle("RelayTV Overlay")
    flags = (
        Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool | Qt.X11BypassWindowManagerHint
    )
    if click_through:
        flags |= Qt.WindowTransparentForInput | Qt.WindowDoesNotAcceptFocus
    win.setWindowFlags(flags)
    win.setAttribute(Qt.WA_TranslucentBackground, True)
    win.setAttribute(Qt.WA_ShowWithoutActivating, True)
    if click_through:
        win.setAttribute(Qt.WA_TransparentForMouseEvents, True)
    win.setStyleSheet("background: transparent;")

    view = QWebEngineView(win)
    view.setAttribute(Qt.WA_TranslucentBackground, True)
    if click_through:
        view.setAttribute(Qt.WA_TransparentForMouseEvents, True)
    view.setStyleSheet("background: transparent;")
    view.page().setBackgroundColor(Qt.transparent)
    if click_through:
        view.setFocusPolicy(Qt.NoFocus)
    try:
        profile = view.page().profile()
        profile.setHttpCacheType(QWebEngineProfile.NoCache)
        profile.setPersistentCookiesPolicy(QWebEngineProfile.NoPersistentCookies)
    except Exception:
        pass
    try:
        settings = view.settings()
        settings.setAttribute(QWebEngineSettings.JavascriptEnabled, True)
        settings.setAttribute(QWebEngineSettings.LocalStorageEnabled, False)
        settings.setAttribute(QWebEngineSettings.ErrorPageEnabled, False)
    except Exception:
        pass
    win.setCentralWidget(view)

    def _layout() -> None:
        screen = app.primaryScreen()
        if screen is not None:
            win.setGeometry(screen.geometry())
        view.setGeometry(win.rect())
        if not win.isVisible():
            # Size to the display without asking the desktop to enter fullscreen.
            win.show()
        win.raise_()

    QTimer.singleShot(0, _layout)
    keep_above = QTimer()
    keep_above.setInterval(2000)
    keep_above.timeout.connect(_layout)
    keep_above.start()
    if not click_through:
        mode = cursor_policy.cursor_mode()
        if mode != "visible":
            blank = QCursor(Qt.BlankCursor)
            hidden = False

            def _hide_cursor():
                nonlocal hidden
                if not hidden:
                    app.setOverrideCursor(blank)
                    hidden = True
                elif mode == "hidden":
                    app.changeOverrideCursor(blank)

            _hide_cursor()
            cursor_timer = QTimer(win)
            cursor_timer.timeout.connect(_hide_cursor)
            if mode == "hidden":
                cursor_timer.start(cursor_policy.cursor_hidden_refresh_ms())
            else:
                from .qt_cursor_filter import _CursorActivityFilter

                cursor_timer.setSingleShot(True)
                cursor_timer.setInterval(cursor_policy.cursor_autohide_timeout_ms())
                win.setMouseTracking(True)
                view.setMouseTracking(True)

                def _motion(_reason):
                    nonlocal hidden
                    if hidden:
                        app.restoreOverrideCursor()
                        hidden = False
                    cursor_timer.start()

                activity = _CursorActivityFilter(
                    persistent_hidden=False, on_hide=_hide_cursor, on_show=_motion, parent=win,
                )
                QTimer.singleShot(0, lambda: activity.watch_windows(win, view))

    view.load(QUrl(url))
    return int(app.exec())


def _run_gtk_overlay(url: str, *, click_through: bool) -> int:
    try:
        import gi

        gi.require_version("Gtk", "3.0")
        gi.require_foreign("cairo")

        # Prefer WebKitGTK 4.1 (Ubuntu 24.04 / newer Debian). Fall back to 4.0 if needed.
        try:
            gi.require_version("WebKit2", "4.1")
        except ValueError:
            gi.require_version("WebKit2", "4.0")

        from gi.repository import Gtk, WebKit2, GLib, Gdk
    except Exception as e:
        _eprint("GTK/WebKitGTK overlay backend unavailable; trying Qt WebEngine fallback.")
        _eprint("GTK error:", e)
        return _run_qt_overlay(url, click_through=click_through)

    # Must be on X11 for the always-on-top transparent overlay semantics we rely on.
    if os.getenv("XDG_SESSION_TYPE", "").strip().lower() == "wayland":
        _eprint("Wayland session detected; X11 overlay disabled.")
        return 3
    if not os.getenv("DISPLAY"):
        _eprint("No DISPLAY set; X11 overlay disabled.")
        return 3

    win = Gtk.Window(title="RelayTV Overlay")
    win.set_decorated(False)
    win.set_keep_above(True)
    win.set_skip_taskbar_hint(True)
    win.set_skip_pager_hint(True)
    win.set_accept_focus(False)
    win.set_focus_on_map(False)
    win.set_app_paintable(True)

    # Transparency
    screen = win.get_screen()
    rgba = screen.get_rgba_visual()
    if rgba is not None:
        win.set_visual(rgba)

    def _on_draw(_w, cr):
        cr.set_source_rgba(0, 0, 0, 0)
        cr.set_operator(0)  # CLEAR
        cr.paint()
        return False

    win.connect("draw", _on_draw)

    # WebView
    view = WebKit2.WebView()
    settings = view.get_settings()
    settings.set_property("enable-webgl", False)
    settings.set_property("enable-plugins", False)
    settings.set_property("enable-write-console-messages-to-stdout", False)
    # Ensure a transparent page background if supported.
    try:
        view.set_background_color(Gdk.RGBA(0, 0, 0, 0))
    except Exception:
        pass

    win.add(view)

    def _go_fullscreen():
        try:
            win.fullscreen()
        except Exception:
            pass
        return False

    def _on_key(_w, ev):
        # Escape closes overlay.
        try:
            keyval = ev.keyval
        except Exception:
            return False
        if keyval == Gdk.KEY_Escape:
            Gtk.main_quit()
            return True
        return False

    win.connect("key-press-event", _on_key)

    # Apply the input shape before mapping. A failed realize callback would
    # otherwise leave a transparent but input-blocking window over the desktop.
    if click_through:
        try:
            import cairo

            win.realize()
            if not win.get_display().supports_input_shapes():
                raise RuntimeError("display lacks input shape support")
            win.get_window().input_shape_combine_region(cairo.Region(), 0, 0)
        except Exception as exc:
            _eprint("GTK click-through unavailable, trying Qt:", exc)
            win.destroy()
            return _run_qt_overlay(url, click_through=True)
    else:
        mode = cursor_policy.cursor_mode()
        if mode != "visible":
            display = win.get_display()
            blank = Gdk.Cursor.new_for_display(display, Gdk.CursorType.BLANK_CURSOR)
            pointer = display.get_default_seat().get_pointer() if mode == "hidden" else None
            timeout = cursor_policy.cursor_autohide_timeout_ms()
            pending = None

            def _hide_cursor(*_args):
                nonlocal pending
                pending = None
                window = view.get_window()
                window.set_cursor(blank)
                if pointer is not None:
                    # WebKit can replace the window cursor asynchronously after
                    # motion. A per-device cursor on this view takes precedence.
                    window.set_device_cursor(pointer, blank)
                return False

            def _motion(*_args):
                nonlocal pending
                if pending is not None:
                    GLib.source_remove(pending)
                view.get_window().set_cursor(None)
                pending = GLib.timeout_add(timeout, _hide_cursor)
                return False

            view.connect("realize", _hide_cursor)
            view.add_events(Gdk.EventMask.POINTER_MOTION_MASK)
            view.connect("motion-notify-event", _hide_cursor if mode == "hidden" else _motion)

    GLib.idle_add(_go_fullscreen)

    # Close behavior
    win.connect("destroy", lambda *_: Gtk.main_quit())

    view.load_uri(url)

    win.show_all()
    Gtk.main()
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)

    ap = argparse.ArgumentParser(description="RelayTV X11 Overlay (WebKitGTK)")
    ap.add_argument(
        "--url", default=os.getenv("RELAYTV_OVERLAY_URL", "http://127.0.0.1:8787/x11/overlay")
    )
    click_through_default = os.getenv("RELAYTV_OVERLAY_CLICKTHROUGH", "1").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    ap.add_argument("--click-through", action="store_true", default=click_through_default)
    args = ap.parse_args(argv)

    return _run_gtk_overlay(args.url, click_through=args.click_through)


if __name__ == "__main__":
    raise SystemExit(main())
