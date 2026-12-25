# SPDX-License-Identifier: GPL-3.0-only
"""Dispatch TV remote keys without making the CEC reader wait for playback."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import threading
from time import monotonic

from .cec_policy import REMOTE_ACTIONS as ACTIONS, REMOTE_DEFAULT_MAPPING as DEFAULT_MAPPING

# HDMI-CEC User Control Pressed operands (linux/cec.h CEC_OP_UI_CMD_*).
_BUTTONS = {
    0x44: "play",
    0x45: "stop",
    0x46: "pause",
    0x48: "rewind",
    0x49: "fast_forward",
    0x61: "play_pause",  # PAUSE_PLAY_FUNCTION
}
_RELEASE_TIMEOUT = 0.75
_MAX_AGE = 2.0
_condition = threading.Condition()
_thread: threading.Thread | None = None
_running = False
_connection = 0
_pending: Press | None = None
_held: int | None = None
_last_seen = 0.0


@dataclass(frozen=True)
class Press:
    button: str
    timestamp: float
    connection: int
    settings_version: int
    intent: int
    control: int
    pause_revision: int
    seek_revision: int
    identity: tuple

    def action(self) -> str | None:
        """Read settings only on the worker. Never reinterpret a queued key."""
        from . import player, state

        settings = state.get_settings()
        if settings.get("tv_remote_enabled") != "1" or not player.cec_monitor_enabled():
            return None
        mapping = settings.get("tv_remote_mapping", DEFAULT_MAPPING)
        if not isinstance(mapping, dict):
            return None
        action = mapping.get(self.button, DEFAULT_MAPPING[self.button])
        if action not in ACTIONS or action == "none":
            return None
        return action if self.current() else None

    def current(self) -> bool:
        from . import state

        return (
            self.connection == _connection
            and self.settings_version == state._SETTINGS_MUTATION_VERSION
        )

    def matches_session(self) -> bool:
        from . import player, state

        now = state.NOW_PLAYING
        return (
            self.current()
            and self.control == state.SESSION_CONTROL_REVISION
            and self.pause_revision == state.SESSION_PAUSE_REVISION
            and state.SESSION_STATE in ("playing", "paused")
            and isinstance(now, dict)
            and not now.get("closed")
            and player._playback_seek_identity(now) == self.identity
        )

    def fresh(self) -> bool:
        return monotonic() - self.timestamp <= _MAX_AGE


def submit(key: int | None) -> None:
    """Capture counters like the CEC event reader. Never take playback/settings locks."""
    global _held, _last_seen, _pending
    from . import player, state

    with _condition:
        if key is None:
            _held = None
            return
        if not _running or type(key) is not int or key not in _BUTTONS:
            return
        now = monotonic()
        repeat = key == _held and now - _last_seen < _RELEASE_TIMEOUT
        # Silence since the *last* repeat substitutes for a lost release.
        _held, _last_seen = key, now
        if repeat:
            return
        settings_version = state._SETTINGS_MUTATION_VERSION
        intent = player._PLAYBACK_INTENT
        control = state.SESSION_CONTROL_REVISION
        revision = state.SESSION_PAUSE_REVISION
        seek_revision = player._SEEK_COMMAND_REVISION
        identity = player._playback_seek_identity(state.NOW_PLAYING)
        if identity is None or state.SESSION_STATE not in ("playing", "paused"):
            return
        # At most one pending press. A busy player must never build a backlog
        # of seeks or toggles that executes after the user has stopped pressing.
        _pending = Press(
            _BUTTONS[key],
            now,
            _connection,
            settings_version,
            intent,
            control,
            revision,
            seek_revision,
            identity,
        )
        _condition.notify()


def reset() -> None:
    """Invalidate pending and in-flight work on a controller disconnect."""
    global _connection, _pending, _held
    with _condition:
        _connection += 1
        _pending = _held = None


def start() -> None:
    global _running, _thread
    with _condition:
        _running = True
        if _thread is None:
            _thread = threading.Thread(target=_run, name="cec-remote", daemon=True)
            _thread.start()


def stop() -> None:
    """Retire the connection immediately, even if the worker is in IPC."""
    global _running
    with _condition:
        reset()
        _running = False
        _condition.notify_all()


def _run() -> None:
    global _thread, _pending
    while True:
        with _condition:
            _condition.wait_for(lambda: not _running or _pending is not None)
            if not _running:
                # A restart before this point reuses this sole worker.
                _thread = None
                return
            press, _pending = _pending, None
        try:
            from . import playback_service

            playback_service.apply_cec_remote(press)
        except Exception as exc:
            logging.getLogger(__name__).warning("cec_remote_failed error=%s", type(exc).__name__)
