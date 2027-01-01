# SPDX-License-Identifier: GPL-3.0-only
"""
RelayTV X11 overlay process manager.

Starts a transparent always-on-top overlay window (WebKitGTK) only when X11 is
available and RelayTV is in desktop-visible notification mode. It stays out of
the normal Qt shell path so it cannot cover playback.

The overlay loads a RelayTV-served page and subscribes to SSE notifications.
"""

from __future__ import annotations

import os

from .config import runtime_config
from .display_credentials import display_child_env, refresh_display_credentials
import subprocess
import sys
import threading
from pathlib import Path
from typing import Optional

_OVERLAY_LOCK = threading.Lock()
_OVERLAY_PROC: Optional[subprocess.Popen] = None


def x11_session() -> bool:
    # DISPLAY is the useful signal here: on Wayland hosts the container may
    # still have Xwayland available, which gives us the click-through overlay
    # semantics we need without keeping the Qt shell's black window alive.
    return bool(os.getenv("DISPLAY"))


def overlay_enabled() -> bool:
    explicit = os.getenv("RELAYTV_X11_OVERLAY")
    if explicit is not None:
        value = explicit.strip().lower()
        if value in ("1", "true", "yes", "on"):
            return True
        if value in ("0", "false", "no", "off"):
            return False
    raw = (
        (runtime_config.snapshot().raw("RELAYTV_IDLE_NOTIFICATIONS_ENABLED") or "").strip().lower()
    )
    if raw in ("0", "false", "no", "off"):
        return False
    dashboard_disabled = False
    try:
        from . import state

        settings = state.get_settings() if hasattr(state, "get_settings") else {}
        if isinstance(settings, dict):
            if settings.get("idle_notifications_enabled") is False:
                return False
            if "idle_dashboard_enabled" in settings:
                if settings.get("idle_dashboard_enabled") is not False:
                    return False
                dashboard_disabled = True
    except Exception:
        pass
    if dashboard_disabled:
        return True
    raw_dashboard = (
        (runtime_config.snapshot().raw("RELAYTV_IDLE_DASHBOARD_ENABLED") or "").strip().lower()
    )
    if raw_dashboard not in ("0", "false", "no", "off"):
        return False
    return True


def overlay_running() -> bool:
    global _OVERLAY_PROC
    return _OVERLAY_PROC is not None and _OVERLAY_PROC.poll() is None


def start_overlay() -> None:
    """Start overlay if enabled and X11 is available."""
    global _OVERLAY_PROC
    if not overlay_enabled() or not x11_session():
        return
    with _OVERLAY_LOCK:
        if overlay_running():
            return
        try:
            env = display_child_env(refresh_display_credentials(os.environ))
            env.setdefault("RELAYTV_OVERLAY_CLICKTHROUGH", "1")
            # The main Qt shell may run on Wayland, but this overlay relies on
            # X11/Xwayland semantics for transparent, click-through desktop use.
            if env.get("DISPLAY"):
                env["QT_QPA_PLATFORM"] = "xcb"
                env["XDG_SESSION_TYPE"] = "x11"
                env.pop("WAYLAND_DISPLAY", None)
            log_path = Path(env.get("RELAYTV_OVERLAY_LOG", "/tmp/relaytv-overlay.log"))
            log_handle: object = subprocess.DEVNULL
            try:
                if log_path.parent:
                    log_path.parent.mkdir(parents=True, exist_ok=True)
                flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(str(log_path), flags, 0o600)
                try:
                    os.fchmod(fd, 0o600)
                except OSError:
                    pass
                log_handle = os.fdopen(fd, "ab")
            except Exception:
                log_handle = subprocess.DEVNULL
            try:
                # Prefer module execution so it works in editable installs and within the package.
                _OVERLAY_PROC = subprocess.Popen(
                    [sys.executable, "-m", "relaytv_app.overlay_app"],
                    stdout=log_handle,
                    stderr=log_handle,
                    env=env,
                )
            finally:
                if log_handle is not subprocess.DEVNULL and hasattr(log_handle, "close"):
                    try:
                        log_handle.close()
                    except Exception:
                        pass
        except Exception:
            _OVERLAY_PROC = None


def stop_overlay() -> None:
    global _OVERLAY_PROC
    with _OVERLAY_LOCK:
        if not overlay_running():
            _OVERLAY_PROC = None
            return
        try:
            _OVERLAY_PROC.terminate()
            _OVERLAY_PROC.wait(timeout=2)
        except Exception:
            try:
                _OVERLAY_PROC.kill()
                _OVERLAY_PROC.wait(timeout=1)
            except Exception:
                pass
        _OVERLAY_PROC = None
