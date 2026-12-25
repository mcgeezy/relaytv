# SPDX-License-Identifier: GPL-3.0-only
"""Bounded dispatch between the cec-client reader and playback control."""

from __future__ import annotations

from dataclasses import dataclass
import threading
from typing import Callable, Literal

from .debug import get_logger

logger = get_logger("cec_events")
Action = Literal["tv_standby", "input_changed", "returned"]


@dataclass(frozen=True)
class CecEvent:
    action: Action
    intent: int
    control: int
    connection: int
    departure: int


class CecEvents:
    """One consumer, with at most one pending event of each kind.

    A departure cancels a pending return, even one already sampling mpv.
    A return must *follow* an earlier pause (auto-resume may be disabled).
    No consumer call or join runs under the queue condition.
    """

    def __init__(
        self,
        target: Callable[[], tuple[int, int]],
        apply: Callable[[CecEvent], None],
    ) -> None:
        self._target = target
        self._apply = apply
        self._condition = threading.Condition()
        self._thread: threading.Thread | None = None
        self._connection = 0
        self._departure = 0
        self._pending: dict[Action, CecEvent] = {}

    def reset(self) -> None:
        with self._condition:
            self._connection += 1
            self._pending.clear()

    def capture(self, action: Action) -> CecEvent:
        with self._condition:
            if action != "returned":
                self._departure += 1
                self._pending.pop("returned", None)
            return CecEvent(action, *self._target(), self._connection, self._departure)

    def submit(self, action: Action) -> None:
        with self._condition:
            if self._thread is None:
                return
            event = self.capture(action)
            self._pending[action] = event
            self._condition.notify()

    def current(self, event: CecEvent, *, issued: bool = False) -> bool:
        # An already-issued return must be recorded before a later departure
        # can pause the player again. Disconnect always retires the result.
        with self._condition:
            return event.connection == self._connection and (
                issued or event.action != "returned" or event.departure == self._departure
            )

    def start(self) -> None:
        with self._condition:
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="cec-playback", daemon=True)
                self._thread.start()

    def stop(self, timeout: float = 1.0) -> None:
        with self._condition:
            self.reset()
            thread, self._thread = self._thread, None
            self._condition.notify_all()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def _run(self) -> None:
        while True:
            with self._condition:
                while self._thread is threading.current_thread() and not self._pending:
                    self._condition.wait()
                if self._thread is not threading.current_thread():
                    return
                event = self._pending.pop(next(iter(self._pending)))
            try:
                self._apply(event)
            except Exception as exc:
                logger.warning(
                    "cec_playback_failed action=%s error=%s", event.action, type(exc).__name__
                )
