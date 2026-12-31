# SPDX-License-Identifier: GPL-3.0-only
"""TV observation scheduler and guarded idle power commands."""

from __future__ import annotations

from dataclasses import dataclass
import math
import threading
import time

from . import cec_commands, cec_controller, cec_policy, state
from .debug import get_logger

logger = get_logger("cec_automation")


@dataclass(frozen=True)
class _IdleTarget:
    intent: int
    control: int
    minutes: int | None  # None for a manual power shortcut.


@dataclass
class _Cycle:
    next_query: float = 0
    interval: int = 0
    target: _IdleTarget | None = None
    deadline: float | None = None
    awaiting_source: bool = False
    sent: bool = False


def _session_idle() -> bool:
    from . import player

    now = state.NOW_PLAYING
    return (
        state.SESSION_STATE in ("idle", "closed")
        and (not now or bool(now.get("closed")))
        and not state.QUEUE
        and not player.playback_queue_handoff_active()
        and not player.MPV_LOCK.locked()
    )


def _idle_target(minutes: int | None = None) -> _IdleTarget | None:
    """Sample counters before checking idleness, then recheck at dispatch."""
    from . import playback_service, player

    if minutes == 0:
        return None
    target = _IdleTarget(player.current_playback_intent(), state.SESSION_CONTROL_REVISION, minutes)
    if (
        not _session_idle()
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


def _power_allowed(action: str, ours: str | None, tv: dict) -> bool:
    if action == "wake":
        return tv.get("tv_power_status") == "standby" and cec_policy.fresh(
            tv.get("tv_power_age_sec")
        )
    return action == "standby" and cec_policy.fresh(_source_age_while_on(ours, tv))


class TvAutomation:
    """The monitor owns start/stop. Reset never waits on the writer or player."""

    def __init__(self):
        self._cycle = _Cycle()
        self._settings_cache: tuple[int, int, int] | None = None
        self._raw_intervals = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def reset(self) -> None:
        # A delayed command keeps the old cycle and loses permission to send.
        self._cycle = _Cycle()

    def manual_control(self) -> _Cycle:
        # Start a new idle period, without polling on every volume step.
        old = self._cycle
        cycle = _Cycle(next_query=old.next_query, interval=old.interval)
        self._cycle = cycle
        return cycle

    def send_shortcut(self, action: str) -> dict:
        from . import player

        # Reserve this request before any player or address lookup can wait.
        # Later reports may confirm the same state but cannot extend its life.
        cycle = self.manual_control()
        started = time.monotonic()
        tv = state.get_tv_state(blocking=False)
        ages = [tv.get("tv_power_age_sec")]
        if action == "standby":
            ages.append(tv.get("active_source_age_sec"))
        if not all(cec_policy.fresh(age) for age in ages):
            return {"ok": False, "reason": "cec_shortcut_unavailable"}
        cutoff = started + cec_policy.OBSERVATION_TTL_SEC - max(ages)
        target = _idle_target()
        ours = player._our_phys_addr() if action == "standby" else None
        if target is None or not _power_allowed(action, ours, tv):
            return {"ok": False, "reason": "cec_shortcut_unavailable"}
        return self._send_idle_power(
            action, target, ours, cycle, cutoff=cutoff, revision=tv.get("observation_revision", 0)
        )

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
        version = state._SETTINGS_MUTATION_VERSION
        cached = self._settings_cache
        # Startup reloads can replace SETTINGS without a bus mutation.
        raw = (state.SETTINGS.get("tv_poll_interval_sec"), state.SETTINGS.get("tv_idle_standby_min"))
        if cached is None or cached[0] != version or self._raw_intervals != raw:
            settings = state.get_settings()
            self._raw_intervals = (settings.get("tv_poll_interval_sec"), settings.get("tv_idle_standby_min"))
            poll = cec_policy.poll_seconds(settings.get("tv_poll_interval_sec"))
            minutes = cec_policy.standby_minutes(settings.get("tv_idle_standby_min"))
            self._settings_cache = version, poll, minutes
        else:
            _, poll, minutes = cached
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
        cycle.deadline = None
        result = self._send_idle_power("standby", target, ours, cycle, cutoff=cutoff)
        cycle.sent = result["ok"]

    def _send_idle_power(
        self,
        action: str,
        target: _IdleTarget,
        ours: str | None,
        cycle: _Cycle,
        *,
        cutoff: float,
        revision: int | None = None,
    ) -> dict:
        from . import playback_service, player

        def current() -> bool:
            return self._cycle is cycle and not self._stop.is_set()

        def tv_allowed(*, blocking: bool) -> bool:
            tv = state.get_tv_state(blocking=blocking)
            return (
                revision is None or tv.get("observation_revision", 0) == revision
            ) and _power_allowed(action, ours, tv)

        def can_send() -> bool:
            return (
                current()
                and (
                    target.minutes is None
                    or state.get_settings().get("tv_idle_standby_min") == target.minutes
                )
                and (action != "standby" or player._our_phys_addr() == ours)
                and tv_allowed(blocking=True)
                and _idle_target(target.minutes) == target
                and current()
            )

        def ready_to_write() -> bool:
            # Registration can wait behind the reader. Only nonblocking
            # observations and direct counter reads at this last boundary.
            return (
                tv_allowed(blocking=False)
                and current()
                and player._PLAYBACK_INTENT == target.intent
                and state.SESSION_CONTROL_REVISION == target.control
                and _session_idle()
                and target.intent not in player._PLAYBACK_ACTIVE_INTENTS
                and not (target.intent and player._PLAYBACK_INFLIGHT_LOAD_INTENT == target.intent)
                and not player._AUTO_NEXT_TRANSITION
                and time.time() >= player._PLAYBACK_TRANSITION_UNTIL
                and not playback_service.temporary_restore_pending(blocking=False)
                and time.monotonic() < cutoff
            )

        # The player probe may use IPC. Never call it in either writer hook.
        if player.is_playing() or not can_send():
            return {"ok": False, "reason": "cec_intent_superseded"}
        return cec_controller.send_tv_command(
            player._cec_bindings(intent_current=can_send),
            action,
            ready_to_write=ready_to_write,
        )


worker = TvAutomation()
