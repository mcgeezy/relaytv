# SPDX-License-Identifier: GPL-3.0-only
"""One optional scheduler for TV observations and guarded idle standby."""

from __future__ import annotations

from dataclasses import dataclass
import math
import threading
import time

from . import cec_commands, cec_controller, cec_policy, state
from .debug import get_logger

logger = get_logger("cec_automation")


@dataclass
class _Cycle:
    next_query: float = 0
    interval: int = 0
    target: tuple[int, int, int] | None = None
    deadline: float | None = None
    awaiting_source: bool = False
    sent: bool = False


def _idle_target(minutes: int) -> tuple[int, int, int] | None:
    """Sample counters before checking idleness, then recheck at dispatch."""
    from . import playback_service, player

    if not minutes:
        return None
    target = player.current_playback_intent(), state.SESSION_CONTROL_REVISION, minutes
    if (
        state.SESSION_STATE not in ("idle", "closed")
        or (state.NOW_PLAYING and not state.NOW_PLAYING.get("closed"))
        or state.QUEUE
        or player.MPV_LOCK.locked()
        or player.playback_transitioning()
        or player.auto_next_transitioning()
        or player.playback_any_intent_active()
        or player.playback_any_intent_loading()
        or playback_service.temporary_restore_pending()
    ):
        return None
    return target


def _source_age_while_on(ours: str | None, tv: dict) -> float | None:
    if (
        ours
        and cec_commands.valid_path(ours)
        and tv.get("tv_power_status") == "on"
        and cec_policy.fresh(tv.get("tv_power_age_sec"))
        and tv.get("active_source_phys_addr") == ours
    ):
        return tv.get("active_source_age_sec")
    return None


class TvAutomation:
    """The monitor owns start/stop. Reset never waits on the writer or player."""

    def __init__(self):
        self._cycle = _Cycle()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def reset(self) -> None:
        # A delayed command keeps the old cycle and loses permission to send.
        self._cycle = _Cycle()

    def manual_control(self) -> None:
        # Start a new idle period, without polling on every volume step.
        old = self._cycle
        self._cycle = _Cycle(next_query=old.next_query, interval=old.interval)

    def remaining(self) -> int | None:
        cycle = self._cycle
        deadline = None if cycle.awaiting_source else cycle.deadline
        return None if deadline is None else max(0, math.ceil(deadline - time.monotonic()))

    def start(self) -> None:
        if self._thread is not None:
            return
        self.reset()
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, args=(self._stop,), daemon=True, name="cec-automation"
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self.reset()
        thread, self._thread = self._thread, None
        if thread and thread is not threading.current_thread():
            thread.join(timeout=1.0)

    def _run(self, stop: threading.Event) -> None:
        while not stop.wait(1):
            try:
                self.tick()
            except Exception as exc:
                self.reset()
                logger.warning("cec_automation_failed error=%s", type(exc).__name__)

    def tick(self) -> None:
        from . import player

        cycle = self._cycle
        settings = state.get_settings()
        poll = cec_policy.poll_seconds(settings.get("tv_poll_interval_sec"))
        minutes = cec_policy.standby_minutes(settings.get("tv_idle_standby_min"))
        if self._stop.is_set() or not (poll or minutes) or not player.cec_monitor_enabled():
            if cycle.interval or cycle.target:
                self.reset()
            return

        now = time.monotonic()
        target = _idle_target(minutes)
        if cycle.target != target:
            cycle.deadline, cycle.sent, cycle.target = None, False, target

        # Idle mode needs both reports to remain fresh even if regular
        # polling is off. Both modes share a single rate-limited query.
        interval = min(poll or 20, 20) if target else poll
        if interval != cycle.interval:
            cycle.interval, cycle.next_query = interval, 0

        def current() -> bool:
            return self._cycle is cycle and not self._stop.is_set()

        if interval and now >= cycle.next_query:
            cycle.next_query = now + interval

            def poll_allowed() -> bool:
                live = state.get_settings()
                return current() and bool(
                    cec_policy.poll_seconds(live.get("tv_poll_interval_sec"))
                    or (target and live.get("tv_idle_standby_min") == minutes)
                )

            cec_controller.send_tv_command(
                player._cec_bindings(intent_current=poll_allowed), "refresh"
            )

        if not current() or target is None or cycle.sent:
            return
        ours = player._our_phys_addr()
        age = _source_age_while_on(ours, state.get_tv_state())
        # Refresh can wait on the controller. Never extend the original
        # cutoff by counting from the time we queued that write.
        now = time.monotonic()
        cycle.awaiting_source = not cec_policy.fresh(age)
        if age is None or (
            cycle.deadline is not None and now > cycle.deadline + cec_policy.OBSERVATION_TTL_SEC
        ):
            cycle.deadline = None
        if cycle.awaiting_source:
            # Preserve elapsed idle time during a silent interval, never
            # permission to send. A late reply can complete this cycle.
            return
        if cycle.deadline is None:
            cycle.deadline = time.monotonic() + minutes * 60
            return
        if now < cycle.deadline:
            return
        cutoff = cycle.deadline + cec_policy.OBSERVATION_TTL_SEC
        # IPC can block. Perform it before acquiring the controller write lock.
        if player.is_playing():
            cycle.deadline = None
            return

        def can_standby() -> bool:
            return (
                current()
                and state.get_settings().get("tv_idle_standby_min") == minutes
                and player._our_phys_addr() == ours
                and cec_policy.fresh(_source_age_while_on(ours, state.get_tv_state()))
                and _idle_target(minutes) == target
                and current()
            )

        def ready_to_write() -> bool:
            # The transport may have waited on the monitor since can_standby.
            # Read counters directly as the remote key reader does.
            return (
                cec_policy.fresh(_source_age_while_on(ours, state.get_tv_state(blocking=False)))
                and current()
                and player._PLAYBACK_INTENT == target[0]
                and state.SESSION_CONTROL_REVISION == target[1]
                and state.SESSION_STATE in ("idle", "closed")
                and not state.QUEUE
                and not player.MPV_LOCK.locked()
                and time.monotonic() <= cutoff
            )

        cycle.deadline = None
        if can_standby():
            result = cec_controller.send_tv_command(
                player._cec_bindings(intent_current=can_standby),
                "standby",
                ready_to_write=ready_to_write,
            )
            cycle.sent = result["ok"]


worker = TvAutomation()
