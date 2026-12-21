# SPDX-License-Identifier: GPL-3.0-only
"""Settings-driven yt-dlp auto-update worker.

The container entrypoint runs fast local pruning pre-boot; this worker owns the
initial post-startup check (when enabled) and keeps long-running containers
current without blocking server startup or requiring a restart. The pip-upgrade
mechanics and the interval gate (shared state file) live in container_entrypoint
so both callers follow one schedule.
"""

import os
import threading

from . import container_entrypoint
from .config import runtime_config
from .debug import get_logger

logger = get_logger("ytdlp_update")

_WORKER_LOCK = threading.Lock()
_LOCK = _WORKER_LOCK
_WORKER_STARTED: bool = False
# Bumped by every start/stop; a worker whose generation is stale exits.
_WORKER_GENERATION: int = 0
_STOP_EVENT: threading.Event | None = None
_WAKE_EVENT: threading.Event | None = None
_WORKER_THREAD: threading.Thread | None = None
# A forced check requested while the worker was busy; consumed on its next pass.
_FORCE_PENDING: bool = False
# Fallback one-shot runner for kicks while no worker is running.
_ASYNC_KICK_INFLIGHT: bool = False
_ASYNC_KICK_RERUN: bool = False
# Worker generation the in-flight one-shot was started under; stop/start retire it.
_ASYNC_KICK_GENERATION: int = 0
# Serializes the pip run itself: two concurrent checks would race on one slot dir.
_RUN_LOCK = threading.Lock()


def _poll_interval_sec() -> float:
    raw = (os.getenv("RELAYTV_YTDLP_AUTO_UPDATE_POLL_SEC") or "3600").strip()
    try:
        return max(60.0, float(raw))
    except Exception:
        return 3600.0


def enabled() -> bool:
    return runtime_config.snapshot().flag("RELAYTV_YTDLP_AUTO_UPDATE", False)


def run_update_check(*, force: bool = False) -> bool:
    env = dict(os.environ)
    # The worker gate is the settings bus, not the process env; the shared
    # runner only needs the interval/timeout/state-file knobs from env.
    container_entrypoint._normalize_path_env(env)
    with _RUN_LOCK:
        return bool(container_entrypoint.run_yt_dlp_update(env, force=force))


def _run_oneshot(generation: int) -> None:
    global _ASYNC_KICK_INFLIGHT, _ASYNC_KICK_RERUN, _FORCE_PENDING
    while True:
        with _LOCK:
            # stop_worker()/start_worker() retired us: run nothing further and
            # leave the flags to whoever owns them now.
            if generation != _WORKER_GENERATION:
                if _ASYNC_KICK_GENERATION == generation:
                    _ASYNC_KICK_INFLIGHT = False
                return
            force_now = _FORCE_PENDING
            _FORCE_PENDING = False
            _ASYNC_KICK_RERUN = False
        try:
            run_update_check(force=force_now)
        except Exception as exc:
            logger.warning("ytdlp_update_kick_failed error=%s", exc)
        with _LOCK:
            if generation != _WORKER_GENERATION:
                continue
            if not _ASYNC_KICK_RERUN:
                _ASYNC_KICK_INFLIGHT = False
                return


def kick_async(*, force: bool = False) -> None:
    """Request one update check soon (settings toggle flipped on).

    With the worker running this only wakes it: a burst of kicks coalesces
    into one extra pass and never spawns a thread. Without a worker, at most
    one one-shot runner exists; kicks that land while it runs fold into a
    single rerun.
    """
    global _FORCE_PENDING, _ASYNC_KICK_INFLIGHT, _ASYNC_KICK_RERUN, _ASYNC_KICK_GENERATION
    with _LOCK:
        _FORCE_PENDING = _FORCE_PENDING or bool(force)
        if _WORKER_STARTED and _WAKE_EVENT is not None:
            if _STOP_EVENT is None or not _STOP_EVENT.is_set():
                _WAKE_EVENT.set()
            return
        if _ASYNC_KICK_INFLIGHT and _ASYNC_KICK_GENERATION == _WORKER_GENERATION:
            _ASYNC_KICK_RERUN = True
            return
        _ASYNC_KICK_INFLIGHT = True
        generation = _ASYNC_KICK_GENERATION = _WORKER_GENERATION
    try:
        threading.Thread(
            target=_run_oneshot, args=(generation,), name="relaytv-ytdlp-kick", daemon=True
        ).start()
    except Exception:
        with _LOCK:
            _ASYNC_KICK_INFLIGHT = False
        raise


def _worker_loop(gen: int, stop_ev: threading.Event, wake_ev: threading.Event) -> None:
    global _FORCE_PENDING
    while not stop_ev.is_set():
        with _LOCK:
            if _WORKER_GENERATION != gen or stop_ev.is_set():
                return
            force_now = _FORCE_PENDING
            _FORCE_PENDING = False
            # Cleared before the run, so a kick landing during it re-wakes us.
            wake_ev.clear()
        try:
            if force_now or enabled():
                run_update_check(force=force_now)
        except Exception as exc:
            logger.warning("ytdlp_update_worker_failed error=%s", exc)
        if stop_ev.is_set():
            return
        with _LOCK:
            if _WORKER_GENERATION != gen:
                return
        wake_ev.wait(timeout=_poll_interval_sec())


def start_worker() -> None:
    global _WORKER_STARTED, _WORKER_GENERATION, _STOP_EVENT, _WAKE_EVENT, _WORKER_THREAD
    with _LOCK:
        if _WORKER_STARTED:
            return
        _WORKER_GENERATION += 1
        gen = _WORKER_GENERATION
        stop_ev = threading.Event()
        wake_ev = threading.Event()
        thread = threading.Thread(
            target=_worker_loop,
            args=(gen, stop_ev, wake_ev),
            name="relaytv-ytdlp-update",
            daemon=True,
        )
        _STOP_EVENT = stop_ev
        _WAKE_EVENT = wake_ev
        _WORKER_THREAD = thread
        _WORKER_STARTED = True
        try:
            thread.start()
        except Exception:
            _WORKER_STARTED = False
            _STOP_EVENT = None
            _WAKE_EVENT = None
            _WORKER_THREAD = None
            raise


def stop_worker(timeout: float = 2.0) -> None:
    """Retire the worker generation and wait briefly for its thread.

    The wait is interruptible, so an idle worker exits at once. One mid-pip
    finishes that run (bounded by the pip timeout) and then exits on its
    stale generation; the join timeout keeps shutdown from waiting on it.
    """
    global _WORKER_STARTED, _WORKER_GENERATION, _STOP_EVENT, _WAKE_EVENT, _WORKER_THREAD
    global _FORCE_PENDING
    with _LOCK:
        _WORKER_GENERATION += 1
        _WORKER_STARTED = False
        _FORCE_PENDING = False
        stop_ev, wake_ev, thread = _STOP_EVENT, _WAKE_EVENT, _WORKER_THREAD
        _STOP_EVENT = None
        _WAKE_EVENT = None
        _WORKER_THREAD = None
        if stop_ev is not None:
            stop_ev.set()
        if wake_ev is not None:
            wake_ev.set()
    if thread is not None and thread.is_alive() and thread is not threading.current_thread():
        thread.join(timeout=max(0.0, float(timeout)))
