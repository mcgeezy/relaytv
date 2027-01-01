# SPDX-License-Identifier: GPL-3.0-only
"""Keep the display awake during video playback without changing desktop settings.

The Qt shell owns one short-lived helper. Its private desktop connection owns
the inhibitor, so closing that connection releases it even on abrupt exit.
Desktop IPC and optional native libraries stay off the player thread.
"""

from __future__ import annotations

import os
import select
import signal
import sys
import time


def playing_video(snapshot: dict) -> bool:
    if not (
        snapshot.get("mpv_runtime_playback_started") is True
        and snapshot.get("mpv_runtime_core_idle") is not True
        and snapshot.get("mpv_runtime_paused") is False
    ):
        return False
    return any(
        track.get("type") == "video" and track.get("selected") and not track.get("albumart")
        for track in snapshot.get("mpv_runtime_track_list") or ()
    )


SHUTDOWN_WAIT_MS = 500


class DisplayInhibitor:
    """Manage the helper from the same Qt thread that samples playback."""

    def __init__(self, process):
        self.process = process
        self.retry_after = 0.0

    def update(self, snapshot: dict) -> None:
        if not playing_video(snapshot):
            self.release()
            return
        if self.process.state() != self.process.ProcessState.NotRunning:
            return
        now = time.monotonic()
        if now >= self.retry_after:
            # Unsupported sessions and startup failures must not spawn a
            # process per heartbeat. A new playback can always try again.
            self.retry_after = now + 60
            self.process.start(sys.executable, ["-m", "relaytv_app.display_inhibit"])

    def release(self) -> None:
        self.retry_after = 0.0
        if self.process.state() != self.process.ProcessState.NotRunning:
            self.process.kill()

    def shutdown(self, timeout_ms: int = SHUTDOWN_WAIT_MS) -> bool:
        """Stop the helper and wait briefly for it to be reaped at shell exit."""
        self.retry_after = 0.0
        not_running = self.process.ProcessState.NotRunning
        if self.process.state() == not_running:
            return True
        budget_ms = max(0, int(timeout_ms))
        deadline = time.monotonic() + (budget_ms / 1000.0)
        starting = getattr(self.process.ProcessState, "Starting", None)
        if starting is not None and self.process.state() == starting and budget_ms > 0:
            wait_for_started = getattr(self.process, "waitForStarted", None)
            if callable(wait_for_started):
                wait_for_started(min(budget_ms, 100))
        if self.process.state() == not_running:
            return True
        self.process.kill()
        if self.process.state() == not_running:
            return True
        wait_for_finished = getattr(self.process, "waitForFinished", None)
        if not callable(wait_for_finished):
            return False

        def _remaining_ms() -> int:
            rem = deadline - time.monotonic()
            return 0 if rem <= 0.0 else max(1, int(rem * 1000.0))

        rem = _remaining_ms()
        if rem <= 0:
            return self.process.state() == not_running
        if wait_for_finished(rem):
            return True
        if self.process.state() != not_running:
            self.process.kill()
            rem = _remaining_ms()
            if rem > 0 and wait_for_finished(rem):
                return True
        return self.process.state() == not_running


def _hold_session_inhibitor() -> bool:
    from jeepney import DBusAddress, MessageFlag, MessageType, new_method_call
    from jeepney.io.blocking import open_dbus_connection

    # Containers normally have the runtime directory but no bus variable.
    address = os.environ.get("DBUS_SESSION_BUS_ADDRESS") or (
        "unix:path=" + os.environ["XDG_RUNTIME_DIR"] + "/bus"
    )
    reason = "Playing video"
    with open_dbus_connection(address) as bus:
        for service, path, signature, args in (
            # Inhibit idle only (8), leaving explicit lock and suspend alone.
            (
                "org.gnome.SessionManager",
                "/org/gnome/SessionManager",
                "susu",
                ("RelayTV", 0, reason, 8),
            ),
            (
                "org.freedesktop.ScreenSaver",
                "/org/freedesktop/ScreenSaver",
                "ss",
                ("RelayTV", reason),
            ),
        ):
            target = DBusAddress(path, bus_name=service, interface=service)
            request = new_method_call(target, "Inhibit", signature, args)
            request.header.flags |= MessageFlag.no_auto_start
            reply = bus.send_and_get_reply(request, timeout=1)
            if reply.header.message_type == MessageType.method_return and reply.body:
                signal.alarm(0)
                print(f"RelayTV display inhibitor: {service}", file=sys.stderr, flush=True)
                # Parent death closes stdin. Bus disconnect also ends this lease.
                while sys.stdin not in select.select([sys.stdin, bus.sock], [], [])[0]:
                    bus.receive(timeout=1)
                return True
    return False


def main() -> int:
    # Bound startup even when a compositor or session bus is unresponsive.
    signal.alarm(6)
    try:
        if _hold_session_inhibitor():
            return 0
    except Exception:
        # Desktop IPC is optional. A session bus may exist but deny the
        # connection, e.g. under a restrictive container profile.
        pass
    if os.environ.get("WAYLAND_DISPLAY"):
        signal.alarm(6)
        try:
            from .wayland_inhibit import hold_wayland_inhibitor

            if hold_wayland_inhibitor():
                return 0
        except (ImportError, OSError, RuntimeError):
            pass
    print("RelayTV display inhibitor unavailable", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
