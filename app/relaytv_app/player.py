# SPDX-License-Identifier: GPL-3.0-only
from copy import deepcopy
import os
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import inspect
import math
import importlib.util
from .config import (
    MEDIA_LANG_ISO_MAP,
    env_bool as _env_bool,
    normalize_drm_connector,
    normalize_drm_mode,
    normalize_media_lang_list,
    normalize_rtsp_transport as _normalize_rtsp_transport,
    normalize_video_mode,
    runtime_config,
)
from .display_credentials import display_child_env, refresh_display_credentials
from .drm_qt import enabled as _drm_qt_enabled
from .qt_shell_engine import DEFAULT_SAFE_HWDEC, extract_dvr_status as extract_dvr_status
import shlex
import subprocess
import json
import signal
import stat
import threading
import tempfile
import time
import re
import uuid
import platform
import shutil
import sys
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse, urlsplit, urlunsplit

from typing import Any, Callable, Mapping
from fastapi import HTTPException

from . import (
    api_auth,
    cec_automation,
    cec_controller,
    cec_events,
    cec_policy,
    cec_remote,
    config,
    cursor_policy,
    device_identity,
    devices,
    drm_idle_qr,
    host_topology,
    media_identity,
    mpv_ipc,
    postlive_relay,
    public_media,
    qt_control_ipc,
    state,
    url_boundary,
    video_profile,
    youtube_stream,
    ytdlp_format_policy,
)
from .integrations import jellyfin_receiver
from .debug import debug_log, get_logger
from .resolver import (
    ResolverCancelledError,
    YouTubeBotCheckError,
    YouTubePostLiveProcessingError,
    YouTubeUpcomingError,
    YouTubeUnavailableError,
    _fallback_item_title,
    enrich_item_metadata,
    extract_first_url,
    is_youtube_url,
    make_item,
    normalize_shared_url,
    provider_from_url,
    resolve_cancel_scope,
    resolve_streams,
    validate_user_url,
    ytdlp_info,
)


logger = get_logger("player")

_NATURAL_IDLE_RESET_UNTIL = 0.0
_NATURAL_IDLE_ENSURE_TIMER: threading.Timer | None = None
_NATURAL_IDLE_TIMER_LOCK = threading.RLock()
_HISTORY_PROGRESS_LAST_PERSIST: dict[str, float] = {}
_QT_SHELL_RUNTIME_CONTROL_LOCK = threading.Lock()


def _cancel_natural_idle_ensure_timer() -> None:
    global _NATURAL_IDLE_ENSURE_TIMER
    with _NATURAL_IDLE_TIMER_LOCK:
        timer = _NATURAL_IDLE_ENSURE_TIMER
        _NATURAL_IDLE_ENSURE_TIMER = None
    if timer is not None:
        try:
            timer.cancel()
        except Exception:
            pass


def _idle_dashboard_enabled() -> bool:
    try:
        settings = state.get_settings() if hasattr(state, "get_settings") else {}
    except Exception:
        settings = {}
    if isinstance(settings, dict) and settings.get("idle_dashboard_enabled") is False:
        return False
    raw = (runtime_config.snapshot().raw("RELAYTV_IDLE_DASHBOARD_ENABLED") or "").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return False
    return True


def _idle_notifications_enabled(settings: dict | None = None) -> bool:
    if settings is None:
        try:
            settings = state.get_settings()
        except Exception:
            settings = {}
    if isinstance(settings, dict) and settings.get("idle_notifications_enabled") is False:
        return False
    raw = (
        (runtime_config.snapshot().raw("RELAYTV_IDLE_NOTIFICATIONS_ENABLED") or "").strip().lower()
    )
    if raw in ("0", "false", "no", "off"):
        return False
    return True


def idle_notifications_enabled(settings: dict | None = None) -> bool:
    return _idle_notifications_enabled() if settings is None else _idle_notifications_enabled(settings)


def _x11_idle_notifications_available() -> bool:
    if not _idle_notifications_enabled():
        return False
    try:
        from . import x11_overlay

        return bool(x11_overlay.overlay_enabled() and x11_overlay.x11_session())
    except Exception:
        return False


def _idle_qt_shell_enabled() -> bool:
    # EGLFS owns the display for the whole session, even with idle UI hidden.
    if _drm_qt_enabled():
        return True
    # The playback shell owns a fullscreen, focusable window. A missing or
    # failed desktop overlay must never cause it to take over the desktop.
    return _idle_dashboard_enabled()


def _idle_visual_surface_enabled() -> bool:
    return bool(_idle_qt_shell_enabled() or _idle_notifications_enabled())


def idle_visual_surface_enabled() -> bool:
    return _idle_visual_surface_enabled()


def _native_sidecar_health_snapshot(require_qt_shell: bool = False):
    """Legacy compatibility shim retained for dev-branch tests.

    The sidecar runtime has been retired from the live app. Dev-only tests may
    still monkeypatch this symbol while exercising older helper branches.
    """
    return None


# ==================# CEC (optional)
# ==================#
# Goals (Phase 1+2):
#  1) When playback starts, optionally power on the TV and switch to this HDMI input.
#  2) When the TV goes to standby, pause playback and persist a resume position.
#
# Transport, subprocess lifecycle, probe caching, and traffic/registration
# parsers live in ``cec_controller.py``; ``player.py`` retains thin delegating
# wrappers. The playback service owns CEC pause and resume transitions.

CEC_TV_ADDR = cec_controller.CEC_TV_ADDR

_CEC_MONITOR_THREAD: threading.Thread | None = None
_CEC_MONITOR_STOP = threading.Event()
_CEC_LAST_STANDBY = 0.0  # Legacy diagnostic seam for controller replay tools.
_CEC_CONTROLLER_PROC: subprocess.Popen | None = None
_CEC_CONTROLLER_LOCK = threading.RLock()
_CEC_CONTROLLER_WRITE_LOCK = threading.Lock()
_CEC_CONTROLLER_STATUS: dict[str, Any] = cec_controller.default_controller_status()
_CEC_AVAILABILITY_STATUS: dict[str, Any] = cec_controller.default_availability_status()

CEC_OPCODE_STANDBY = cec_controller.CEC_OPCODE_STANDBY
CEC_OPCODE_ROUTING_CHANGE = cec_controller.CEC_OPCODE_ROUTING_CHANGE
CEC_OPCODE_ROUTING_INFORMATION = cec_controller.CEC_OPCODE_ROUTING_INFORMATION
CEC_OPCODE_ACTIVE_SOURCE = cec_controller.CEC_OPCODE_ACTIVE_SOURCE
CEC_OPCODE_SET_STREAM_PATH = cec_controller.CEC_OPCODE_SET_STREAM_PATH
CEC_OPCODE_REPORT_POWER_STATUS = cec_controller.CEC_OPCODE_REPORT_POWER_STATUS
CEC_MONITOR_LOG_LEVEL = cec_controller.CEC_MONITOR_LOG_LEVEL


def _cec_get_settings() -> dict[str, Any]:
    return getattr(state, "get_settings", lambda: {})()


def _setting_enabled(name: str, default: bool) -> bool:
    return cec_controller.setting_enabled(name, default, get_settings=_cec_get_settings)


def _env_enabled(name: str, default: bool = False) -> bool:
    return cec_controller.env_enabled(name, default)


def _env_any_flag(names: tuple[str, ...]) -> bool | None:
    return cec_controller.env_any_flag(names)


def _setting_or_env_enabled(
    setting_name: str, env_name: str | tuple[str, ...], default: bool = False
) -> bool:
    return cec_controller.setting_or_env_enabled(
        setting_name, env_name, default, get_settings=_cec_get_settings
    )


def _notify_jellyfin_progress_from_cec(now: dict | None) -> None:
    """Best-effort async Jellyfin progress report on CEC pause/resume."""
    if not isinstance(now, dict) or not now.get("jellyfin_item_id"):
        return

    def _run() -> None:
        try:
            jellyfin_receiver.send_progress_once()
        except Exception:
            pass

    try:
        threading.Thread(
            target=_run,
            daemon=True,
            name="relaytv-jellyfin-cec-progress",
        ).start()
    except Exception:
        pass


def _cec_notify_timelines(
    now: dict[str, Any] | None,
    playback_state: str,
    pos: float | None = None,
) -> None:
    """Emit best-effort Plex/Jellyfin timeline hints outside MPV_LOCK."""
    _emit_plex_timeline_from_now(now, playback_state, position_sec=pos)
    _notify_jellyfin_progress_from_cec(now)


def _apply_cec_event(event: cec_events.CecEvent) -> None:
    from . import playback_service

    if cec_monitor_enabled():
        playback_service.apply_cec_event(event)


# The reader samples counters without waiting on a playback lock. The consumer
# verifies both under their respective locks before it can commit.
_CEC_EVENTS = cec_events.CecEvents(
    lambda: (_PLAYBACK_INTENT, state.SESSION_CONTROL_REVISION), _apply_cec_event
)


def _set_cec_controller_proc(proc: subprocess.Popen | None) -> None:
    global _CEC_CONTROLLER_PROC
    _CEC_CONTROLLER_PROC = proc


def _set_cec_monitor_thread(thread: threading.Thread | None) -> None:
    global _CEC_MONITOR_THREAD
    _CEC_MONITOR_THREAD = thread


def _reset_cec_connection() -> None:
    _CEC_EVENTS.reset()
    cec_remote.reset()
    cec_automation.worker.reset()


def _cec_bindings(
    *, intent_current: Callable[[], bool] | None = None
) -> cec_controller.CecRuntimeBindings:
    return cec_controller.CecRuntimeBindings(
        controller_lock=_CEC_CONTROLLER_LOCK,
        write_lock=_CEC_CONTROLLER_WRITE_LOCK,
        monitor_stop=_CEC_MONITOR_STOP,
        controller_status=_CEC_CONTROLLER_STATUS,
        availability_status=_CEC_AVAILABILITY_STATUS,
        get_proc=lambda: _CEC_CONTROLLER_PROC,
        set_proc=_set_cec_controller_proc,
        get_monitor_thread=lambda: _CEC_MONITOR_THREAD,
        set_monitor_thread=_set_cec_monitor_thread,
        get_settings=_cec_get_settings,
        get_tv_addr=lambda: CEC_TV_ADDR,
        get_monitor_log_level=lambda: CEC_MONITOR_LOG_LEVEL,
        run_subprocess=lambda *a, **kw: subprocess.run(*a, **kw),
        popen_subprocess=lambda *a, **kw: subprocess.Popen(*a, **kw),
        probe_status=lambda force=False: cec_probe_status(force=force),
        start_monitor=lambda: start_cec_monitor(),
        send_cmds=lambda cmds: cec_send(cmds),
        on_tv_state=lambda **kw: state.update_tv_state(**kw),
        on_playback_event=_CEC_EVENTS.submit,
        reset_playback_events=_reset_cec_connection,
        on_remote_key=cec_remote.submit,
        intent_current=intent_current,
    )


def _normalize_phys_value(val: object) -> str | None:
    return cec_controller.normalize_phys_value(val)


def _our_phys_addr() -> str | None:
    return cec_controller.our_phys_addr(_cec_bindings())


def _detect_phys_addr_line(line: str) -> str | None:
    return cec_controller.detect_phys_addr_line(line)


def _parse_cec_traffic(line: str) -> tuple[str, list[str]] | None:
    return cec_controller.parse_cec_traffic(line)


def _normalize_phys_addr(a: str, b: str) -> str:
    return cec_controller.normalize_phys_addr(a, b)


def cec_enabled(request_flag: bool | None = None) -> bool:
    return cec_controller.cec_enabled(_cec_bindings(), request_flag)


def cec_auto_on_switch(request_flag: bool | None = None) -> bool:
    return cec_controller.cec_auto_on_switch(_cec_bindings(), request_flag)


def cec_monitor_enabled() -> bool:
    return cec_controller.cec_monitor_enabled(_cec_bindings())


def _cec_device_nodes() -> list[str]:
    return cec_controller.cec_device_nodes()


def cec_probe_status(force: bool = False) -> dict[str, Any]:
    return cec_controller.cec_probe_status(_cec_bindings(), force=force)


def cec_available() -> bool:
    """Best-effort: return True if cec-client and adapter access look usable."""
    return bool(cec_probe_status().get("available"))


def _update_cec_controller_status(**patch) -> None:
    cec_controller.update_controller_status(_cec_bindings(), **patch)


def cec_controller_status() -> dict[str, Any]:
    return cec_controller.cec_controller_status(_cec_bindings())


def _cec_controller_running() -> bool:
    return cec_controller.controller_running(_cec_bindings())


def _wait_for_cec_controller(timeout_sec: float = 2.0) -> bool:
    return cec_controller.wait_for_controller(_cec_bindings(), timeout_sec=timeout_sec)


def _cec_send_via_controller(cmds: str) -> bool:
    return cec_controller.send_via_controller(_cec_bindings(), cmds)


def _cec_send_one_shot(cmds: str) -> None:
    cec_controller.send_one_shot(_cec_bindings(), cmds)


def cec_send(cmds: str) -> None:
    """Send commands to cec-client stdin. Example cmds: "on 0\\nas\\n"."""
    cec_controller.cec_send(_cec_bindings(), cmds)


def tv_on_and_switch(
    *,
    wake: bool = True,
    switch: bool = True,
    intent_current: Callable[[], bool] | None = None,
) -> None:
    """Power on the TV (best-effort) and/or switch to this source."""
    cec_controller.tv_on_and_switch(
        _cec_bindings(intent_current=intent_current), wake=wake, switch=switch
    )


def maybe_take_over_tv(request: bool | None, *, intent: int) -> None:
    """Apply the same policy on fresh loads and explicit in-place resumes.

    Never wait for controller I/O while holding playback or intent locks.
    """
    if request is None or not cec_auto_on_switch(request):
        return
    settings = _cec_get_settings()
    mode = cec_policy.normalize_takeover_mode(settings.get("tv_takeover_mode"))
    if not cec_controller.setting_enabled("tv_takeover_enabled", True, get_settings=lambda: settings):
        decision = "disabled"
    else:
        decision = cec_policy.takeover_action(mode, state.get_tv_state(), _our_phys_addr())
    if not playback_intent_current(intent):
        return
    _update_cec_controller_status(
        last_decision=decision or "already_satisfied", last_decision_ts=time.time()
    )
    if decision in ("wake_and_switch", "wake_only", "switch_only"):
        tv_on_and_switch(
            wake=decision != "switch_only",
            switch=decision != "wake_only",
            intent_current=lambda: playback_intent_current(intent),
        )


def _pause_for_tv_standby() -> None:
    """Synchronous compatibility entry point for an addressed standby."""
    from . import playback_service

    playback_service.apply_cec_event(_CEC_EVENTS.capture("tv_standby"))


def _handle_tv_source_switch(phys: str, *, event: str) -> None:
    """Synchronous compatibility entry point through the same observation path."""
    from . import playback_service

    bindings = _cec_bindings()
    bindings.on_playback_event = lambda action: playback_service.apply_cec_event(
        _CEC_EVENTS.capture(action)
    )
    cec_controller.handle_tv_source_switch(bindings, phys, event=event)


def _cec_monitor_loop() -> None:
    """Keep CEC workers scoped to the lifetime of this monitor."""
    _CEC_EVENTS.start()
    try:
        cec_remote.start()
        cec_automation.worker.start()
        cec_controller.monitor_loop(_cec_bindings())
    finally:
        cec_automation.worker.stop()
        cec_remote.stop()
        _CEC_EVENTS.stop()


def stop_cec_monitor() -> None:
    cec_controller.stop_cec_monitor(_cec_bindings())


def start_cec_monitor() -> None:
    """Start background CEC monitor thread if enabled and available."""
    cec_controller.start_cec_monitor(
        _cec_bindings(),
        loop_target=_cec_monitor_loop,
        available_fn=cec_available,
    )


class _OwnerTrackingLock:
    """Non-reentrant Lock wrapper that records its current owner thread."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._owner: int | None = None

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        acquired = (
            self._lock.acquire(blocking)
            if timeout == -1
            else self._lock.acquire(blocking, timeout)
        )
        if acquired:
            self._owner = threading.get_ident()
        return acquired

    def release(self) -> None:
        self._owner = None
        self._lock.release()

    def locked(self) -> bool:
        return self._lock.locked()

    def owned_by_current_thread(self) -> bool:
        return self._owner == threading.get_ident() and self._lock.locked()

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.release()


# ==================# MPV + IPC
# ==================
MPV_PROC: subprocess.Popen | None = None
MPV_LOCK = _OwnerTrackingLock()

# --- playback intent ---------------------------------------------------------
#
# Resolving a URL takes seconds and deliberately runs outside MPV_LOCK, so a
# newer Play can supersede a slow older one. Nothing tracked *which* play was
# still wanted, though, so whichever resolve finished last won: a Play issued
# during a slow resolve could be overwritten by the older one, and a Stop
# issued during a resolve was undone the moment that resolve completed —
# playback restarting seconds after the user stopped it.
#
# Every play claims a generation before it resolves. Terminal transitions
# claim one too, which retires whatever is in flight. Ownership is rechecked
# before each irreversible effect: loading media into mpv, publishing the
# relay, inserting history, and writing session state.
_INTENT_LOCK = threading.Lock()
_PLAYBACK_INTENT = 0
_PLAYBACK_LOAD_STARTED_INTENT: int | None = None
_PLAYBACK_INFLIGHT_LOAD_INTENT: int = 0
_PLAYBACK_ACTIVE_INTENTS: set[int] = set()
_ACTIVE_PLAY_TARGET_URLS: dict[int, str] = {}
_PLAYBACK_PUBLISHED_INTENT: int | None = None
_PENDING_PLAYBACK_START: tuple[tuple, float] | None = None
_QUEUE_HANDOFF_LOCK = threading.Lock()
_QUEUE_HANDOFFS = 0


def _canonical_play_target_url(item_or_text: object) -> str:
    raw = ""
    if isinstance(item_or_text, dict):
        raw = str(item_or_text.get("url") or "").strip()
    elif item_or_text is not None:
        raw = extract_first_url(str(item_or_text)) or str(item_or_text).strip()
    return normalize_shared_url(raw) if raw else ""


def _mpv_format_loadfile_opt(name: str, value: object) -> str:
    """Format an mpv ``loadfile`` per-file option without comma/quote injection."""
    text = str(value or "")
    if any(ch in text for ch in (",", ";", '"', "'", "%", "\n", "\r", "\t", " ")):
        raw_len = len(text.encode("utf-8"))
        return f"{name}=%{raw_len}%{text}"
    return f"{name}={text}"


def _mpv_unwrap_loadfile_opt_value(raw: str) -> str:
    """Unwrap mpv's ``%<byte_len>%<value>`` prefix when present."""
    if raw.startswith("%"):
        sep = raw.find("%", 1)
        if sep > 1 and raw[1:sep].isdigit():
            byte_len = int(raw[1:sep])
            rest_bytes = raw[sep + 1 :].encode("utf-8")
            return rest_bytes[:byte_len].decode("utf-8", "replace")
    return raw


def _parse_mpv_loadfile_opts(option_arg: str) -> list[tuple[str, str]] | None:
    """Parse comma-separated mpv ``loadfile`` options honoring ``%<byte_len>%`` spans."""
    data = str(option_arg or "").encode("utf-8")
    if not data:
        return []
    pairs: list[tuple[str, str]] = []
    idx = 0
    n = len(data)
    while idx < n:
        eq = data.find(b"=", idx)
        comma_before = data.find(b",", idx)
        if eq <= idx or (0 <= comma_before < eq):
            return None
        key = data[idx:eq].decode("utf-8", "replace").strip()
        if not key:
            return None
        val_start = eq + 1
        if val_start < n and data[val_start : val_start + 1] == b"%":
            pct2 = data.find(b"%", val_start + 1)
            if pct2 > val_start + 1 and data[val_start + 1 : pct2].isdigit():
                byte_len = int(data[val_start + 1 : pct2].decode("ascii"))
                content_start = pct2 + 1
                content_end = content_start + byte_len
                if content_end > n:
                    return None
                val = data[content_start:content_end].decode("utf-8", "replace")
                idx = content_end
                if idx < n:
                    if data[idx : idx + 1] != b",":
                        return None
                    idx += 1
                    if idx == n:
                        return None
                pairs.append((key, val))
                continue
        next_comma = data.find(b",", val_start)
        if next_comma == -1:
            val = data[val_start:].decode("utf-8", "replace")
            pairs.append((key, val))
            idx = n
        else:
            val = data[val_start:next_comma].decode("utf-8", "replace")
            pairs.append((key, val))
            idx = next_comma + 1
            if idx == n:
                return None
    return pairs


def claim_playback_intent(*, _for_startup_restore: bool = False) -> int:
    """Reserve the newest playback intent, retiring any older unresolved one."""
    global _PLAYBACK_INTENT, _SESSION_RESTORE_ATTEMPTED, _SESSION_RESTORE_JF_AUTH_WAIT_STARTED
    with _INTENT_LOCK:
        if not _for_startup_restore:
            _SESSION_RESTORE_ATTEMPTED = True
            _SESSION_RESTORE_JF_AUTH_WAIT_STARTED = None
        _PLAYBACK_INTENT += 1
        return _PLAYBACK_INTENT


def playback_intent_current(intent: int) -> bool:
    """Return True while ``intent`` is still the newest claimed play."""
    with _INTENT_LOCK:
        return intent == _PLAYBACK_INTENT


def retire_playback_intent_if_current(intent: int, *, before_load_only: bool = False) -> bool:
    """Cancel one asynchronous owner without retiring an unrelated newer play."""
    global _PLAYBACK_INTENT
    with _INTENT_LOCK:
        if intent != _PLAYBACK_INTENT or (
            before_load_only and _PLAYBACK_LOAD_STARTED_INTENT == intent
        ):
            return False
        _PLAYBACK_INTENT += 1
        if before_load_only:
            # A playlist can give up its reservation before entering play_item.
            _rearm_retained_playback_start(intent)
        return True


def playback_intent_loading(intent: int) -> bool:
    with _INTENT_LOCK:
        return intent == _PLAYBACK_INTENT and _PLAYBACK_LOAD_STARTED_INTENT == intent


def playback_any_intent_loading() -> bool:
    with _INTENT_LOCK:
        return (
            _PLAYBACK_INFLIGHT_LOAD_INTENT != 0
            and _PLAYBACK_INFLIGHT_LOAD_INTENT == _PLAYBACK_INTENT
        )


def playback_any_intent_active() -> bool:
    with _INTENT_LOCK:
        return _PLAYBACK_INTENT in _PLAYBACK_ACTIVE_INTENTS


@contextmanager
def playback_queue_handoff():
    """Keep the session busy from before dequeue through play or rollback."""
    # /queue/play can overlap another selection or an advance. Serialize only
    # counter changes so a finishing request cannot clear another's guard.
    global _QUEUE_HANDOFFS
    with _QUEUE_HANDOFF_LOCK:
        _QUEUE_HANDOFFS += 1
    try:
        yield
    finally:
        with _QUEUE_HANDOFF_LOCK:
            _QUEUE_HANDOFFS -= 1


def playback_queue_handoff_active() -> bool:
    """Read without locking for the CEC writer's final idle check."""
    return _QUEUE_HANDOFFS > 0


def _begin_playback_load(intent: int) -> bool:
    global _PLAYBACK_LOAD_STARTED_INTENT, _PLAYBACK_INFLIGHT_LOAD_INTENT
    with _INTENT_LOCK:
        if intent != _PLAYBACK_INTENT:
            return False
        _PLAYBACK_LOAD_STARTED_INTENT = intent
        _PLAYBACK_INFLIGHT_LOAD_INTENT = intent
        return True


def _end_playback_load(intent: int) -> None:
    global _PLAYBACK_INFLIGHT_LOAD_INTENT
    with _INTENT_LOCK:
        if _PLAYBACK_INFLIGHT_LOAD_INTENT == intent:
            _PLAYBACK_INFLIGHT_LOAD_INTENT = 0


def has_uncommitted_playback_load() -> bool:
    with _INTENT_LOCK:
        return (
            _PLAYBACK_LOAD_STARTED_INTENT is not None
            and _PLAYBACK_LOAD_STARTED_INTENT != _PLAYBACK_PUBLISHED_INTENT
        )


def clear_uncommitted_playback_load(expected_intent: int | None = None) -> None:
    global _PLAYBACK_LOAD_STARTED_INTENT, _PLAYBACK_INFLIGHT_LOAD_INTENT, _PLAYBACK_PUBLISHED_INTENT
    with _INTENT_LOCK:
        if expected_intent is not None and expected_intent != _PLAYBACK_INTENT:
            return
        _PLAYBACK_LOAD_STARTED_INTENT = None
        _PLAYBACK_INFLIGHT_LOAD_INTENT = 0
        _PLAYBACK_PUBLISHED_INTENT = None


def run_if_playback_intent_current(
    intent: int,
    effect: Callable[[], None],
    *,
    mark_published: bool = False,
) -> bool:
    global _PLAYBACK_PUBLISHED_INTENT
    with _INTENT_LOCK:
        if intent != _PLAYBACK_INTENT:
            return False
        if mark_published:
            _PLAYBACK_PUBLISHED_INTENT = intent
        effect()
        return True


def current_playback_intent() -> int:
    with _INTENT_LOCK:
        return _PLAYBACK_INTENT


def apply_playback_intent(intent: int, effect: Callable[[], None]) -> bool:
    """Apply local track/metadata changes only to the captured playback.

    Match the load path's MPV -> intent lock order. The effect must be bounded
    local control work: no media resolution, polling, or new playback intent.
    """
    with MPV_LOCK, _INTENT_LOCK:
        if intent != _PLAYBACK_INTENT:
            return False
        effect()
        return True


def finish_playback_intent(intent: int, effect: Callable[[], None]) -> bool:
    """Retire and finish only the captured generation, as one owned effect.

    Caller holds MPV_LOCK first, matching the load path's lock order. The
    callback may stop the local runtime, but must not resolve media, perform
    peer I/O, or call another intent-claiming transition.
    """
    global _PLAYBACK_INTENT
    with _INTENT_LOCK:
        if intent != _PLAYBACK_INTENT:
            return False
        _PLAYBACK_INTENT += 1
        effect()
        return True


def _capture_startup_restore_baseline_intent() -> int | None:
    """Atomically read startup-restore eligibility and current playback intent."""
    with _INTENT_LOCK:
        if _SESSION_RESTORE_ATTEMPTED:
            return None
        sess = str(getattr(state, "SESSION_STATE", "idle") or "idle").strip().lower()
        now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
        if not (sess in ("playing", "paused") and now):
            return None
        return _PLAYBACK_INTENT


def _claim_playback_intent_if_current(expected_intent: int) -> int | None:
    """Atomically claim a new playback intent only if ``expected_intent`` is still current."""
    global _PLAYBACK_INTENT
    with _INTENT_LOCK:
        if _PLAYBACK_INTENT != expected_intent:
            return None
        _PLAYBACK_INTENT += 1
        return _PLAYBACK_INTENT


def retire_playback_intents(reason: str = "") -> int:
    """Retire every unresolved play. Called by Stop, Close, and resume-clear.

    Returns the new generation, which no in-flight play owns, so each will
    abandon itself at its next ownership check.
    """
    global _SESSION_RESTORE_ATTEMPTED, _SESSION_RESTORE_JF_AUTH_WAIT_STARTED
    _SESSION_RESTORE_ATTEMPTED = True
    _SESSION_RESTORE_JF_AUTH_WAIT_STARTED = None
    intent = claim_playback_intent()
    debug_log(
        "player", f"playback_intents_retired reason={reason or 'unspecified'} intent={intent}"
    )
    return intent


def retire_playback_intents_for_close(
    expected_intent: int | None,
) -> tuple[int | None, dict | None, bool] | None:
    """Snapshot and retire atomically with respect to Play publication.

    None means a newer command won. A closed item can coexist with a new,
    still resolving Play: retire that Play but keep the old resume point.
    """
    global _PLAYBACK_INTENT, _SESSION_RESTORE_ATTEMPTED, _SESSION_RESTORE_JF_AUTH_WAIT_STARTED
    with _INTENT_LOCK, state.SESSION_LOCK:
        if expected_intent is not None and expected_intent != _PLAYBACK_INTENT:
            return None
        now = dict(state.NOW_PLAYING) if isinstance(state.NOW_PLAYING, dict) else None
        closed = state.SESSION_STATE == "closed" and now is not None
        pending = _PLAYBACK_INTENT in _PLAYBACK_ACTIVE_INTENTS or (
            _PLAYBACK_INFLIGHT_LOAD_INTENT != 0 and _PLAYBACK_INFLIGHT_LOAD_INTENT == _PLAYBACK_INTENT
        )
        if closed and not pending:
            return None, now, True
        _SESSION_RESTORE_ATTEMPTED = True
        _SESSION_RESTORE_JF_AUTH_WAIT_STARTED = None
        _PLAYBACK_INTENT += 1
        return _PLAYBACK_INTENT, now, closed


class _PlaybackPreflightError(HTTPException):
    """A prepared stream must be released after unwinding the load lock."""


class _PlaybackSuperseded(Exception):
    """Raised inside play_item when a newer intent has taken over."""


PlaybackSupersededError = _PlaybackSuperseded

IPC_PATH = os.getenv("MPV_IPC_PATH", "/tmp/mpv.sock")
_DRM_NOTIFY_SCRIPT = os.path.join(
    os.path.dirname(__file__), "static", "overlay", "relaytv_notify.lua"
)
_DISMISS_SCRIPT = os.path.join(os.path.dirname(__file__), "static", "overlay", "relaytv_dismiss.lua")
_DISMISS_DIRS: dict[str, tempfile.TemporaryDirectory] = {}
_IDLE_BROWSER_PROFILE: tempfile.TemporaryDirectory | None = None
_DRM_TOAST_FIELDS = ("title", "text", "duration_ms", "level", "icon", "position", "dir", "locale")
SPLASH_PROC: subprocess.Popen | None = None
SPLASH_LOCK = threading.Lock()
_SPLASH_IPC_DIR: tempfile.TemporaryDirectory | None = None
IDLE_BROWSER_PROC: subprocess.Popen | None = None
QT_SHELL_PROC: subprocess.Popen | None = None
QT_SHELL_LOCK = threading.RLock()
_DRM_QT_OWNER_KMS: tuple[str, str] | None = None
_DRM_QT_ATTEMPT_KMS: tuple[str, str] | None = None
_AUTO_AUDIO_DEVICE_CACHE: str | None = None
_MPV_UPNEXT_LOCK = threading.Lock()
_MPV_UPNEXT_RECONCILE_LOCK = threading.Lock()
_MPV_UPNEXT_PENDING = False
_MPV_UPNEXT_ARMED_ID = ""
_MPV_UPNEXT_ARMED_URL = ""
_MPV_UPNEXT_ARMED_AT = 0.0
_MPV_PROCESS_START_OPTION_ACTIVE = False
_QUEUE_PREFETCH_LOCK = threading.Lock()
_QUEUE_PREFETCH_INFLIGHT: set[str] = set()
_QUEUE_METADATA_PREFETCH_LOCK = threading.Lock()
_QUEUE_METADATA_PREFETCH_INFLIGHT: set[str] = set()
_MPV_PROP_CACHE_LOCK = threading.Lock()
_MPV_PROP_CACHE_TS = 0.0
_MPV_PROP_CACHE: dict[str, Any] = {}
_MPV_PROP_KEY_TS: dict[str, float] = {}
_QT_EXTERNAL_RUNTIME_LOCK = threading.Lock()
_QT_EXTERNAL_RUNTIME_STATE: dict[str, object] = {
    "last_launch_ts": 0.0,
    "fallback_to_x11": False,
    "fallback_reason": "",
    "mode_args": [],
    "video_health_last_ok": None,
    "video_health_last_ts": 0.0,
    "video_health_fail_count": 0,
}
_QT_SHELL_SUPERVISOR_LOCK = threading.Lock()
_QT_SHELL_SUPERVISOR_STATE: dict[str, object] = {
    "enabled": True,
    "running": False,
    "display_ready": False,
    "display_ready_since": 0.0,
    "last_check_ts": 0.0,
    "last_action": "",
    "last_reason": "",
    "last_restart_ts": 0.0,
    "restart_count": 0,
}


def _is_arm_arch() -> bool:
    return mpv_ipc.is_arm_arch()


def _mpv_ipc_retry_count() -> int:
    return mpv_ipc.mpv_ipc_retry_count(is_arm_arch_fn=_is_arm_arch)


def _mpv_ipc_retry_backoff_sec() -> float:
    return mpv_ipc.mpv_ipc_retry_backoff_sec(is_arm_arch_fn=_is_arm_arch)


def _mpv_poll_cache_ttl_sec() -> float:
    return mpv_ipc.mpv_poll_cache_ttl_sec(is_arm_arch_fn=_is_arm_arch)


def _mpv_poll_cache_stale_sec() -> float:
    return mpv_ipc.mpv_poll_cache_stale_sec(is_arm_arch_fn=_is_arm_arch)


def _mpv_poll_ipc_timeout_sec() -> float:
    return mpv_ipc.mpv_poll_ipc_timeout_sec(is_arm_arch_fn=_is_arm_arch)


_MPV_MEDIA_PROP_KEYS = mpv_ipc.MPV_MEDIA_PROP_KEYS


def _mpv_cache_invalidate() -> None:
    global _MPV_PROP_CACHE_TS
    with _MPV_PROP_CACHE_LOCK:
        _MPV_PROP_CACHE.clear()
        _MPV_PROP_KEY_TS.clear()
        _MPV_PROP_CACHE_TS = 0.0


def _mpv_cache_clear_media_state() -> None:
    """Drop per-item properties so a buffering stream never inherits outgoing media."""
    mpv_ipc.cache_clear_media_state(
        _MPV_PROP_CACHE,
        _MPV_PROP_KEY_TS,
        lock=_MPV_PROP_CACHE_LOCK,
    )


def _mpv_cache_update(values: dict[str, Any], *, invalidate_tracks: bool = False) -> None:
    global _MPV_PROP_CACHE_TS, _MPV_PROP_CACHE, _MPV_PROP_KEY_TS
    if not isinstance(values, dict) or not values:
        return
    with _MPV_PROP_CACHE_LOCK:
        merged, merged_ts, now = mpv_ipc.cache_merge_update(
            _MPV_PROP_CACHE, _MPV_PROP_KEY_TS, values
        )
        if invalidate_tracks:
            merged.pop("track-list", None)
            merged_ts.pop("track-list", None)
        _MPV_PROP_CACHE = merged
        _MPV_PROP_KEY_TS = merged_ts
        _MPV_PROP_CACHE_TS = now


def _mpv_cache_get_many(
    props: list[str], max_age_sec: float, project_playback: bool = False
) -> dict[str, Any]:
    if not props or max_age_sec <= 0:
        return {}
    with _MPV_PROP_CACHE_LOCK:
        cache_ts = float(_MPV_PROP_CACHE_TS or 0.0)
        snap = dict(_MPV_PROP_CACHE)
        snap_ts = dict(_MPV_PROP_KEY_TS)
    return mpv_ipc.cache_get_many_from_snapshot(
        snap,
        snap_ts,
        cache_ts,
        props,
        max_age_sec,
        project_playback=project_playback,
    )


def _mpv_cache_get(prop: str, max_age_sec: float):
    key = str(prop or "").strip()
    if not key:
        return None
    got = _mpv_cache_get_many([key], max_age_sec=max_age_sec, project_playback=(key == "time-pos"))
    if key in got:
        return got.get(key)
    return None


def splash_enabled() -> bool:
    return os.getenv("RELAYTV_SPLASH", "1").strip().lower() in ("1", "true", "yes", "on")


def splash_image_path() -> str:
    explicit = (os.getenv("RELAYTV_SPLASH_IMAGE") or "").strip()
    if explicit:
        return explicit

    module_brand = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "static", "brand", "splash.png")
    )
    candidates = (
        module_brand,
        "/app/relaytv_app/static/brand/splash.png",
        "/data/assets/splash.png",
    )
    for path in candidates:
        if path and os.path.exists(path):
            return path

    # Keep stable fallback path for diagnostics when no candidate exists.
    return module_brand


def _splash_process_running() -> bool:
    global SPLASH_PROC
    return SPLASH_PROC is not None and SPLASH_PROC.poll() is None


def _splash_video_mode() -> str:
    settings = getattr(state, "get_settings", lambda: {})()
    return (
        (
            (settings.get("video_mode"))
            or runtime_config.snapshot().raw("RELAYTV_VIDEO_MODE", "auto")
            or "auto"
        )
        .strip()
        .lower()
    )


def _notification_process() -> subprocess.Popen | None:
    # Snapshot references before the nonblocking child-exit check. Never query
    # mpv properties (including pause) or wait for a process lock from status.
    for proc in (MPV_PROC, SPLASH_PROC):
        if proc is not None and proc.poll() is None:
            return proc
    return None


def _drm_mode_for_process(proc: subprocess.Popen | None) -> bool:
    runtime = os.getenv("RELAYTV_MODE", "").strip().lower()
    if runtime in ("headless", "headless-remote") or _qt_shell_backend_enabled():
        return False
    mode = _splash_video_mode()
    if mode == "headless":
        return False
    if proc is not None:
        # Both auto and explicit DRM launches can fall back to desktop mpv.
        return "--gpu-context=drm" in getattr(proc, "args", ())
    return mode == "drm" or (mode == "auto" and runtime == "drm")


def drm_notification_mode() -> bool:
    """Whether notifications belong to classic DRM mpv, even while idle."""
    return _drm_mode_for_process(_notification_process())


def _drm_notification_target() -> tuple[subprocess.Popen, str] | None:
    proc = _notification_process()
    if proc is None or not _drm_mode_for_process(proc):
        return None
    if proc is MPV_PROC:
        if state.SESSION_STATE not in ("playing", "paused"):
            return None
        path = IPC_PATH
    else:
        directory = _SPLASH_IPC_DIR
        if (
            proc is not SPLASH_PROC
            or directory is None
            or not splash_enabled()
            or not _idle_dashboard_enabled()
            or not _idle_notifications_enabled()
        ):
            return None
        path = os.path.join(directory.name, "mpv.sock")
    if (
        f"--script={_DRM_NOTIFY_SCRIPT}" not in proc.args
        or f"--input-ipc-server={path}" not in proc.args
    ):
        return None
    try:
        if stat.S_ISSOCK(os.stat(path).st_mode):
            return proc, path
    except OSError:
        pass
    return None


def drm_notification_ready() -> bool:
    """Cheap readiness hint. Only delivery connects to the socket."""
    return _drm_notification_target() is not None


def send_drm_toast(payload: dict) -> bool:
    """Send one targeted message to the current DRM player without retrying."""
    target = _drm_notification_target()
    if target is None:
        return False
    proc, path = target
    toast = {key: payload[key] for key in _DRM_TOAST_FIELDS if key in payload}
    bitmap = payload.get("bitmap")
    if isinstance(bitmap, dict):
        filename = bitmap.get("path")
        w, h = bitmap.get("w"), bitmap.get("h")
        if (
            isinstance(filename, str)
            and os.path.isabs(filename)
            and not filename.startswith("//")
            and type(w) is int and w > 0
            and type(h) is int and h > 0
        ):
            toast["bitmap"] = {"path": filename, "w": w, "h": h}
    try:
        message = json.dumps(toast, ensure_ascii=False, allow_nan=False)
        result = mpv_ipc.mpv_ipc_request(
            path,
            {"command": ["script-message-to", "relaytv_notify", "toast", message]},
            timeout=0.25,
            attempts=1,
            expected_pid=proc.pid,
        )
    except (HTTPException, OSError, TypeError, ValueError):
        return False
    return result.get("error") == "success" and _drm_notification_target() == target


def _idle_browser_process_running() -> bool:
    global IDLE_BROWSER_PROC
    return IDLE_BROWSER_PROC is not None and IDLE_BROWSER_PROC.poll() is None


def _qt_shell_backend_enabled() -> bool:
    if _drm_qt_enabled():
        return True
    configured = (os.getenv("RELAYTV_PLAYER_BACKEND") or "").strip().lower()
    if configured in ("qt", "qt-shell", "qtshell"):
        return True
    if configured in ("mpv", "classic"):
        return False
    # Default policy: use Qt when a display session is available.
    return _has_x11_display() or _has_wayland_display()


def qt_shell_backend_enabled() -> bool:
    return _qt_shell_backend_enabled()


def _host_session_type() -> str:
    return (
        (os.getenv("RELAYTV_HOST_SESSION_TYPE") or os.getenv("XDG_SESSION_TYPE") or "")
        .strip()
        .lower()
    )


def qt_runtime_mode_configured() -> str:
    """Configured Qt playback mode: auto | embed | external_mpv."""
    raw = (os.getenv("RELAYTV_QT_RUNTIME_MODE") or "auto").strip().lower()
    if raw in (
        "external",
        "external_mpv",
        "external-mpv",
        "qt_external_mpv",
        "qt-wayland-external",
    ):
        return "external_mpv"
    if raw in ("embed", "embedded", "qt_shell", "qt-shell"):
        return "embed"
    return "auto"


def qt_runtime_mode_effective() -> str:
    """Effective Qt playback mode used by start_mpv."""
    if _drm_qt_enabled():
        return "embed"
    configured = qt_runtime_mode_configured()
    if configured != "auto":
        return configured
    if _host_session_type() == "wayland":
        return "external_mpv"
    return "embed"


def _qt_runtime_uses_external_mpv() -> bool:
    return _qt_shell_backend_enabled() and qt_runtime_mode_effective() == "external_mpv"


def _qt_shell_running() -> bool:
    global QT_SHELL_PROC
    with QT_SHELL_LOCK:
        if QT_SHELL_PROC is None:
            return False
        if QT_SHELL_PROC.poll() is None:
            return True
        _clear_dismiss_file("qt_shell")
        return False


def _qt_shell_supervisor_enabled() -> bool:
    raw = (os.getenv("RELAYTV_QT_SHELL_SUPERVISOR") or "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _qt_shell_supervisor_set(**updates: object) -> None:
    with _QT_SHELL_SUPERVISOR_LOCK:
        _QT_SHELL_SUPERVISOR_STATE.update(updates)


def qt_shell_supervisor_state() -> dict[str, object]:
    with _QT_SHELL_SUPERVISOR_LOCK:
        return dict(_QT_SHELL_SUPERVISOR_STATE)


def _qt_external_mpv_running() -> bool:
    global MPV_PROC
    if MPV_PROC is None:
        return False
    try:
        if MPV_PROC.poll() is not None:
            return False
    except Exception:
        return False
    return True


def _cleanup_ipc_socket() -> None:
    """Best-effort cleanup for stale mpv IPC socket path."""
    try:
        if os.path.exists(IPC_PATH):
            os.remove(IPC_PATH)
    except Exception:
        pass


def _dismiss_url() -> str:
    return f"http://127.0.0.1:{config.server_port()}/x11/overlay/dismiss"


def _clear_dismiss_file(owner: str) -> None:
    if owner == "qt_shell":
        api_auth.revoke_shell_tokens()
    else:
        api_auth.revoke_dismiss_token(owner)
    directory = _DISMISS_DIRS.pop(owner, None)
    if directory is not None:
        directory.cleanup()


def _issue_display_files(owner: str) -> tuple[str, ...]:
    """Called under the owner's launch lock. Only the filename goes in argv."""
    _clear_dismiss_file(owner)
    directory = tempfile.TemporaryDirectory(prefix="relaytv-dismiss-", ignore_cleanup_errors=True)
    _DISMISS_DIRS[owner] = directory
    try:
        tokens = (
            api_auth.issue_shell_tokens() if owner == "qt_shell"
            else (api_auth.issue_dismiss_token(owner),)
        )
        paths = []
        for token in tokens:
            with tempfile.NamedTemporaryFile(dir=directory.name, delete=False) as token_file:
                token_file.write(token.encode("ascii"))
                paths.append(token_file.name)
        return tuple(paths)
    except Exception:
        _clear_dismiss_file(owner)
        raise


def _issue_dismiss_file(owner: str) -> str:
    (path,) = _issue_display_files(owner)
    return path


def _stop_qt_shell() -> None:
    global QT_SHELL_PROC, MPV_PROC, _QT_SHELL_LAST_LAUNCH_MONOTONIC

    def _iter_qt_runtime_pids() -> list[int]:
        out: list[int] = []
        ipc_path = (os.getenv("MPV_IPC_PATH") or IPC_PATH or "").strip()
        ipc_token = f"--input-ipc-server={ipc_path}".lower() if ipc_path else "--input-ipc-server="
        try:
            self_pid_ns = os.readlink("/proc/self/ns/pid")
        except OSError:
            # /proc may expose a different container's player while denying
            # access to namespace links. Never guess ownership from argv.
            return []
        try:
            for name in os.listdir("/proc"):
                if not name.isdigit():
                    continue
                pid = int(name)
                if pid <= 1 or pid == os.getpid():
                    continue
                cmdline_path = f"/proc/{pid}/cmdline"
                try:
                    with open(cmdline_path, "rb") as fh:
                        raw = fh.read()
                except Exception:
                    continue
                if not raw:
                    continue
                text = raw.decode("utf-8", "ignore").replace("\x00", " ").strip().lower()
                is_qt_shell = "relaytv_app.qt_shell_app" in text
                is_mpv_ipc = (" mpv " in f" {text} ") and (ipc_token in text)
                if is_qt_shell or is_mpv_ipc:
                    try:
                        if os.readlink(f"/proc/{pid}/ns/pid") != self_pid_ns:
                            continue
                    except OSError:
                        continue
                    out.append(pid)
        except Exception:
            return []
        return sorted(set(out))

    def _signal_pids(pids: list[int], sig: int) -> None:
        for pid in pids:
            try:
                os.kill(int(pid), sig)
            except Exception:
                pass

    def _alive_pids(pids: list[int]) -> list[int]:
        live: list[int] = []
        for pid in pids:
            try:
                os.kill(int(pid), 0)
                live.append(int(pid))
            except Exception:
                pass
        return live

    with QT_SHELL_LOCK:
        _clear_dismiss_file("qt_shell")
        if _qt_shell_running():
            try:
                QT_SHELL_PROC.terminate()
                QT_SHELL_PROC.wait(timeout=3)
            except subprocess.TimeoutExpired:
                QT_SHELL_PROC.kill()
                try:
                    QT_SHELL_PROC.wait(timeout=1)
                except Exception:
                    pass
            except Exception:
                pass
        mpv_proc = MPV_PROC
        mpv_pid = getattr(mpv_proc, "pid", None) if mpv_proc is not None else None
        # EGLFS runs libmpv in the tracked child. Never signal unrelated
        # processes by command-line match or start a second display owner.
        if _drm_qt_enabled() and _qt_shell_running():
            raise RuntimeError("Previous EGLFS shell has not exited")
        orphan_pids = [] if _drm_qt_enabled() else _iter_qt_runtime_pids()
        if orphan_pids:
            _signal_pids(orphan_pids, signal.SIGTERM)
            deadline = time.monotonic() + 1.2
            while time.monotonic() < deadline:
                if mpv_proc is not None:
                    try:
                        mpv_proc.poll()
                    except Exception:
                        pass
                live = _alive_pids(orphan_pids)
                if not live:
                    break
                time.sleep(0.05)
            if mpv_proc is not None:
                try:
                    mpv_proc.poll()
                except Exception:
                    pass
            live = _alive_pids(orphan_pids)
            if live:
                _signal_pids(live, signal.SIGKILL)
        if mpv_proc is not None:
            try:
                mpv_killed = (isinstance(mpv_pid, int) and mpv_pid in orphan_pids) or (
                    mpv_proc.poll() is not None
                )
                if mpv_killed:
                    try:
                        mpv_proc.wait(timeout=0.2)
                    except Exception:
                        pass
                    if mpv_proc.poll() is not None and MPV_PROC is mpv_proc:
                        MPV_PROC = None
            except Exception:
                pass
        QT_SHELL_PROC = None
        _QT_SHELL_LAST_LAUNCH_MONOTONIC = 0.0
        _ACTIVE_HTTP_HEADERS.clear()
        _ACTIVE_YTDL_OVERRIDES.clear()
        _ACTIVE_LANG_OVERRIDES.clear()
        _clear_active_audio_volume_state()


def _drm_output_settings(settings: dict) -> tuple[str, str]:
    config = runtime_config.snapshot()
    return (
        normalize_drm_connector(
            settings.get("drm_connector") or config.raw("RELAYTV_DRM_CONNECTOR")
        ),
        normalize_drm_mode(settings.get("drm_mode") or config.raw("RELAYTV_DRM_MODE")),
    )


def _ensure_drm_qt_playback_shell() -> None:
    """Keep the same display owner unless the requested KMS output changed."""
    launched = None
    with QT_SHELL_LOCK:
        requested = _drm_output_settings(state.get_settings())
        if not _qt_shell_running() or _DRM_QT_OWNER_KMS != requested:
            if not _qt_shell_display_available():
                raise HTTPException(status_code=503, detail="KMS output unavailable")
            try:
                _start_qt_shell()
                launched = QT_SHELL_PROC
            except (OSError, RuntimeError) as exc:
                logger.warning("eglfs_playback_start_failed error=%s", exc)
                raise HTTPException(status_code=503, detail="EGLFS shell unavailable") from exc
    if not wait_for_ipc_ready(timeout=float(os.getenv("RELAYTV_MPV_STARTUP_TIMEOUT", "5"))):
        with QT_SHELL_LOCK:
            if launched is not None and QT_SHELL_PROC is launched:
                _stop_qt_shell()
        raise HTTPException(status_code=503, detail="EGLFS shell not ready")


def _pi_hls_height(settings: dict) -> int | None:
    if host_topology.pi_generation(override=os.getenv("RELAYTV_PI_GENERATION")) != 4:
        return None
    return min(
        video_profile.PI4_MAX_HEIGHT,
        ytdlp_format_policy._arm_default_quality_cap(),
        ytdlp_format_policy._target_cap(
            settings,
            {"display_cap_height": video_profile.playback_display_cap_height(settings)},
            "auto_profile",
        ),
    )


def _pi_hls_options(settings: dict) -> list[str]:
    """Select HLS tracks inside mpv without a second fetch of a private playlist."""
    cap = _pi_hls_height(settings)
    if cap is None:
        return []
    script = os.path.join(os.path.dirname(_DRM_NOTIFY_SCRIPT), "relaytv_pi_hls.lua")
    return [f"--script={script}", f"--script-opts-append=relaytv_pi_hls-height={cap}"]


def _start_qt_shell(
    stream_url: str | None = None,
    audio_url: str | None = None,
    start_pos: float | None = None,
    *,
    http_headers: dict[str, str] | None = None,
    ytdl_format_override: str | None = None,
    ytdl_raw_options_override: str | None = None,
) -> bool:
    global QT_SHELL_PROC, _QT_SHELL_SUPERVISOR_LAST_RESTART_MONOTONIC
    global _QT_SHELL_LAST_LAUNCH_MONOTONIC
    global _DRM_QT_OWNER_KMS, _DRM_QT_ATTEMPT_KMS
    settings = getattr(state, "get_settings", lambda: {})()
    shell_module = (os.getenv("RELAYTV_QT_SHELL_MODULE") or "relaytv_app.qt_shell_app").strip()
    if not shell_module:
        shell_module = "relaytv_app.qt_shell_app"
    elif importlib.util.find_spec(shell_module) is None:
        shell_module = "relaytv_app.qt_shell_app"
    overlay_url = (
        os.getenv("RELAYTV_QT_OVERLAY_URL") or "http://127.0.0.1:8787/x11/overlay"
    ).strip()
    try:
        parts = urlsplit(overlay_url)
        q = dict(parse_qsl(parts.query, keep_blank_values=True))
        q["ts"] = str(int(time.time() * 1000))
        overlay_url = urlunsplit(
            (parts.scheme, parts.netloc, parts.path, urlencode(q), parts.fragment)
        )
    except Exception:
        pass
    ipc_path = (os.getenv("MPV_IPC_PATH") or IPC_PATH).strip() or IPC_PATH
    audio_dev = _effective_audio_device(settings)
    startup_volume = _configured_start_volume()
    ytdl_enabled = _env_bool("RELAYTV_MPV_YTDL", True)
    provider_hint = _provider_hint_for_stream(stream_url or "", fallback_now_playing=True)
    sub_lang = _effective_sub_lang(settings, provider=provider_hint)
    audio_lang = _effective_audio_lang(settings, provider=provider_hint)
    if ytdl_enabled and stream_url and _should_force_ytdl_off(stream_url, provider_hint):
        ytdl_enabled = False
    ytdl_path = (os.getenv("RELAYTV_MPV_YTDL_PATH") or "yt-dlp").strip()
    ytdl_format = (
        str(ytdl_format_override).strip()
        if ytdl_format_override is not None
        else _effective_ytdl_format(settings, provider=provider_hint)
    )
    ytdl_raw_options = (
        str(ytdl_raw_options_override).strip()
        if ytdl_raw_options_override is not None
        else (os.getenv("RELAYTV_MPV_YTDL_RAW_OPTIONS") or "").strip()
    )
    args = [
        sys.executable,
        "-m",
        shell_module,
        f"--overlay-url={overlay_url}",
        f"--ipc-path={ipc_path}",
        f"--volume={startup_volume:g}",
        f"--ytdl-enabled={'1' if ytdl_enabled else '0'}",
        f"--ytdl-path={ytdl_path}",
    ]
    stream = (stream_url or "").strip()
    if stream:
        args.append(f"--stream={stream}")
    start_value = _mpv_start_option_value(start_pos)
    if start_value:
        args.append(f"--start={start_value}")
    if ytdl_format:
        args.append(f"--ytdl-format={ytdl_format}")
    if ytdl_raw_options:
        args.append(f"--ytdl-raw-options={ytdl_raw_options}")
    if audio_dev:
        args.append(f"--audio-device={audio_dev}")
    if sub_lang:
        # Already normalized: "no" here is Norwegian, never an off spelling.
        sub_off = sub_lang == "off"
        if not sub_off:
            formatted_sub = _format_mpv_lang_list(sub_lang)
            if formatted_sub:
                args.append(f"--sub-lang={formatted_sub}")
    if audio_lang:
        formatted_audio = _format_mpv_lang_list(audio_lang)
        if formatted_audio:
            args.append(f"--audio-lang={formatted_audio}")
    if audio_url:
        args.append(f"--audio={audio_url}")
    headers = http_headers or {}
    if headers.get("User-Agent"):
        args.append(f"--user-agent={headers['User-Agent']}")
    if headers.get("Referer"):
        args.append(f"--referrer={headers['Referer']}")
    if _env_bool("RELAYTV_DEBUG"):
        debug_log(
            "player",
            "qt-shell launch "
            f"module={shell_module} "
            f"stream_arg={bool(stream)} "
            f"ipc={ipc_path} "
            f"overlay={overlay_url}",
        )

    with QT_SHELL_LOCK:
        if _drm_qt_enabled():
            from .drm_qt import configure_kms

            # A deliberate output change can be applied immediately. Throttle
            # repeats of the same request even if discovery or spawning fails.
            kms = _drm_output_settings(settings)
            now = time.monotonic()
            if kms == _DRM_QT_ATTEMPT_KMS and not _qt_shell_supervisor_restart_allowed(
                now, "eglfs_start"
            ):
                raise HTTPException(status_code=503, detail="EGLFS shell restart pending")
            _DRM_QT_ATTEMPT_KMS = kms
            _QT_SHELL_SUPERVISOR_LAST_RESTART_MONOTONIC = now
            # Validate and prepare the new output before giving up the old one.
            launch_env = dict(os.environ)
            configure_kms(launch_env, settings)
        else:
            kms = None
            _stop_qt_shell()
            launch_env = dict(refresh_display_credentials(os.environ))
        mpv_options = video_profile.verified_mpv_options() + _pi_hls_options(settings)
        if mpv_options:
            base = launch_env.get("RELAYTV_QT_SHELL_MPV_ARGS", "").strip() or launch_env.get("MPV_ARGS", "")
            launch_env["RELAYTV_QT_SHELL_MPV_ARGS"] = (base + " " + shlex.join(mpv_options)).strip()
        if kms is not None:
            _stop_qt_shell()
        try:
            dismiss_file, control_file = _issue_display_files("qt_shell")
            args.extend([
                f"--dismiss-url={_dismiss_url()}",
                f"--dismiss-token-file={dismiss_file}",
                f"--control-token-file={control_file}",
            ])
            QT_SHELL_PROC = subprocess.Popen(args, env=display_child_env(launch_env))
            if QT_SHELL_PROC is not None and QT_SHELL_PROC.poll() is not None:
                if kms is not None:
                    raise RuntimeError("EGLFS shell exited during startup")
                _clear_dismiss_file("qt_shell")
                return False
            _QT_SHELL_LAST_LAUNCH_MONOTONIC = time.monotonic()
        except Exception:
            _clear_dismiss_file("qt_shell")
            raise
        _DRM_QT_OWNER_KMS = kms
        _record_startup_audio_volume_state(audio_dev, startup_volume)
        _record_startup_ytdl_format(ytdl_format)
    return False


def _qt_shell_resolve_prestop_enabled() -> bool:
    """Opt-in escape hatch for legacy x86 idle-shell pre-stop behavior."""
    if _drm_qt_enabled():
        return False
    raw = (os.getenv("RELAYTV_QT_RESOLVE_PRESTOP") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def _qt_external_mpv_mode_args(*, fallback_to_x11: bool = False) -> list[str]:
    if fallback_to_x11:
        return ["--gpu-api=opengl", "--gpu-context=x11egl"]
    explicit = _split_env_args("RELAYTV_QT_EXTERNAL_MPV_ARGS")
    if explicit:
        return explicit
    order_raw = (os.getenv("RELAYTV_QT_EXTERNAL_RENDERER_ORDER") or "").strip().lower()
    if order_raw:
        order = [x.strip() for x in order_raw.split(",") if x.strip()]
    elif _host_session_type() == "wayland":
        order = ["wayland", "x11egl"]
    else:
        order = ["x11egl", "wayland"]
    for mode in order:
        # Prefer explicit/detected wayland display name when available; in
        # CI/test environments socket probing may be restricted.
        if mode == "wayland" and (_has_wayland_display() or bool(_wayland_display_name())):
            return _qt_external_wayland_mode_args()
        if mode in ("x11egl", "x11") and _has_x11_display():
            return ["--gpu-api=opengl", "--gpu-context=x11egl"]
    # Final fallback when display probes are unavailable in restricted envs.
    if _has_wayland_display() or _host_session_type() == "wayland":
        return _qt_external_wayland_mode_args()
    return ["--gpu-api=opengl", "--gpu-context=x11egl"]


def _qt_external_wayland_mode_args() -> list[str]:
    """Default wayland renderer profile for external mpv runtime."""
    profile = (os.getenv("RELAYTV_QT_EXTERNAL_WAYLAND_PROFILE") or "conservative").strip().lower()
    if profile in ("baseline", "simple", "legacy"):
        return ["--vo=gpu", "--gpu-context=wayland"]
    # Conservative profile is default; validated on NUC Wayland stack.
    return [
        "--vo=gpu",
        "--gpu-context=wayland",
        "--gpu-api=opengl",
        "--opengl-es=yes",
        "--fbo-format=rgba8",
    ]


def _qt_external_launch_env(mode_args: list[str]) -> dict[str, str] | None:
    if not isinstance(mode_args, list):
        return None
    low = [str(a or "").strip().lower() for a in mode_args]
    wants_wayland = any(a == "--gpu-context=wayland" for a in low)
    if not wants_wayland:
        return None
    if (os.getenv("WAYLAND_DISPLAY") or "").strip():
        return None
    display_name = _wayland_display_name()
    if not display_name:
        return None
    env = os.environ.copy()
    env["WAYLAND_DISPLAY"] = display_name
    return env


def _set_qt_external_runtime_state(
    *,
    fallback_to_x11: bool,
    mode_args: list[str],
    fallback_reason: str = "",
) -> None:
    with _QT_EXTERNAL_RUNTIME_LOCK:
        _QT_EXTERNAL_RUNTIME_STATE["last_launch_ts"] = float(time.time())
        _QT_EXTERNAL_RUNTIME_STATE["fallback_to_x11"] = bool(fallback_to_x11)
        _QT_EXTERNAL_RUNTIME_STATE["fallback_reason"] = str(fallback_reason or "").strip()
        _QT_EXTERNAL_RUNTIME_STATE["mode_args"] = list(mode_args or [])


def _set_qt_external_runtime_reason(reason: str) -> None:
    with _QT_EXTERNAL_RUNTIME_LOCK:
        _QT_EXTERNAL_RUNTIME_STATE["fallback_reason"] = str(reason or "").strip()


def _record_qt_external_video_health(ok: bool) -> None:
    with _QT_EXTERNAL_RUNTIME_LOCK:
        _QT_EXTERNAL_RUNTIME_STATE["video_health_last_ok"] = bool(ok)
        _QT_EXTERNAL_RUNTIME_STATE["video_health_last_ts"] = float(time.time())
        if not ok:
            _QT_EXTERNAL_RUNTIME_STATE["video_health_fail_count"] = (
                int(_QT_EXTERNAL_RUNTIME_STATE.get("video_health_fail_count") or 0) + 1
            )


def _qt_external_video_healthy_with_grace() -> bool:
    try:
        timeout = float(os.getenv("RELAYTV_QT_EXTERNAL_HEALTH_TIMEOUT_SEC", "2.0"))
    except Exception:
        timeout = 2.0
    timeout = max(0.1, timeout)
    try:
        grace = float(os.getenv("RELAYTV_QT_EXTERNAL_HEALTH_GRACE_SEC", "1.5"))
    except Exception:
        grace = 1.5
    grace = max(0.0, grace)

    if _video_output_healthy(timeout=timeout):
        return True
    if grace <= 0:
        return False

    deadline = time.monotonic() + grace
    probe_timeout = min(0.5, max(0.1, timeout / 4.0))
    while time.monotonic() < deadline:
        if _video_output_healthy(timeout=probe_timeout):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.15, remaining))
    return False


def qt_external_runtime_state() -> dict[str, object]:
    with _QT_EXTERNAL_RUNTIME_LOCK:
        return {
            "last_launch_ts": float(_QT_EXTERNAL_RUNTIME_STATE.get("last_launch_ts") or 0.0),
            "fallback_to_x11": bool(_QT_EXTERNAL_RUNTIME_STATE.get("fallback_to_x11")),
            "fallback_reason": str(_QT_EXTERNAL_RUNTIME_STATE.get("fallback_reason") or ""),
            "mode_args": list(_QT_EXTERNAL_RUNTIME_STATE.get("mode_args") or []),
            "video_health_last_ok": _QT_EXTERNAL_RUNTIME_STATE.get("video_health_last_ok"),
            "video_health_last_ts": float(
                _QT_EXTERNAL_RUNTIME_STATE.get("video_health_last_ts") or 0.0
            ),
            "video_health_fail_count": int(
                _QT_EXTERNAL_RUNTIME_STATE.get("video_health_fail_count") or 0
            ),
        }


def _build_qt_external_mpv_args(
    stream_url: str,
    audio_url: str | None,
    *,
    http_headers: dict[str, str] | None = None,
    fallback_to_x11: bool = False,
    start_pos: float | None = None,
    ytdl_format_override: str | None = None,
    ytdl_raw_options_override: str | None = None,
) -> list[str]:
    # Start from the standard app-managed args, then append external runtime
    # renderer hints. Keep first-wins semantics for singleton options.
    args = _build_mpv_args(
        stream_url,
        audio_url,
        "x11",
        start_pos=start_pos,
        http_headers=http_headers,
        ytdl_format_override=ytdl_format_override,
        ytdl_raw_options_override=ytdl_raw_options_override,
    )
    # _build_mpv_args ends with the media as either a bare stream URL (preceded
    # by "--") or a grouped per-file spec (["--{", *file_opts, stream_url, "--}"]);
    # keep the whole spec intact instead of assuming the last token is the URL.
    if args and args[-1] == "--}":
        open_idx = len(args) - 1
        while open_idx >= 0 and args[open_idx] != "--{":
            open_idx -= 1
        if open_idx < 0:
            open_idx = len(args) - 1
        prefix, file_spec = args[:open_idx], args[open_idx:]
    elif len(args) >= 2 and args[-2] == "--":
        prefix, file_spec = args[:-2], args[-2:]
    else:
        prefix, file_spec = args[:-1], args[-1:]
    base = _strip_mpv_renderer_args(prefix)
    extra = _qt_external_mpv_mode_args(fallback_to_x11=fallback_to_x11)
    if _has_opt(extra, "--rtsp-transport"):
        base = _strip_mpv_opt(base, "--rtsp-transport")
    if _has_opt(extra, "--hwdec"):
        base = _strip_mpv_opt(base, "--hwdec")
    if _has_opt(extra, "--cursor-autohide"):
        base = _strip_mpv_opt(base, "--cursor-autohide")
    return _first_wins_dedupe(base + extra) + file_spec


def _strip_mpv_opt(args: list[str], opt: str) -> list[str]:
    """Remove an option token (``--opt=val`` or ``--opt val``) from an argv list."""
    out: list[str] = []
    skip_next = False
    prefix = f"{opt}="
    for arg in args:
        if skip_next:
            skip_next = False
            continue
        if arg == opt:
            skip_next = True
            continue
        if arg.startswith(prefix):
            continue
        out.append(arg)
    return out


def _strip_mpv_renderer_args(args: list[str]) -> list[str]:
    """Remove renderer flags so qt external mode can inject the effective backend."""
    out: list[str] = []
    skip_next = False
    for arg in args:
        if skip_next:
            skip_next = False
            continue
        low = str(arg or "").strip().lower()
        if low in ("--vo", "--gpu-context", "--gpu-api"):
            skip_next = True
            continue
        if (
            low.startswith("--vo=")
            or low.startswith("--gpu-context=")
            or low.startswith("--gpu-api=")
        ):
            continue
        out.append(arg)
    return out


def _start_qt_external_mpv(
    stream_url: str,
    audio_url: str | None,
    *,
    http_headers: dict[str, str] | None = None,
    fallback_to_x11: bool = False,
    fallback_reason: str = "",
    start_pos: float | None = None,
    ytdl_format_override: str | None = None,
    ytdl_raw_options_override: str | None = None,
) -> subprocess.Popen:
    _stop_qt_shell()
    args = _build_qt_external_mpv_args(
        stream_url,
        audio_url,
        fallback_to_x11=fallback_to_x11,
        start_pos=start_pos,
        http_headers=http_headers,
        ytdl_format_override=ytdl_format_override,
        ytdl_raw_options_override=ytdl_raw_options_override,
    )
    mode_args = _qt_external_mpv_mode_args(fallback_to_x11=fallback_to_x11)
    _set_qt_external_runtime_state(
        fallback_to_x11=fallback_to_x11,
        fallback_reason=fallback_reason,
        mode_args=mode_args,
    )
    launch_env = _qt_external_launch_env(mode_args)
    if launch_env is not None:
        debug_log(
            "player",
            f"Qt external mpv using auto-detected WAYLAND_DISPLAY={launch_env.get('WAYLAND_DISPLAY')}",
        )
    launch_env = refresh_display_credentials(launch_env or os.environ)
    debug = _env_bool("MPV_DEBUG") or _env_bool("RELAYTV_DEBUG")
    if debug:
        logger.info("starting_external_mpv args=%s", _redacted_mpv_args(args))
    return _spawn_standalone_mpv(args, launch_env, "x11")


def ensure_qt_shell_idle(*, force: bool = False) -> None:
    """Ensure Qt shell is running in idle-overlay mode for qt backend."""
    if not _qt_shell_backend_enabled():
        return
    if not _idle_qt_shell_enabled():
        return
    # Never relaunch idle shell during a play transition; that can race and
    # tear down an in-flight stream launch before mpv IPC is ready.
    if (not force) and playback_transitioning():
        return

    already_owns_mpv_lock = bool(
        getattr(MPV_LOCK, "owned_by_current_thread", lambda: False)()
    )
    acquired_mpv_lock = False
    if not already_owns_mpv_lock:
        if not MPV_LOCK.acquire(blocking=False):
            return
        acquired_mpv_lock = True
    try:
        with QT_SHELL_LOCK:
            if not _idle_qt_shell_enabled():
                return
            if (not force) and (playback_transitioning() or playback_any_intent_loading()):
                return
            # In external-mpv runtime mode, never start an idle Qt shell while media is
            # actively playing or while a play transition is in progress.
            if _qt_runtime_uses_external_mpv() and _qt_external_mpv_running():
                return
            if _qt_shell_running():
                return
            if _drm_qt_recovery_pending():
                return
            if not _qt_shell_display_stable():
                return
            try:
                _start_qt_shell(None, audio_url=None)
            except (OSError, RuntimeError, HTTPException) as exc:
                if not _drm_qt_enabled():
                    raise
                # The API must still come up with HDMI disconnected. Leave
                # retries to the supervisor, including after hotplug.
                if isinstance(exc, HTTPException) and exc.status_code == 503:
                    return
                _qt_shell_supervisor_set(last_action="repair_failed", last_reason="eglfs_start")
                logger.warning("eglfs_idle_start_failed error=%s", exc)
    finally:
        if acquired_mpv_lock:
            MPV_LOCK.release()


def reconcile_idle_surfaces(*, allow_stop_idle_shell: bool = True) -> str:
    """Reconcile active/idle visual surfaces across Qt shell, X11 overlay, and desktop."""
    from . import x11_overlay

    if _is_playing() or playback_transitioning() or playback_any_intent_loading():
        if _qt_shell_backend_enabled():
            try:
                x11_overlay.stop_overlay()
            except Exception:
                pass
        return "playing"

    if _idle_qt_shell_enabled():
        try:
            x11_overlay.stop_overlay()
        except Exception:
            pass
        if _qt_shell_backend_enabled():
            ensure_qt_shell_idle(force=True)
        else:
            start_splash_screen()
        return "idle_dashboard"

    if (
        allow_stop_idle_shell
        and _qt_shell_running()
        and not (_is_playing() or playback_transitioning() or playback_any_intent_loading())
    ):
        _stop_qt_shell()
    stop_splash_screen()
    if _x11_idle_notifications_available():
        x11_overlay.start_overlay()
        return "idle_notifications"

    x11_overlay.stop_overlay()
    return "desktop"


def _idle_browser_command() -> str | None:
    configured = (os.getenv("RELAYTV_IDLE_BROWSER") or "").strip()
    if configured:
        return configured
    for cmd in ("chromium-browser", "chromium", "google-chrome", "google-chrome-stable"):
        if shutil.which(cmd):
            return cmd
    return None


def _start_idle_browser() -> bool:
    """Start browser-backed idle dashboard when X11 is available.

    Returns True when an idle browser window is active.
    """
    global IDLE_BROWSER_PROC, _IDLE_BROWSER_PROFILE
    if not _has_x11_display():
        return False

    cmd = _idle_browser_command()
    if not cmd:
        return False

    url = (os.getenv("RELAYTV_IDLE_URL") or f"http://127.0.0.1:{config.server_port()}/idle").strip()
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["kiosk"] = "1"
    url = parts._replace(query=urlencode(query)).geturl()
    args = [
        cmd,
        "--no-first-run",
        "--disable-session-crashed-bubble",
        "--disable-infobars",
        "--kiosk",
        "--app=" + url,
    ]

    with SPLASH_LOCK:
        if not _idle_dashboard_enabled():
            return False
        if _idle_browser_process_running():
            return True
        _clear_idle_browser_profile()
        try:
            _IDLE_BROWSER_PROFILE = tempfile.TemporaryDirectory(
                prefix="relaytv-kiosk-", ignore_cleanup_errors=True
            )
            args.append("--user-data-dir=" + _IDLE_BROWSER_PROFILE.name)
            api_auth.issue_dismiss_token("idle_browser")
            IDLE_BROWSER_PROC = subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=display_child_env(refresh_display_credentials(os.environ)),
            )
        except Exception as e:
            print("Failed to launch idle browser:", e)
            IDLE_BROWSER_PROC = None
            _clear_idle_browser_profile()
            return False

        try:
            IDLE_BROWSER_PROC.wait(timeout=0.8)
            IDLE_BROWSER_PROC = None
            _clear_idle_browser_profile()
            return False
        except subprocess.TimeoutExpired:
            return True


def _clear_idle_browser_profile() -> None:
    global _IDLE_BROWSER_PROFILE
    api_auth.revoke_dismiss_token("idle_browser")
    if _IDLE_BROWSER_PROFILE is not None:
        _IDLE_BROWSER_PROFILE.cleanup()
        _IDLE_BROWSER_PROFILE = None


def _stop_idle_browser() -> None:
    global IDLE_BROWSER_PROC
    with SPLASH_LOCK:
        try:
            if not _idle_browser_process_running():
                return
            IDLE_BROWSER_PROC.terminate()
            IDLE_BROWSER_PROC.wait(timeout=3)
        except subprocess.TimeoutExpired:
            IDLE_BROWSER_PROC.kill()
            try:
                IDLE_BROWSER_PROC.wait(timeout=1)
            except Exception:
                pass
        except Exception:
            pass
        finally:
            IDLE_BROWSER_PROC = None
            _clear_idle_browser_profile()


def _ensure_private_log_file(path: str) -> None:
    target = str(path or "").strip()
    if not target:
        return
    try:
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(target, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
    except OSError:
        pass


def _append_drm_output_args(args: list[str], extra: list[str], settings: dict) -> None:
    """mpv matches bare connector names and selects the card separately."""
    connector, mode = _drm_output_settings(settings)
    if connector and not _has_opt(args + extra, "--drm-connector"):
        match = re.fullmatch(r"(card[0-9]+)-(.+)", connector)
        if match:
            card, connector = match.groups()
            if not _has_opt(args + extra, "--drm-device"):
                args.append(f"--drm-device=/dev/dri/{card}")
        args.append(f"--drm-connector={connector}")
    if mode and not _has_opt(args + extra, "--drm-mode"):
        args.append(f"--drm-mode={mode}")


def _build_splash_args(image_path: str, mode: str, *, ipc_path: str | None = None) -> list[str]:
    settings = getattr(state, "get_settings", lambda: {})()
    debug = _env_bool("MPV_DEBUG") or _env_bool("RELAYTV_DEBUG")
    extra = _split_env_args("RELAYTV_SPLASH_ARGS")
    args = [
        "mpv",
        "--fs",
        "--no-audio",
        "--loop-file=inf",
        "--image-display-duration=inf",
        "--keep-open=always",
        "--force-window=yes",
        "--osc=no",
        "--input-default-bindings=no",
        "--title=RelayTV Splash",
        "--idle=yes",
        "--no-input-terminal",
        "--no-terminal",
    ]
    if not _has_opt(extra, "--cursor-autohide"):
        args.append(f"--cursor-autohide={cursor_policy.mpv_cursor_autohide_value()}")
    if debug and not _has_opt(args + extra, "--log-file"):
        _ensure_private_log_file("/tmp/mpv-splash.log")
        args.append("--log-file=/tmp/mpv-splash.log")
    if mode == "drm":
        from . import mpv_options

        extra = mpv_options.filter_protected_extra_args(
            extra, protected=frozenset({"--input-ipc-server"})
        )
        args += ["--vo=gpu", "--gpu-context=drm"]
        if not _has_opt(args + extra, "--load-scripts"):
            args.append("--load-scripts=no")
        if ipc_path:
            args += [f"--input-ipc-server={ipc_path}", f"--script={_DRM_NOTIFY_SCRIPT}"]
        _append_drm_output_args(args, extra, settings)
    args += extra
    args.append(image_path)
    return _first_wins_dedupe(args)


_IDLE_QR_ENV = "RELAYTV_MPV_IDLE_QR"
_SPLASH_QR_MESSAGE = "{}"


def _mpv_launch_env(*, idle_qr: bool = False) -> dict[str, str]:
    # Pass the matrix only to the splash. Loading it at script startup avoids
    # racing the IPC listener and leaves the playback environment unchanged.
    env = display_child_env(refresh_display_credentials(os.environ))
    env.pop(_IDLE_QR_ENV, None)
    if idle_qr:
        try:
            env[_IDLE_QR_ENV] = json.dumps(drm_idle_qr.payload())
        except Exception:
            logger.warning("splash_qr_unavailable")
    return env


def refresh_drm_idle_qr(*, periodic: bool = False) -> None:
    """Apply QR settings to the current splash without resetting its toasts."""
    global _SPLASH_QR_MESSAGE
    observed = SPLASH_PROC
    if observed is None or _SPLASH_IPC_DIR is None:
        return
    if periodic and state.get_settings().get("idle_qr_enabled") is not False:
        # Warm discovery's 15-second cache outside all playback locks. A slow
        # DNS fallback must not hold up stop_splash_screen or refresh a successor.
        device_identity.local_ipv4()
    with SPLASH_LOCK:
        if SPLASH_PROC is not observed:
            return
        proc, directory = SPLASH_PROC, _SPLASH_IPC_DIR
        if proc is None or directory is None or proc.poll() is not None:
            return
        path = os.path.join(directory.name, "mpv.sock")
        if (
            _notification_process() is not proc
            or not _drm_mode_for_process(proc)
            or f"--input-ipc-server={path}" not in proc.args
            or f"--script={_DRM_NOTIFY_SCRIPT}" not in proc.args
        ):
            return
        message = json.dumps(drm_idle_qr.payload())
        if periodic and message == _SPLASH_QR_MESSAGE:
            return
        result = mpv_ipc.mpv_ipc_request(
            path,
            {"command": ["script-message-to", "relaytv_notify", "idle-qr", message]},
            timeout=0.25,
            attempts=1,
            expected_pid=proc.pid,
        )
        if result.get("error") != "success":
            raise RuntimeError("DRM splash QR update failed")
        _SPLASH_QR_MESSAGE = message


def _cleanup_splash_ipc() -> None:
    """Retire the private endpoint under SPLASH_LOCK, independent of playback."""
    global _SPLASH_IPC_DIR
    directory, _SPLASH_IPC_DIR = _SPLASH_IPC_DIR, None
    if directory is not None:
        directory.cleanup()


def start_splash_screen() -> None:
    """Start idle background.

    Idle screen prefers browser dashboard when possible, with mpv image fallback.
    Playback startup explicitly stops idle first
    to avoid DRM master contention.
    """
    global SPLASH_PROC, _SPLASH_IPC_DIR, _SPLASH_QR_MESSAGE

    if _drm_qt_enabled() or not splash_enabled():
        return
    if not _idle_dashboard_enabled():
        return

    # Prefer NO splash in desktop X11 sessions by default.
    # Desktop users can set their own wallpaper/background and the overlay (if enabled)
    # provides branded notifications without forcing a fullscreen splash.
    mode = _splash_video_mode()
    x11_available = _has_x11_display()
    if x11_available and mode != "drm":
        if os.getenv("RELAYTV_SPLASH_X11", "0").strip().lower() not in ("1", "true", "yes", "on"):
            return

    # If the X11 overlay is enabled, do not start the mpv splash (avoid extra window/process).
    try:
        from .x11_overlay import (
            overlay_enabled as _x11_overlay_enabled,
        )  # local import to avoid cycles

        if x11_available and _x11_overlay_enabled():
            return
    except Exception:
        pass

    # Browser idle dashboard is preferred for desktop/X11 sessions.
    if mode != "drm" and _start_idle_browser():
        return

    image_path = splash_image_path()
    if not image_path or not os.path.exists(image_path):
        logger.warning("splash_image_not_found path=%s", image_path)
        return

    with SPLASH_LOCK:
        if not _idle_dashboard_enabled() or _splash_process_running():
            return
        _cleanup_splash_ipc()
        # Idle reconciliation can arrive after start_mpv stopped the old
        # splash. Do not take DRM master back mid-launch or during playback.
        playback = MPV_PROC
        if (MPV_LOCK.locked() and not MPV_LOCK.owned_by_current_thread()) or (
            playback is not None and playback.poll() is None
        ):
            return

        try_modes: list[str]
        if mode in ("x11", "drm"):
            try_modes = [mode]
        else:
            try_modes = ["drm"]
            if x11_available:
                try_modes.append("x11")

        for m in try_modes:
            ipc_path = None
            if m == "drm":
                try:
                    _SPLASH_IPC_DIR = tempfile.TemporaryDirectory(
                        prefix="relaytv-splash-", ignore_cleanup_errors=True
                    )
                    ipc_path = os.path.join(_SPLASH_IPC_DIR.name, "mpv.sock")
                except OSError:
                    logger.warning("splash_ipc_unavailable")
            try:
                env = _mpv_launch_env(idle_qr=ipc_path is not None)
                _SPLASH_QR_MESSAGE = env.get(_IDLE_QR_ENV, "{}")
                SPLASH_PROC = subprocess.Popen(
                    _build_splash_args(image_path, m, ipc_path=ipc_path),
                    env=env,
                )
            except Exception as e:
                logger.warning("splash_start_failed mode=%s error=%s", m, e)
                SPLASH_PROC = None
                _cleanup_splash_ipc()
                continue

            try:
                SPLASH_PROC.wait(timeout=0.6)
                # Exited quickly -> try next mode
                SPLASH_PROC = None
                _cleanup_splash_ipc()
                continue
            except subprocess.TimeoutExpired:
                return


def stop_splash_screen() -> None:
    global SPLASH_PROC
    _stop_idle_browser()
    with SPLASH_LOCK:
        _cleanup_splash_ipc()
        if not _splash_process_running():
            SPLASH_PROC = None
            return

        try:
            SPLASH_PROC.terminate()
            SPLASH_PROC.wait(timeout=3)
        except subprocess.TimeoutExpired:
            SPLASH_PROC.kill()
            try:
                SPLASH_PROC.wait(timeout=1)
            except Exception:
                pass
        except Exception:
            pass
        SPLASH_PROC = None


def _split_env_args(name: str) -> list[str]:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return []
    try:
        return shlex.split(raw)
    except ValueError as e:
        logger.warning("env_arg_parse_error name=%s error=%s raw=%r", name, e, raw)
        return []


def _has_opt(args: list[str], opt: str) -> bool:
    from . import mpv_options

    return mpv_options.has_opt(args, opt)


def _first_wins_dedupe(args: list[str]) -> list[str]:
    """Drop duplicate singleton mpv options; keep the first value.

    This prevents stale/conflicting MPV_ARGS from overriding app-selected safe
    defaults (e.g. overriding --hwdec=auto-safe with an incompatible backend).
    """
    from . import mpv_options

    return mpv_options.first_wins_dedupe(args)


def _normalize_start_pos(start_pos: float | None) -> float | None:
    try:
        pos = float(start_pos) if start_pos is not None else None
    except Exception:
        return None
    if pos is None or pos <= 0.0:
        return None
    return pos


def _mpv_start_option_value(start_pos: float | None) -> str | None:
    pos = _normalize_start_pos(start_pos)
    if pos is None:
        return None
    return f"{pos:.3f}".rstrip("0").rstrip(".")


def _effective_ytdl_format(
    settings: dict | None = None, provider: str | None = None, *, profile: dict | None = None,
) -> str:
    """Resolve effective ytdl format from settings + runtime video profile."""
    s = settings if isinstance(settings, dict) else getattr(state, "get_settings", lambda: {})()
    prov = str(provider or "").strip().lower()
    if not prov:
        now = state.get_now_playing() if hasattr(state, "get_now_playing") else {}
        prov = str((now or {}).get("provider") or "other").strip().lower() or "other"
    if profile is None:
        try:
            profile = dict(video_profile.get_profile() or {})
        except Exception:
            profile = {}
    return ytdlp_format_policy.effective_ytdlp_format(s, provider=prov, profile=profile)


def _provider_hint_for_stream(stream_url: str, fallback_now_playing: bool = True) -> str:
    prov = provider_from_url(stream_url or "")
    if not prov or prov == "other":
        prov = media_identity.classify_provider(
            stream_url or "",
            include_cdn_hosts=True,
        )
    if prov and prov != "other":
        return prov
    if fallback_now_playing:
        pending_prov = str(_PENDING_LOAD_PROVIDER or "").strip().lower()
        if pending_prov:
            return pending_prov
        now = state.get_now_playing() if hasattr(state, "get_now_playing") else {}
        now_prov = str((now or {}).get("provider") or "").strip().lower()
        if now_prov:
            return now_prov
    return prov or "other"


def _item_http_headers(item: object) -> dict[str, str]:
    """Return the small, safe header subset supported for IPTV playback."""
    if not isinstance(item, dict) or not isinstance(item.get("http_headers"), dict):
        return {}
    out: dict[str, str] = {}
    for incoming, canonical in (("User-Agent", "User-Agent"), ("Referer", "Referer")):
        value = (
            str(item["http_headers"].get(incoming) or "")
            .replace("\r", "")
            .replace("\n", "")
            .strip()
        )
        if value:
            out[canonical] = value[:2048]
    return out


_ACTIVE_HTTP_HEADERS: dict[str, str] = {}
_ACTIVE_YTDL_OVERRIDES: dict[str, str] = {}
_ACTIVE_LANG_OVERRIDES: dict[str, str] = {}
_ACTIVE_AUDIO_DEVICE: str | None = None
_ACTIVE_VOLUME: float | None = None
_LAST_SYNCED_SETTINGS_VOLUME: float | None = None
_LAST_SYNCED_AUDIO_SETTINGS_KEY: tuple[str, str] | None = None
_LAST_SYNCED_YTDL_FORMAT: str | None = None
_YTDL_FORMAT_GENERATION: int = 0
_ACTIVE_RUNTIME_OWNER: tuple[object, ...] | None = None
_PENDING_LOAD_PROVIDER: str | None = None
_LAST_MPV_SUB_FORCED_OFF: bool = False
# Jellyfin's subtitle-off path also hides subtitles, which ``sid=auto`` does not undo.
_LAST_MPV_SUB_HIDDEN: bool = False


def _current_runtime_owner() -> tuple[object, ...]:
    if _qt_shell_backend_enabled() and not _qt_runtime_uses_external_mpv():
        qproc = QT_SHELL_PROC
        if qproc is not None:
            return ("qt_shell_proc", id(qproc))
        snap = _qt_shell_runtime_snapshot(max_age_sec=10.0)
        snap_pid = (snap or {}).get("qt_shell_pid") if isinstance(snap, dict) else None
        ctrl = (
            str((snap or {}).get("control_file") or "").strip()
            if isinstance(snap, dict)
            else ""
        ) or str(_qt_shell_runtime_control_file() or "").strip()
        return ("qt_shell_ctrl", snap_pid, ctrl)
    mproc = MPV_PROC
    return ("mpv_proc", id(mproc) if mproc is not None else None, str(IPC_PATH or ""))


def _audio_settings_key(settings: dict[str, Any] | None = None) -> tuple[str, str]:
    s = settings if isinstance(settings, dict) else getattr(state, "get_settings", lambda: {})()
    explicit_audio = _configured_explicit_audio_device(s)
    connector = str(
        (s or {}).get("drm_connector")
        or runtime_config.snapshot().raw("RELAYTV_DRM_CONNECTOR")
        or ""
    ).strip()
    return (explicit_audio, connector)


def _clear_active_audio_volume_state() -> None:
    global _ACTIVE_AUDIO_DEVICE, _ACTIVE_VOLUME, _ACTIVE_RUNTIME_OWNER
    global _LAST_SYNCED_SETTINGS_VOLUME, _LAST_SYNCED_AUDIO_SETTINGS_KEY
    global _LAST_SYNCED_YTDL_FORMAT
    _ACTIVE_AUDIO_DEVICE = None
    _ACTIVE_VOLUME = None
    _LAST_SYNCED_SETTINGS_VOLUME = None
    _LAST_SYNCED_AUDIO_SETTINGS_KEY = None
    _LAST_SYNCED_YTDL_FORMAT = None
    _ACTIVE_RUNTIME_OWNER = None


def _sync_active_runtime_owner() -> None:
    global _ACTIVE_AUDIO_DEVICE, _ACTIVE_VOLUME, _ACTIVE_RUNTIME_OWNER
    global _LAST_SYNCED_SETTINGS_VOLUME, _LAST_SYNCED_AUDIO_SETTINGS_KEY
    global _LAST_SYNCED_YTDL_FORMAT
    owner = _current_runtime_owner()
    if _ACTIVE_RUNTIME_OWNER is not None and _ACTIVE_RUNTIME_OWNER != owner:
        _ACTIVE_AUDIO_DEVICE = None
        _ACTIVE_VOLUME = None
        _LAST_SYNCED_SETTINGS_VOLUME = None
        _LAST_SYNCED_AUDIO_SETTINGS_KEY = None
        # Mark unknown runtime format state dirty so the next seamless load
        # pushes the effective ytdl-format rather than skipping sync forever.
        _LAST_SYNCED_YTDL_FORMAT = ""
    _ACTIVE_RUNTIME_OWNER = owner


def _record_startup_ytdl_format(ytdl_format: str | None) -> None:
    global _LAST_SYNCED_YTDL_FORMAT
    _LAST_SYNCED_YTDL_FORMAT = str(ytdl_format or "").strip()


def invalidate_synced_ytdl_format() -> None:
    """Force the next seamless stream load to push the provider's effective ytdl-format."""
    global _LAST_SYNCED_YTDL_FORMAT, _YTDL_FORMAT_GENERATION
    _YTDL_FORMAT_GENERATION += 1
    _LAST_SYNCED_YTDL_FORMAT = ""


def _record_startup_audio_volume_state(audio_dev: str | None, volume: float | None) -> None:
    global _ACTIVE_AUDIO_DEVICE, _ACTIVE_VOLUME, _ACTIVE_RUNTIME_OWNER
    global _LAST_SYNCED_SETTINGS_VOLUME, _LAST_SYNCED_AUDIO_SETTINGS_KEY
    _ACTIVE_RUNTIME_OWNER = _current_runtime_owner()
    cleaned_audio = str(audio_dev or "").strip()
    _ACTIVE_AUDIO_DEVICE = cleaned_audio if cleaned_audio else "auto"
    settings = getattr(state, "get_settings", lambda: {})()
    conn = str(
        (settings or {}).get("drm_connector")
        or runtime_config.snapshot().raw("RELAYTV_DRM_CONNECTOR")
        or ""
    ).strip()
    explicit_startup = "" if cleaned_audio.lower() == "auto" else cleaned_audio
    _LAST_SYNCED_AUDIO_SETTINGS_KEY = (explicit_startup, conn)
    if volume is not None:
        try:
            clamped = max(0.0, min(200.0, float(volume)))
            _ACTIVE_VOLUME = clamped
            _LAST_SYNCED_SETTINGS_VOLUME = clamped
        except Exception:
            _ACTIVE_VOLUME = None
            _LAST_SYNCED_SETTINGS_VOLUME = None


def note_settings_volume_synced(volume: float | None) -> None:
    global _LAST_SYNCED_SETTINGS_VOLUME
    if volume is None:
        return
    try:
        _sync_active_runtime_owner()
        _LAST_SYNCED_SETTINGS_VOLUME = max(0.0, min(200.0, float(volume)))
    except Exception:
        pass


def note_settings_audio_synced(
    settings: dict[str, Any] | None = None, desired_audio: str = ""
) -> None:
    global _ACTIVE_AUDIO_DEVICE, _LAST_SYNCED_AUDIO_SETTINGS_KEY
    _sync_active_runtime_owner()
    cleaned = str(desired_audio or "").strip()
    if cleaned:
        _ACTIVE_AUDIO_DEVICE = cleaned
    _LAST_SYNCED_AUDIO_SETTINGS_KEY = _audio_settings_key(settings)


def _redacted_mpv_args(args: list[str]) -> str:
    """Format launch arguments without logging stream headers or media URLs."""
    sensitive = ("--user-agent=", "--referrer=", "--http-header-fields=")
    media_schemes = media_identity.USER_MEDIA_SCHEME_PREFIXES
    audio_file_schemes = tuple(f"--audio-file={scheme}" for scheme in media_schemes)
    redacted = []
    for arg in args:
        low = arg.lower()
        if arg.startswith(sensitive):
            redacted.append(f"{arg.split('=', 1)[0]}=<redacted>")
        elif low.startswith(media_schemes):
            redacted.append("<media-url>")
        elif low.startswith(audio_file_schemes):
            redacted.append("--audio-file=<media-url>")
        else:
            redacted.append(arg)
    return " ".join(shlex.quote(arg) for arg in redacted)


def _signed_direct_url(url: str) -> bool:
    return media_identity.looks_like_signed_direct_stream(url)


def _is_rtsp_stream(stream_url: str, provider_hint: str | None = None) -> bool:
    if media_identity.is_rtsp_url(stream_url):
        return True
    return str(provider_hint or "").strip().lower() == "rtsp"


def _should_force_ytdl_off(stream_url: str, provider_hint: str | None = None) -> bool:
    prov = str(provider_hint or "").strip().lower() or _provider_hint_for_stream(
        stream_url, fallback_now_playing=False
    )
    if prov != "tiktok":
        return False
    return _signed_direct_url(stream_url)


_QT_RUNTIME_TELEMETRY_CONTRACT_VERSION = "v1"


def _qt_shell_runtime_status_file() -> str:
    return (os.getenv("RELAYTV_QT_RUNTIME_STATUS_FILE") or "/tmp/relaytv-qt-runtime.json").strip()


def _qt_shell_runtime_control_file() -> str:
    return (
        os.getenv("RELAYTV_QT_RUNTIME_CONTROL_FILE") or "/tmp/relaytv-qt-runtime-control.json"
    ).strip()


# Qt publishes by atomic replacement. Retain only the last decoded file,
# never its age. Treat cached data as read-only and copy mutable outputs.
_QT_RUNTIME_CACHE_LOCK = threading.Lock()
_QT_RUNTIME_FILE_CACHE: tuple[tuple, dict[str, Any]] | None = None


def _qt_runtime_file_key(path: str, info: os.stat_result) -> tuple:
    return (path, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _read_qt_runtime_file(path: str) -> dict[str, Any] | None:
    global _QT_RUNTIME_FILE_CACHE
    cached = _QT_RUNTIME_FILE_CACHE
    try:
        if (
            cached
            and cached[0][0] == path
            and cached[0] == _qt_runtime_file_key(path, os.stat(path))
        ):
            return cached[1]
        with open(path, "r", encoding="utf-8") as fh:
            key = _qt_runtime_file_key(path, os.fstat(fh.fileno()))
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError("invalid Qt runtime payload")
    except Exception:
        with _QT_RUNTIME_CACHE_LOCK:
            if cached and cached[0][0] == path and _QT_RUNTIME_FILE_CACHE is cached:
                _QT_RUNTIME_FILE_CACHE = None
        raise

    # Decode outside the lock. A reader that finished late must not replace
    # a newer entry with bytes belonging to an unlinked file.
    with _QT_RUNTIME_CACHE_LOCK:
        if key == _qt_runtime_file_key(path, os.stat(path)):
            _QT_RUNTIME_FILE_CACHE = (key, data)
    return data


def _qt_shell_runtime_read() -> tuple[dict[str, Any] | None, float | None, str]:
    shell_module = (os.getenv("RELAYTV_QT_SHELL_MODULE") or "relaytv_app.qt_shell_app").strip()
    if shell_module != "relaytv_app.qt_shell_app":
        return None, None, "disabled"
    path = _qt_shell_runtime_status_file()
    if not path:
        return None, None, "missing"
    try:
        data = _read_qt_runtime_file(path)
    except FileNotFoundError:
        return None, None, "missing"
    except Exception:
        return None, None, "invalid"
    if not isinstance(data, dict):
        return None, None, "invalid"
    if _drm_qt_enabled():
        # A crash can leave a fresh heartbeat (and a stale control path)
        # behind. Only the current live child can acknowledge a load.
        proc = QT_SHELL_PROC
        if proc is None or proc.poll() is not None or data.get("qt_shell_pid") != proc.pid:
            return None, None, "missing"
    ts = data.get("ts")
    try:
        age = max(0.0, time.time() - float(ts))
    except Exception:
        age = None
    return data, age, "ok"


def _qt_snapshot_fresh(data: dict | None, age: float | None, max_age_sec: float) -> bool:
    return (
        data is not None
        and age is not None
        and age <= max(0.2, max_age_sec)
        and (data.get("alive") is not False or age <= 0.5)
    )


def _qt_shell_runtime_snapshot(*, max_age_sec: float = 3.0) -> dict[str, Any] | None:
    data, age, _ = _qt_shell_runtime_read()
    return deepcopy(data) if _qt_snapshot_fresh(data, age, max_age_sec) else None


_QT_SHELL_FD_DIAG_LOCK = threading.Lock()
_QT_SHELL_FD_DIAG_TTL_SEC = 5.0
_QT_SHELL_FD_DIAG_CACHE: dict[tuple[int, int, int, int, int], tuple[float, dict[str, Any]]] = {}


def _reset_qt_shell_fd_diagnostics_cache() -> None:
    with _QT_SHELL_FD_DIAG_LOCK:
        _QT_SHELL_FD_DIAG_CACHE.clear()


def _qt_shell_fd_diagnostics(pid: object) -> dict[str, Any]:
    try:
        pid_val = int(pid or 0)
    except Exception:
        pid_val = 0
    limit_raw = (os.getenv("RELAYTV_QT_SHELL_FD_LIMIT") or "8192").strip()
    warn_raw = (os.getenv("RELAYTV_QT_SHELL_FD_WARN_THRESHOLD") or "4096").strip()
    critical_raw = (os.getenv("RELAYTV_QT_SHELL_FD_CRITICAL_THRESHOLD") or "7168").strip()
    try:
        fd_limit = max(1, int(float(limit_raw)))
    except Exception:
        fd_limit = 8192
    try:
        warn_threshold = max(1, int(float(warn_raw)))
    except Exception:
        warn_threshold = min(fd_limit, 4096)
    try:
        critical_threshold = max(warn_threshold, int(float(critical_raw)))
    except Exception:
        critical_threshold = min(fd_limit, 7168)
    out = {
        "qt_shell_fd_count": None,
        "qt_shell_fd_limit": fd_limit,
        "qt_shell_fd_warn_threshold": warn_threshold,
        "qt_shell_fd_critical_threshold": critical_threshold,
        "qt_shell_fd_headroom": None,
        "qt_shell_fd_pressure_pct": None,
        "qt_shell_fd_warning": False,
        "qt_shell_fd_warning_level": "unknown",
    }
    if pid_val <= 1:
        return out
    listdir_fn = os.listdir
    cache_key = (pid_val, id(listdir_fn), fd_limit, warn_threshold, critical_threshold)
    now_mono = time.monotonic()
    with _QT_SHELL_FD_DIAG_LOCK:
        cached = _QT_SHELL_FD_DIAG_CACHE.get(cache_key)
        if cached is not None:
            cached_mono, cached_out = cached
            age = now_mono - cached_mono
            if 0.0 <= age < _QT_SHELL_FD_DIAG_TTL_SEC:
                return dict(cached_out)
    try:
        fd_count = len(listdir_fn(f"/proc/{pid_val}/fd"))
    except Exception:
        return out
    out["qt_shell_fd_count"] = fd_count
    out["qt_shell_fd_headroom"] = max(0, fd_limit - fd_count)
    try:
        out["qt_shell_fd_pressure_pct"] = round((float(fd_count) / float(fd_limit)) * 100.0, 1)
    except Exception:
        out["qt_shell_fd_pressure_pct"] = None
    if fd_count >= critical_threshold:
        out["qt_shell_fd_warning"] = True
        out["qt_shell_fd_warning_level"] = "critical"
    elif fd_count >= warn_threshold:
        out["qt_shell_fd_warning"] = True
        out["qt_shell_fd_warning_level"] = "warn"
    else:
        out["qt_shell_fd_warning_level"] = "ok"
    store_mono = time.monotonic()
    with _QT_SHELL_FD_DIAG_LOCK:
        if len(_QT_SHELL_FD_DIAG_CACHE) >= 8:
            for k, (ts, _) in list(_QT_SHELL_FD_DIAG_CACHE.items()):
                if (store_mono - ts) >= _QT_SHELL_FD_DIAG_TTL_SEC or k[0] != pid_val:
                    _QT_SHELL_FD_DIAG_CACHE.pop(k, None)
        _QT_SHELL_FD_DIAG_CACHE[cache_key] = (store_mono, dict(out))
    return out


def qt_shell_runtime_telemetry(*, max_age_sec: float = 3.0) -> dict[str, Any]:
    data, age, state = _qt_shell_runtime_read()
    freshness = state
    available = False
    if state == "ok" and data is not None:
        freshness = "fresh"
        if age is None or age > max(0.2, float(max_age_sec)):
            freshness = "stale"
        elif (data.get("alive") is False) and (age or 0.0) > 0.5:
            freshness = "stale"
        available = freshness == "fresh"
    fd_diag = _qt_shell_fd_diagnostics((data or {}).get("qt_shell_pid"))
    return {
        "contract_version": _QT_RUNTIME_TELEMETRY_CONTRACT_VERSION,
        "path": _qt_shell_runtime_status_file(),
        "source": "qt_runtime" if available else "none",
        "selected": _qt_snapshot_fresh(data, age, 3.0),
        "available": available,
        "freshness": freshness,
        "age_sec": age,
        "ts": (data or {}).get("ts"),
        "runtime": str((data or {}).get("runtime") or "qt_shell_native"),
        "alive": bool((data or {}).get("alive")) if data is not None else False,
        "qt_shell_pid": (data or {}).get("qt_shell_pid"),
        "playback_instance": (data or {}).get("playback_instance"),
        "qt_screen_mode": (data or {}).get("qt_screen_mode"),
        "control_file": str((data or {}).get("control_file") or ""),
        "last_control_action": str((data or {}).get("last_control_action") or ""),
        "last_control_request_id": str((data or {}).get("last_control_request_id") or ""),
        "last_control_handled": (data or {}).get("last_control_handled"),
        "last_control_ok": (data or {}).get("last_control_ok"),
        "last_control_error": str((data or {}).get("last_control_error") or ""),
        "qt_overlay_enabled": (data or {}).get("qt_overlay_enabled"),
        "qt_overlay_software_mode": (data or {}).get("qt_overlay_software_mode"),
        "qt_overlay_load_ok": (data or {}).get("qt_overlay_load_ok"),
        "qt_overlay_load_failures": (data or {}).get("qt_overlay_load_failures"),
        "qt_overlay_last_load_ts": (data or {}).get("qt_overlay_last_load_ts"),
        "qt_overlay_last_error_ts": (data or {}).get("qt_overlay_last_error_ts"),
        "qt_overlay_watchdog_enabled": (data or {}).get("qt_overlay_watchdog_enabled"),
        "qt_overlay_heartbeat_ok": (data or {}).get("qt_overlay_heartbeat_ok"),
        "qt_overlay_recycles": (data or {}).get("qt_overlay_recycles"),
        "qt_overlay_last_recycle_ts": (data or {}).get("qt_overlay_last_recycle_ts"),
        "qt_overlay_last_recycle_reason": (data or {}).get("qt_overlay_last_recycle_reason"),
        "qt_overlay_renderer_rss_mb": (data or {}).get("qt_overlay_renderer_rss_mb"),
        "qt_overlay_visible": (data or {}).get("qt_overlay_visible"),
        "qt_native_idle_enabled": (data or {}).get("qt_native_idle_enabled"),
        "qt_native_idle_visible": (data or {}).get("qt_native_idle_visible"),
        "mpv_runtime_initialized": (data or {}).get("mpv_runtime_initialized"),
        "mpv_runtime_playback_active": (data or {}).get("mpv_runtime_playback_active"),
        "mpv_runtime_stream_loaded": (data or {}).get("mpv_runtime_stream_loaded"),
        "mpv_runtime_playback_started": (data or {}).get("mpv_runtime_playback_started"),
        "mpv_runtime_paused": (data or {}).get("mpv_runtime_paused"),
        "mpv_runtime_time_pos": (data or {}).get("mpv_runtime_time_pos"),
        "mpv_runtime_duration": (data or {}).get("mpv_runtime_duration"),
        "mpv_runtime_volume": (data or {}).get("mpv_runtime_volume"),
        "mpv_runtime_mute": (data or {}).get("mpv_runtime_mute"),
        "mpv_runtime_path": str((data or {}).get("mpv_runtime_path") or ""),
        "mpv_runtime_current_vo": str((data or {}).get("mpv_runtime_current_vo") or ""),
        "mpv_runtime_current_ao": str((data or {}).get("mpv_runtime_current_ao") or ""),
        "mpv_runtime_hwdec_current": str(
            (data or {}).get("mpv_runtime_hwdec_current") or ""
        ).strip(),
        "mpv_runtime_aid": (data or {}).get("mpv_runtime_aid"),
        "mpv_runtime_sid": (data or {}).get("mpv_runtime_sid"),
        "mpv_runtime_sub_visibility": (data or {}).get("mpv_runtime_sub_visibility"),
        "mpv_runtime_seekable": (data or {}).get("mpv_runtime_seekable"),
        "mpv_runtime_playlist_pos": (data or {}).get("mpv_runtime_playlist_pos"),
        "mpv_runtime_playlist_count": (data or {}).get("mpv_runtime_playlist_count"),
        "mpv_runtime_track_list": _qt_mpv_property(data, "track-list"),
        "mpv_runtime_demuxer_cache_state": _qt_mpv_property(data, "demuxer-cache-state"),
        "mpv_runtime_sample_detail": str((data or {}).get("mpv_runtime_sample_detail") or ""),
        **fd_diag,
    }


_QT_MPV_FIELDS = {
    "pause": "mpv_runtime_paused",
    "time-pos": "mpv_runtime_time_pos",
    "duration": "mpv_runtime_duration",
    "path": "mpv_runtime_path",
    "volume": "mpv_runtime_volume",
    "mute": "mpv_runtime_mute",
    "core-idle": "mpv_runtime_core_idle",
    "eof-reached": "mpv_runtime_eof_reached",
    "sid": "mpv_runtime_sid",
    "sub-visibility": "mpv_runtime_sub_visibility",
    "seekable": "mpv_runtime_seekable",
    "aid": "mpv_runtime_aid",
    "current-vo": "mpv_runtime_current_vo",
    "current-ao": "mpv_runtime_current_ao",
    "hwdec-current": "mpv_runtime_hwdec_current",
    "playlist-pos": "mpv_runtime_playlist_pos",
    "playlist-count": "mpv_runtime_playlist_count",
    "track-list": "mpv_runtime_track_list",
    "demuxer-cache-state": "mpv_runtime_demuxer_cache_state",
}


def _qt_mpv_property(snap: dict[str, Any] | None, prop: str):
    field = _QT_MPV_FIELDS.get(str(prop or "").strip().lower())
    value = snap.get(field) if field and snap is not None else None
    return deepcopy(value) if isinstance(value, (dict, list)) else value


def _qt_shell_runtime_mpv_property(prop: str):
    return _qt_mpv_property(_qt_shell_runtime_snapshot(), prop)


def _qt_shell_runtime_supports_mpv_property(prop: str) -> bool:
    return str(prop or "").strip().lower() in _QT_MPV_FIELDS


def _qt_shell_runtime_startup_ready(*, max_age_sec: float = 1.0) -> bool:
    if not _qt_shell_backend_enabled() or _qt_runtime_uses_external_mpv():
        return False
    if not _qt_shell_running():
        return False
    telemetry = qt_shell_runtime_telemetry(max_age_sec=max_age_sec)
    if telemetry.get("source") != "qt_runtime":
        return False
    if telemetry.get("alive") is not True:
        return False
    control_file = str(telemetry.get("control_file") or "").strip()
    if _drm_qt_enabled():
        return bool(control_file and telemetry.get("mpv_runtime_initialized") is True)
    if control_file:
        return True
    if telemetry.get("mpv_runtime_initialized") is True:
        return True
    if any(
        telemetry.get(key) is True
        for key in (
            "mpv_runtime_playback_active",
            "mpv_runtime_stream_loaded",
            "mpv_runtime_playback_started",
        )
    ):
        return True
    return bool(str(telemetry.get("mpv_runtime_path") or "").strip())


def _qt_shell_runtime_output_state(*, max_age_sec: float = 1.0) -> dict[str, Any] | None:
    if not _qt_shell_runtime_preferred() or _qt_runtime_uses_external_mpv():
        return None
    snap = _qt_shell_runtime_snapshot(max_age_sec=max_age_sec)
    if not isinstance(snap, dict):
        return None
    return {
        "path": str(snap.get("mpv_runtime_path") or "").strip(),
        "current_vo": str(snap.get("mpv_runtime_current_vo") or "").strip(),
        "current_ao": str(snap.get("mpv_runtime_current_ao") or "").strip(),
        "aid": snap.get("mpv_runtime_aid"),
        "track_list": snap.get("mpv_runtime_track_list"),
        "playback_active": snap.get("mpv_runtime_playback_active") is True,
        "stream_loaded": snap.get("mpv_runtime_stream_loaded") is True,
        "playback_started": snap.get("mpv_runtime_playback_started") is True,
        "paused": snap.get("mpv_runtime_paused"),
        "time_pos": snap.get("mpv_runtime_time_pos"),
        "duration": snap.get("mpv_runtime_duration"),
        "core_idle": snap.get("mpv_runtime_core_idle"),
        "eof_reached": snap.get("mpv_runtime_eof_reached"),
        "sample_detail": str(snap.get("mpv_runtime_sample_detail") or "").strip().lower(),
    }


def _qt_shell_runtime_preferred() -> bool:
    data, age, _ = _qt_shell_runtime_read()
    return _qt_snapshot_fresh(data, age, 3.0)


# During a confirmed IPC outage Qt owns the only health probe. A second
# connection can strand another mpv client thread until the child is reaped.
_QT_IPC_RECOVERY = {"subprocess_runtime_ipc_unresponsive", "subprocess_runtime_ipc_hung"}


def _qt_ipc_recovering(snap: dict | None) -> bool:
    return snap is not None and snap.get("mpv_runtime_sample_detail") in _QT_IPC_RECOVERY


def _qt_requires_live_ipc(snap: dict | None, props: list[str] | None) -> bool:
    if not snap:
        return False
    detail = str(snap.get("mpv_runtime_sample_detail") or "").strip().lower()
    if detail in _QT_IPC_RECOVERY or not detail.startswith("subprocess_runtime"):
        return False
    if not props:
        return snap.get("mpv_runtime_initialized") is True
    return any(snap.get(_QT_MPV_FIELDS.get(p.strip().lower(), "")) is None for p in props if p.strip())


def _qt_shell_runtime_requires_live_mpv_ipc(props: list[str] | None = None) -> bool:
    return _qt_requires_live_ipc(_qt_shell_runtime_snapshot(max_age_sec=10.0), props)


def _qt_mpv_sample(props: list[str]) -> tuple[dict | None, bool]:
    """Base routing, freshness and returned properties on one Qt publication."""
    data, age, _ = _qt_shell_runtime_read()
    if _qt_snapshot_fresh(data, age, 3.0):
        return data, _qt_requires_live_ipc(data, props)
    # For a stale subprocess sample, keep probing instead of trusting a
    # property cache until the longer subprocess detection window expires.
    if _qt_snapshot_fresh(data, age, 10.0):
        detail = str(data.get("mpv_runtime_sample_detail") or "").strip().lower()
        return None, detail.startswith("subprocess_runtime")
    return None, False


def _qt_shell_runtime_accepts_mpv_commands() -> bool:
    snap = _qt_shell_runtime_snapshot(max_age_sec=10.0)
    if isinstance(snap, dict):
        control_file = str(snap.get("control_file") or "").strip()
        if control_file:
            return True
    # A freshly started idle shell can accept runtime control before the first
    # heartbeat publishes a fresh snapshot. Prefer that control path over a
    # full shell restart when the embedded Qt shell is already alive.
    if (
        _qt_shell_backend_enabled()
        and (not _qt_runtime_uses_external_mpv())
        and _qt_shell_running()
    ):
        return bool(str(_qt_shell_runtime_control_file() or "").strip())
    return False


def current_hwdec() -> str:
    """Return live mpv ``hwdec-current`` from active Qt shell or mpv IPC."""
    snap = _qt_shell_runtime_snapshot()
    embedded = _qt_shell_backend_enabled() and not _qt_runtime_uses_external_mpv()
    if embedded and isinstance(snap, dict):
        return str(snap.get("mpv_runtime_hwdec_current") or "").strip()
    if not is_playing():
        return ""
    try:
        if isinstance(snap, dict):
            # An idle companion shell may still publish its own decoder.
            # mpv_get prefers that snapshot, so ask the external player directly.
            response = _mpv_ipc_request({"command": ["get_property", "hwdec-current"]}, timeout=0.35)
            raw = response.get("data") if response.get("error") == "success" else None
        else:
            raw = mpv_get("hwdec-current")
    except Exception:
        return ""
    return str(raw or "").strip() if raw is not None else ""


def can_apply_live_runtime_settings() -> bool:
    """Return whether an active player or idle Qt shell accepts live property updates."""
    if is_playing():
        return True
    if _qt_shell_runtime_accepts_mpv_commands():
        return True
    return bool(IPC_PATH and os.path.exists(IPC_PATH))


def _qt_shell_runtime_resolve_control_file() -> str:
    path = ""
    snap = _qt_shell_runtime_snapshot(max_age_sec=10.0)
    if isinstance(snap, dict):
        path = str(snap.get("control_file") or "").strip()
    if not path:
        path = _qt_shell_runtime_control_file()
    if not path:
        raise HTTPException(status_code=409, detail="qt shell runtime control unavailable")
    return path


def notify_native_idle_settings_changed() -> None:
    """Nudge a running shell only. Never start one or overwrite the playback control file."""
    try:
        if _qt_shell_running():
            qt_control_ipc.send_control_command_socket(
                _qt_shell_runtime_control_file(), {"action": "refresh_idle_settings"}, timeout_sec=0.2
            )
    except Exception as exc:
        # The idle layer also refreshes periodically and on its next activation.
        logger.debug("qt_idle_settings_notify_failed error=%s", type(exc).__name__)


# Scope the fence to the actual writes (including multi-property subtitle
# changes), never to a subsequent Play or its initialization commands.
_control_generation = ContextVar("control_generation", default=None)


@contextmanager
def control_dispatch(generation: str | None):
    token = _control_generation.set(generation)
    try:
        yield
    finally:
        _control_generation.reset(token)


def _check_control_dispatch() -> dict:
    from . import playback_service

    expected = _control_generation.get()
    intent = current_playback_intent()
    runtime = _qt_shell_runtime_snapshot() or {}
    with state.SESSION_LOCK:
        generation = playback_service.sample_generation(
            intent, state.NOW_PLAYING, state.SESSION_STATE, runtime,
        )
    if generation != expected or not playback_intent_current(intent):
        raise HTTPException(409, "superseded")
    return runtime


def _qt_shell_send_control_command(
    payload: dict[str, Any], *, timeout_sec: float | None = None
) -> dict[str, Any]:
    """Send a Qt shell control payload over the UNIX socket, falling back to JSON file."""
    path = _qt_shell_runtime_resolve_control_file()
    control_payload = dict(payload or {})
    if _control_generation.get() is not None:
        sample = _check_control_dispatch()
        if not sample.get("playback_instance"):
            raise HTTPException(409, "superseded")
        control_payload["expected_instance"] = sample["playback_instance"]
        control_payload["expected_playlist_pos"] = sample.get("mpv_runtime_playlist_pos")
    request_id = str(control_payload.get("request_id") or "").strip()
    if not request_id:
        request_id = f"qtctl-{time.time_ns()}"
        control_payload["request_id"] = request_id

    wait_sec = (
        _qt_shell_runtime_control_wait_sec()
        if timeout_sec is None
        else max(0.0, float(timeout_sec))
    )
    sock_ack = qt_control_ipc.send_control_command_socket(
        path, control_payload, timeout_sec=wait_sec
    )
    if sock_ack is not None:
        if sock_ack.get("ok") is True:
            return {
                "error": "success",
                "request_id": request_id,
                "ack_observed": True,
                "ack_reason": "control_acknowledged",
                "result": sock_ack.get("result"),
            }
        if sock_ack.get("timed_out"):
            return {
                "error": "timeout_or_unavailable",
                "request_id": request_id,
                "ack_observed": False,
                "ack_reason": "timeout_or_unavailable",
                "detail": str(sock_ack.get("error") or "qt runtime control socket timed out"),
            }
        return {
            "error": "control_failed",
            "request_id": request_id,
            "ack_observed": True,
            "ack_reason": "control_failed",
            "detail": str(sock_ack.get("error") or "qt runtime control failed"),
        }

    if _control_generation.get() is not None:
        with _QT_SHELL_RUNTIME_CONTROL_LOCK:
            _check_control_dispatch()
            result = _write_qt_control_file(path, control_payload, request_id)
            return _qt_shell_runtime_finalize_control_result(result, timeout_sec=wait_sec)
    return _write_qt_control_file(path, control_payload, request_id)


def _write_qt_control_file(path: str, control_payload: dict, request_id: str) -> dict:
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".tmp.", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(control_payload, fh, ensure_ascii=True, separators=(",", ":"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except Exception:
            pass
    return {"error": "success", "request_id": request_id}


def _accepts_kwarg(fn: Callable[..., Any], kwarg: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return kwarg in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def _call_with_optional_timeout(
    fn: Callable[..., dict[str, Any]],
    arg: Any,
    *,
    timeout_sec: float | None = None,
) -> dict[str, Any]:
    if timeout_sec is not None and _accepts_kwarg(fn, "timeout_sec"):
        return fn(arg, timeout_sec=timeout_sec)
    return fn(arg)


def _qt_shell_runtime_write_control(
    payload: dict[str, Any], *, timeout_sec: float | None = None
) -> dict[str, Any]:
    return _qt_shell_send_control_command(payload, timeout_sec=timeout_sec)


def _qt_shell_runtime_load_stream(
    stream_url: str,
    audio_url: str | None = None,
    start_pos: float | None = None,
    *,
    options: dict[str, Any] | None = None,
    pause: bool | None = False,
) -> dict[str, Any]:
    stream = str(stream_url or "").strip()
    if not stream:
        return {"error": "invalid_command"}
    payload: dict[str, Any] = {
        "action": "load_stream",
        "stream": stream,
        "pause": pause,
        "ts": time.time(),
    }
    audio = str(audio_url or "").strip() if isinstance(audio_url, str) else ""
    if audio:
        payload["audio"] = audio
    pos = _normalize_start_pos(start_pos)
    if pos is not None:
        payload["start_pos"] = pos
    if isinstance(options, dict) and options:
        payload["options"] = dict(options)
    wait_sec = max(1.5, _qt_shell_runtime_control_wait_sec())
    if _drm_qt_enabled():
        # Opening media on the persistent shell can take longer than a
        # routine command. Give the single request the startup budget.
        wait_sec = max(wait_sec, float(os.getenv("RELAYTV_MPV_STARTUP_TIMEOUT", "5")))
    return _qt_shell_runtime_submit_control(payload, timeout_sec=wait_sec)


def qt_shell_runtime_overlay_toast(
    *,
    text: str,
    title: str | None = None,
    duration: float = 4.5,
    level: str = "info",
    icon: str | None = None,
    image_url: str | None = None,
    link_url: str | None = None,
    link_text: str | None = None,
    position: str = "top-left",
    style: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "action": "overlay_toast",
        "text": str(text or ""),
        "duration": max(0.8, float(duration or 4.5)),
        "level": str(level or "info"),
        "icon": icon,
        "position": str(position or "top-left"),
        "ts": time.time(),
    }
    if title:
        payload["title"] = str(title)
    if image_url:
        payload["image_url"] = str(image_url)
    if link_url:
        payload["link_url"] = str(link_url)
    if link_text:
        payload["link_text"] = str(link_text)
    if isinstance(style, dict) and style:
        payload["style"] = dict(style)
    return _qt_shell_runtime_submit_control(
        payload,
        timeout_sec=max(1.0, _qt_shell_runtime_control_wait_sec()),
    )


def _qt_shell_runtime_command(cmd_list: list, *, timeout_sec: float | None = None):
    cmd = list(cmd_list or [])
    if not cmd:
        return {"error": "invalid_command"}
    command_name = str(cmd[0] or "").strip().lower()
    if command_name == "get_property" and len(cmd) >= 2:
        return {"error": "success", "data": _qt_shell_runtime_mpv_property(str(cmd[1] or ""))}
    if command_name == "set_property" and len(cmd) >= 3:
        return _call_with_optional_timeout(
            _qt_shell_runtime_write_control,
            {
                "action": "set_property",
                "name": str(cmd[1] or ""),
                "value": cmd[2],
                "ts": time.time(),
            },
            timeout_sec=timeout_sec,
        )
    if (
        command_name == "loadfile"
        and len(cmd) in (4, 5)
        and str(cmd[2] or "").strip().lower() == "replace"
    ):
        stream = str(cmd[1] or "").strip()
        option_arg: str | None = None
        if len(cmd) == 5 and str(cmd[3] or "").strip() == "-1":
            option_arg = str(cmd[4] or "").strip()
        elif len(cmd) == 4 and str(cmd[3] or "").strip() != "-1":
            option_arg = str(cmd[3] or "").strip()
        parsed_opts = _parse_mpv_loadfile_opts(option_arg) if option_arg else None
        if stream and parsed_opts:
            allowed_keys = {"audio-file", "audio-files-append", "start"}
            audio_vals: list[str] = []
            start_vals: list[str] = []
            can_rewrite = all(opt_key in allowed_keys for opt_key, _ in parsed_opts)
            if can_rewrite:
                for opt_key, opt_val in parsed_opts:
                    if opt_key in ("audio-file", "audio-files-append"):
                        audio_vals.append(opt_val.strip())
                    elif opt_key == "start":
                        start_vals.append(opt_val.strip())
                if len(audio_vals) <= 1 and len(start_vals) <= 1:
                    audio = audio_vals[0] if audio_vals else ""
                    parsed_start_pos: float | None = None
                    start_valid = True
                    if start_vals:
                        try:
                            raw_start_float = float(start_vals[0])
                        except (TypeError, ValueError):
                            start_valid = False
                        else:
                            if not math.isfinite(raw_start_float) or raw_start_float < 0.0:
                                start_valid = False
                            else:
                                parsed_start_pos = _normalize_start_pos(raw_start_float)
                    if start_valid and (audio or start_vals):
                        load_payload: dict[str, Any] = {
                            "action": "load_stream",
                            "stream": stream,
                            "ts": time.time(),
                        }
                        if audio:
                            load_payload["audio"] = audio
                        if parsed_start_pos is not None:
                            load_payload["start_pos"] = parsed_start_pos
                        return _call_with_optional_timeout(
                            _qt_shell_runtime_write_control,
                            load_payload,
                            timeout_sec=timeout_sec,
                        )
    return _call_with_optional_timeout(
        _qt_shell_runtime_write_control,
        {
            "action": "command",
            "command": cmd,
            "ts": time.time(),
        },
        timeout_sec=timeout_sec,
    )


def _qt_shell_runtime_control_wait_sec() -> float:
    raw = (os.getenv("RELAYTV_QT_RUNTIME_CONTROL_WAIT_SEC") or "").strip()
    if raw:
        try:
            return max(0.0, min(float(raw), 5.0))
        except Exception:
            pass
    return 1.2


def _qt_shell_runtime_seek_wait_sec() -> float:
    raw = (os.getenv("RELAYTV_QT_RUNTIME_SEEK_WAIT_SEC") or "").strip()
    if raw:
        try:
            return max(_qt_shell_runtime_control_wait_sec(), min(float(raw), 8.0))
        except Exception:
            pass
    return max(3.5, _qt_shell_runtime_control_wait_sec())


def _qt_shell_runtime_pause_wait_sec() -> float:
    raw = (os.getenv("RELAYTV_QT_RUNTIME_PAUSE_WAIT_SEC") or "").strip()
    if raw:
        try:
            return max(0.0, min(float(raw), 2.0))
        except Exception:
            pass
    return min(0.3, _qt_shell_runtime_control_wait_sec())


def _qt_shell_runtime_pause_timeout_tolerable(result: dict[str, Any]) -> bool:
    if not isinstance(result, dict):
        return False
    if str(result.get("error") or "").strip().lower() != "timeout_or_unavailable":
        return False
    try:
        telemetry = qt_shell_runtime_telemetry(max_age_sec=3.0)
    except Exception:
        telemetry = {}
    if isinstance(telemetry, dict) and bool(telemetry.get("alive")):
        return True
    return _qt_shell_running()


def _qt_shell_runtime_wait_for_ack(
    request_id: str, *, timeout_sec: float | None = None
) -> dict[str, Any]:
    rid = str(request_id or "").strip()
    if not rid:
        return {
            "ok": False,
            "observed": False,
            "reason": "missing_request_id",
            "request_id": "",
            "telemetry": {},
        }
    wait_sec = (
        _qt_shell_runtime_control_wait_sec()
        if timeout_sec is None
        else max(0.0, float(timeout_sec))
    )
    deadline = time.monotonic() + wait_sec
    telemetry: dict[str, Any] = {}
    while True:
        telemetry = qt_shell_runtime_telemetry(max_age_sec=max(wait_sec + 1.0, 3.0))
        if (
            str(telemetry.get("last_control_request_id") or "") == rid
            and telemetry.get("last_control_handled") is not None
        ):
            ok = telemetry.get("last_control_ok")
            if ok is False:
                return {
                    "ok": False,
                    "observed": True,
                    "reason": "control_failed",
                    "request_id": rid,
                    "telemetry": telemetry,
                }
            return {
                "ok": True,
                "observed": True,
                "reason": "control_acknowledged",
                "request_id": rid,
                "telemetry": telemetry,
            }
        if time.monotonic() >= deadline:
            return {
                "ok": False,
                "observed": False,
                "reason": "timeout_or_unavailable",
                "request_id": rid,
                "telemetry": telemetry,
            }
        time.sleep(0.05)


def _qt_shell_runtime_finalize_control_result(
    result: dict[str, Any], *, timeout_sec: float | None = None
) -> dict[str, Any]:
    if not isinstance(result, dict) or result.get("error") != "success":
        return result
    if result.get("ack_observed") is True:
        return result
    request_id = str(result.get("request_id") or "").strip()
    if not request_id:
        return result
    ack = _qt_shell_runtime_wait_for_ack(request_id, timeout_sec=timeout_sec)
    if ack.get("ok") is True:
        out = dict(result)
        out.update(
            {
                "ack_observed": True,
                "ack_reason": str(ack.get("reason") or "control_acknowledged"),
                "request_id": request_id,
            }
        )
        return out
    telemetry = dict(ack.get("telemetry") or {})
    return {
        "error": str(ack.get("reason") or "control_failed"),
        "request_id": request_id,
        "ack_observed": bool(ack.get("observed")),
        "ack_reason": str(ack.get("reason") or "control_failed"),
        "detail": str(telemetry.get("last_control_error") or "qt runtime control ack unavailable"),
    }


def _qt_shell_runtime_submit_control(
    payload: dict[str, Any], *, timeout_sec: float | None = None
) -> dict[str, Any]:
    """Publish one Qt control request (socket first, control-file fallback)."""
    with _QT_SHELL_RUNTIME_CONTROL_LOCK:
        result = _call_with_optional_timeout(
            _qt_shell_runtime_write_control,
            payload,
            timeout_sec=timeout_sec,
        )
        return _qt_shell_runtime_finalize_control_result(
            result,
            timeout_sec=timeout_sec,
        )


def _qt_shell_runtime_submit_command(
    cmd_list: list, *, timeout_sec: float | None = None
) -> dict[str, Any]:
    """Serialize an mpv-shaped command through the Qt control channel."""
    # Fenced socket commands are serialized by the Qt main thread. Keep
    # the single-slot control file serialized through acknowledgement.
    fenced = _control_generation.get() is not None
    with nullcontext() if fenced else _QT_SHELL_RUNTIME_CONTROL_LOCK:
        result = _call_with_optional_timeout(
            _qt_shell_runtime_command,
            cmd_list,
            timeout_sec=timeout_sec,
        )
        result = _qt_shell_runtime_finalize_control_result(result, timeout_sec=timeout_sec)
        if fenced and "superseded" in str(result.get("detail", "")):
            raise HTTPException(409, "superseded")
        return result


def _qt_runtime_active(*, require_active_session: bool = True) -> bool:
    """Best-effort native Qt runtime activity check when mpv IPC is unavailable."""
    if not _qt_shell_running():
        return False
    snap = _qt_shell_runtime_snapshot(max_age_sec=3.0)
    if not isinstance(snap, dict):
        return False

    path = str(snap.get("mpv_runtime_path") or "").strip()
    playback_active = snap.get("mpv_runtime_playback_active")
    stream_load_attempted = snap.get("mpv_runtime_stream_load_attempted")
    stream_loaded = snap.get("mpv_runtime_stream_loaded")
    playback_started = snap.get("mpv_runtime_playback_started")
    runtime_paused = snap.get("mpv_runtime_paused")
    core_idle = snap.get("mpv_runtime_core_idle")
    eof_reached = snap.get("mpv_runtime_eof_reached")
    mpv_runtime_error = str(snap.get("mpv_runtime_error") or "").strip().lower()
    sample_detail = str(snap.get("mpv_runtime_sample_detail") or "").strip().lower()
    native_visible = bool(path)
    paused_loaded = (
        runtime_paused is True and (stream_loaded is True or bool(path)) and eof_reached is not True
    )
    if isinstance(playback_active, bool):
        native_visible = playback_active
        if (
            (not native_visible)
            and (stream_loaded is True or playback_started is True)
            and (core_idle is not True)
        ):
            # Keep visual runtime considered active while stream is loaded and
            # not explicitly idle, even if heartbeat lags transiently.
            native_visible = True
    if (not native_visible) and paused_loaded:
        native_visible = True
    pending_start = (
        (stream_load_attempted is True)
        and (eof_reached is not True)
        and (core_idle is not True)
        and not mpv_runtime_error.startswith("loadfile_failed")
        and not sample_detail.startswith("loadfile_failed")
        and not sample_detail.startswith("stream_load_skipped")
    )
    if (not native_visible) and pending_start:
        native_visible = True
    playback_ended = (eof_reached is True) and (core_idle is True)
    telemetry_active = bool(
        (
            playback_started is True
            or paused_loaded
            or pending_start
            or (stream_loaded is True and core_idle is not True)
            or (native_visible and core_idle is not True)
        )
        and (not playback_ended)
    )

    global _QT_RUNTIME_ACTIVE_LAST_TS
    now_ts = time.time()
    if native_visible:
        _QT_RUNTIME_ACTIVE_LAST_TS = now_ts

    if not require_active_session:
        return native_visible or telemetry_active

    sess = str(getattr(state, "SESSION_STATE", "") or "").strip().lower()
    has_now = isinstance(getattr(state, "NOW_PLAYING", None), dict)
    if not (sess in ("playing", "paused") or has_now or playback_transitioning()):
        # Self-heal after transient state clears: if native telemetry says media is
        # active, keep the runtime marked playing and let /status repair session.
        return telemetry_active
    if native_visible or telemetry_active:
        return True

    # Native health can momentarily flap delegate/native during launch; keep
    # session active briefly when an item is loaded to avoid false idle clears.
    try:
        grace = float(
            os.getenv("RELAYTV_QT_RUNTIME_PLAYING_GRACE_SEC")
            or os.getenv("RELAYTV_SHELL_V2_NATIVE_PLAYING_GRACE_SEC")
            or "3.0"
        )
    except Exception:
        grace = 3.0
    grace = max(0.0, min(30.0, grace))
    if (
        has_now
        and (not playback_ended)
        and (now_ts - float(_QT_RUNTIME_ACTIVE_LAST_TS or 0.0)) <= grace
    ):
        return True
    return False


def _is_playing() -> bool:
    """Best-effort check whether the active playback backend is running."""
    if _qt_shell_backend_enabled():
        if _qt_runtime_uses_external_mpv():
            return _qt_external_mpv_running()
        # Prevent startup races from collapsing active playback back to idle.
        if _qt_shell_running() and playback_transitioning():
            return True
        # In Qt backend, an idle shell may be running without active media.
        # Prefer core-idle probes over raw socket existence to avoid
        # misclassifying a black idle surface as active playback.
        if _qt_shell_running() and os.path.exists(IPC_PATH):
            try:
                props = mpv_get_many(["core-idle"])
                core_idle = props.get("core-idle")
                if core_idle is True:
                    return _qt_runtime_active(require_active_session=True)
                if core_idle is None and not mpv_get_many(["path"]).get("path"):
                    snap, _ = _qt_mpv_sample(["path"])
                    if _qt_ipc_recovering(snap):
                        return _qt_runtime_active(require_active_session=True)
            except Exception:
                pass
            return True
        return _qt_runtime_active(require_active_session=True)

    global MPV_PROC
    if MPV_PROC is None:
        return False
    try:
        if MPV_PROC.poll() is not None:
            return False
    except Exception:
        return False
    return True


def is_playing() -> bool:
    """Public wrapper used by routes/UI."""
    return _is_playing()


def _persist_runtime_volume_before_stop() -> None:
    """Best-effort persist of the live runtime volume before shell teardown."""
    try:
        volume = mpv_get("volume")
    except Exception:
        return
    try:
        if volume is None:
            return
        raw_val = float(volume)
        if not math.isfinite(raw_val):
            return
        value = max(0.0, min(200.0, raw_val))
    except Exception:
        return
    try:
        current_settings = state.get_settings() if hasattr(state, "get_settings") else {}
        persisted_raw = (
            current_settings.get("volume") if isinstance(current_settings, dict) else None
        )
        if persisted_raw is not None:
            persisted_val = max(0.0, min(200.0, float(persisted_raw)))
            if math.isfinite(persisted_val) and abs(value - persisted_val) < 1e-6:
                return
    except Exception:
        pass
    try:
        state.update_settings({"volume": value})
    except Exception:
        pass


def _terminate_mpv_process(proc: subprocess.Popen | None, *, timeout: float = 3.0) -> None:
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=1)
            except Exception:
                pass
        except Exception:
            pass


def stop_mpv(*, restart_splash: bool = True):
    """Tear down the mpv process.

    Deliberately does *not* retire playback intents. start_mpv calls this to
    clear the previous process before starting the new one, as do its
    video-output fallbacks, so retiring here made every cold start supersede
    itself: the play that had just loaded found it no longer owned the intent
    and published nothing — no history, no now_playing, no watchdog.

    Retirement belongs to the transitions that mean "the user is done with
    this item", which live in playback_service.
    """
    global MPV_PROC
    _clear_dismiss_file("standalone_mpv")
    if restart_splash and _drm_qt_enabled() and stop_playback_keep_qt_shell():
        return
    _persist_runtime_volume_before_stop()
    _stop_qt_shell()
    _reset_mpv_up_next_state()
    _reset_live_stream_stall_state()
    _reset_playback_seek_state()
    _ACTIVE_HTTP_HEADERS.clear()
    _ACTIVE_YTDL_OVERRIDES.clear()
    _ACTIVE_LANG_OVERRIDES.clear()
    _clear_active_audio_volume_state()
    _mpv_cache_clear_media_state()
    _set_mpv_process_start_option_active(False)
    _terminate_mpv_process(MPV_PROC)
    MPV_PROC = None
    _cleanup_ipc_socket()

    if restart_splash:
        restart_idle_surface()


def restart_idle_surface() -> None:
    """Restore the configured display after playback teardown."""
    if _qt_shell_backend_enabled():
        if _idle_qt_shell_enabled():
            ensure_qt_shell_idle(force=True)
        elif _x11_idle_notifications_available():
            try:
                from . import x11_overlay

                x11_overlay.start_overlay()
            except Exception:
                pass
    else:
        start_splash_screen()


def stop_playback_keep_qt_shell() -> bool:
    """Stop current media while keeping Qt shell alive for idle UI/toasts."""
    if _drm_qt_enabled() and not _qt_shell_running():
        return False
    if not _qt_shell_backend_enabled():
        return False
    if not _idle_qt_shell_enabled():
        return False
    _persist_runtime_volume_before_stop()
    try:
        mpv_command(["playlist-clear"])
    except Exception:
        pass
    try:
        _clear_mpv_playlist_before_current()
        _clear_mpv_playlist_after_current()
    except Exception:
        pass
    try:
        result = mpv_command(["stop"])
    except Exception:
        return False
    if not isinstance(result, dict) or result.get("error") != "success":
        return False
    _reset_mpv_up_next_state()
    _mpv_cache_update(
        {
            "path": "",
            "pause": False,
            "time-pos": None,
            "duration": None,
            "core-idle": True,
            "eof-reached": False,
            "playlist-pos": None,
            "playlist-count": 0,
        }
    )
    return True


def _has_x11_display() -> bool:
    """Best-effort check for an X11 display inside the container."""
    disp = (os.getenv("DISPLAY") or "").strip()
    if not disp:
        return False

    # Local X11 display endpoints should have a matching unix socket.
    # For TCP/SSH forwarded displays keep permissive detection.
    raw = disp
    if raw.startswith("unix/"):
        raw = raw[len("unix/") :]
    if raw.startswith(":"):
        num = raw[1:].split(".", 1)[0].strip()
        if num.isdigit():
            return os.path.exists(f"/tmp/.X11-unix/X{num}")
    return True


def _wayland_display_name() -> str:
    explicit = (os.getenv("WAYLAND_DISPLAY") or "").strip()
    if explicit:
        return explicit
    runtime_dir = (os.getenv("XDG_RUNTIME_DIR") or "").strip()
    if not runtime_dir:
        return ""
    try:
        names = sorted(os.listdir(runtime_dir))
    except Exception:
        return ""
    for name in names:
        if not str(name).startswith("wayland-"):
            continue
        try:
            path = os.path.join(runtime_dir, str(name))
            if os.path.exists(path):
                return str(name)
        except Exception:
            continue
    return ""


def _has_wayland_display() -> bool:
    name = _wayland_display_name()
    if not name:
        return False
    if os.path.isabs(name):
        return os.path.exists(name)
    runtime_dir = (os.getenv("XDG_RUNTIME_DIR") or "").strip()
    if runtime_dir and os.path.exists(os.path.join(runtime_dir, name)):
        return True
    # Keep permissive fallback for CI/tests/container sessions where env is
    # explicitly set but runtime socket probing is restricted.
    if (os.getenv("WAYLAND_DISPLAY") or "").strip():
        return True
    return _host_session_type() == "wayland"


def _overlay_osd_debug_enabled() -> bool:
    v = (
        (os.getenv("RELAYTV_OVERLAY_OSD_DEBUG") or os.getenv("OVERLAY_OSD_DEBUG") or "")
        .strip()
        .lower()
    )
    return v in ("1", "true", "yes", "on")


def _x11_overlay_enabled() -> bool:
    return (os.getenv("RELAYTV_X11_OVERLAY") or "0").strip().lower() in ("1", "true", "yes", "on")


def _x11_mode_active(selected_mode: str | None = None) -> bool:
    """Return True when RelayTV should behave as X11 for notifications/OSD."""
    mode = (selected_mode or "").strip().lower()
    if not mode:
        mode = (
            (
                (getattr(state, "get_settings", lambda: {})().get("video_mode"))
                or runtime_config.snapshot().raw("RELAYTV_VIDEO_MODE", "")
                or os.getenv("RELAYTV_MODE", "")
                or ""
            )
            .strip()
            .lower()
        )
    if mode == "x11":
        return True
    if mode == "drm":
        return False

    # auto/unknown: infer from display/session. In containers XDG_SESSION_TYPE may
    # be empty even when X11 forwarding is active, so DISPLAY is the primary signal.
    xdg = os.getenv("XDG_SESSION_TYPE", "").strip().lower()
    if xdg == "wayland":
        return False
    return _has_x11_display()


_LANG_ISO_MAP: dict[str, list[str]] = {
    code: list(equivalents) for code, equivalents in MEDIA_LANG_ISO_MAP.items()
}


def _format_mpv_lang_list(raw: str) -> str:
    """Format a comma-separated list of language tags for mpv's --alang / --slang options."""
    from . import mpv_options

    return mpv_options.format_mpv_lang_list(
        raw,
        iso_map=_LANG_ISO_MAP,
        normalize_fn=normalize_media_lang_list,
    )


def _is_jellyfin_provider(provider: str | None) -> bool:
    return str(provider or "").strip().lower() in {"jellyfin", "emby"}


def _effective_audio_lang(
    settings: dict[str, Any] | None = None,
    *,
    provider: str | None = None,
) -> str:
    """Resolve preferred audio language priority list from settings or runtime config."""
    s = settings if isinstance(settings, dict) else getattr(state, "get_settings", lambda: {})()
    if provider is None:
        if _PENDING_LOAD_PROVIDER:
            provider = str(_PENDING_LOAD_PROVIDER).strip().lower()
        else:
            now = state.get_now_playing() if hasattr(state, "get_now_playing") else {}
            provider = str((now or {}).get("provider") or "").strip().lower()
    household = normalize_media_lang_list(
        s.get("audio_lang") or runtime_config.snapshot().raw("RELAYTV_AUDIO_LANG") or "",
        allow_off=False,
    )
    if _is_jellyfin_provider(provider):
        jf = normalize_media_lang_list(
            s.get("jellyfin_audio_lang")
            or runtime_config.snapshot().raw("RELAYTV_JELLYFIN_AUDIO_LANG")
            or "",
            allow_off=False,
        )
        return jf or household
    return household


def _effective_sub_lang(
    settings: dict[str, Any] | None = None,
    *,
    provider: str | None = None,
) -> str:
    """Resolve preferred subtitle language priority list from settings or runtime config."""
    s = settings if isinstance(settings, dict) else getattr(state, "get_settings", lambda: {})()
    if provider is None:
        if _PENDING_LOAD_PROVIDER:
            provider = str(_PENDING_LOAD_PROVIDER).strip().lower()
        else:
            now = state.get_now_playing() if hasattr(state, "get_now_playing") else {}
            provider = str((now or {}).get("provider") or "").strip().lower()
    household = normalize_media_lang_list(
        s.get("sub_lang") or runtime_config.snapshot().raw("RELAYTV_SUB_LANG") or "",
        allow_off=True,
    )
    if _is_jellyfin_provider(provider):
        jf = normalize_media_lang_list(
            s.get("jellyfin_sub_lang")
            or runtime_config.snapshot().raw("RELAYTV_JELLYFIN_SUB_LANG")
            or "",
            allow_off=True,
        )
        return jf or household
    return household


def _demuxer_max_back_bytes(settings: dict[str, Any] | None = None) -> str:
    """Resolve back-buffer size for demuxer seekable DVR cache."""
    s = settings if isinstance(settings, dict) else getattr(state, "get_settings", lambda: {})()
    explicit = (
        (os.getenv("RELAYTV_DEMUXER_MAX_BACK_BYTES") or "").strip()
        or str(s.get("demuxer_max_back_bytes") or "").strip()
        or runtime_config.snapshot().raw("RELAYTV_DEMUXER_MAX_BACK_BYTES")
    )
    if explicit:
        return explicit
    arm_machine = (platform.machine() or "").lower() in ("aarch64", "arm64")
    tune_enabled = _env_bool("RELAYTV_MPV_AUTO_TUNE", False)
    try:
        profile = dict(video_profile.get_profile() or {}) if tune_enabled else {}
    except Exception:
        profile = {}
    decode_profile = str(profile.get("decode_profile") or "").strip().lower()
    if arm_machine or decode_profile == "arm_safe":
        return "128MiB"
    return "256MiB"


def _interactive_mpv(mode: str) -> bool:
    return mode in ("x11", "wayland") and (
        os.getenv("RELAYTV_MODE") or ""
    ).strip().lower() != "headless"


def _spawn_standalone_mpv(
    args: list[str], env: Mapping[str, str], mode: str,
) -> subprocess.Popen:
    # Allocate credentials only at spawn, never for an argv preview or a
    # seamless loadfile. Put global options before the per-file group.
    try:
        if (
            _interactive_mpv(mode)
            and cursor_policy.dismiss_button_enabled()
            and os.path.isfile(_DISMISS_SCRIPT)
        ):
            token_file = _issue_dismiss_file("standalone_mpv")
            boundary = next(
                (i for i, arg in enumerate(args) if arg in ("--{", "--")), len(args)
            )
            # A replacement --script-opts would erase earlier appends (Pi HLS).
            args = args[:boundary] + [
                f"--script={_DISMISS_SCRIPT}",
                f"--script-opts-append=relaytv_dismiss-token_file={token_file}",
                f"--script-opts-append=relaytv_dismiss-dismiss_url={_dismiss_url()}",
                f"--script-opts-append=relaytv_dismiss-timeout_ms={cursor_policy.cursor_autohide_timeout_ms()}",
            ] + args[boundary:]
        return subprocess.Popen(args, env=display_child_env(env))
    except Exception:
        _clear_dismiss_file("standalone_mpv")
        raise


def _build_mpv_args(
    stream_url: str,
    audio_url: str | None,
    mode: str,
    start_pos: float | None = None,
    *,
    http_headers: dict[str, str] | None = None,
    ytdl_format_override: str | None = None,
    ytdl_raw_options_override: str | None = None,
) -> list[str]:
    """Build mpv command line with minimal app-managed options.

    Keep mpv mostly default-driven and only set options required for RelayTV
    control/session behavior.
    """
    from . import mpv_options

    settings = getattr(state, "get_settings", lambda: {})()
    debug = _env_bool("MPV_DEBUG") or _env_bool("RELAYTV_DEBUG")
    extra = mpv_options.filter_protected_extra_args(_split_env_args("MPV_ARGS"))
    extra.extend(video_profile.verified_mpv_options())
    extra.extend(_pi_hls_options(settings))
    # Additional profile tuning remains opt-in.
    tune_enabled = _env_bool("RELAYTV_MPV_AUTO_TUNE", False)
    try:
        runtime_profile = dict(video_profile.get_profile() or {}) if tune_enabled else {}
    except Exception:
        runtime_profile = {}
    decode_profile = str(runtime_profile.get("decode_profile") or "").strip().lower()

    # Always log. The mpv and Qt external_mpv backends launch through here, and
    # gating this on debug left last_playback_error reading a file those
    # backends never create — or worse, a stale one from an earlier session.
    log_file = (os.getenv("MPV_LOG_FILE") or "").strip() or _mpv_log_path()
    mpv_args: list[str] = [
        "mpv",
        "--fs",
        "--keep-open=no",
        f"--input-ipc-server={IPC_PATH}",
    ]

    # Enable file logging if requested.
    if not _has_opt(mpv_args + extra, "--load-scripts"):
        mpv_args.append("--load-scripts=no")
    if log_file and not _has_opt(mpv_args + extra, "--log-file"):
        _ensure_private_log_file(log_file)
        mpv_args.append(f"--log-file={log_file}")
    else:
        _ensure_private_log_file(_mpv_log_path())

    if debug and not _has_opt(mpv_args + extra, "--msg-level"):
        mpv_args.append("--msg-level=all=debug")

    # Enable seekable demuxer cache and back-buffer for live stream DVR rewind.
    if not _has_opt(mpv_args + extra, "--force-seekable"):
        mpv_args.append("--force-seekable=yes")
    if not _has_opt(mpv_args + extra, "--demuxer-seekable-cache"):
        mpv_args.append("--demuxer-seekable-cache=yes")
    back_bytes = _demuxer_max_back_bytes(settings)
    if not _has_opt(mpv_args + extra, "--demuxer-max-back-bytes"):
        mpv_args.append(f"--demuxer-max-back-bytes={back_bytes}")
    rtsp_mode = _normalize_rtsp_transport(os.getenv("RELAYTV_RTSP_TRANSPORT"))
    if rtsp_mode and not _has_opt(mpv_args + extra, "--rtsp-transport"):
        mpv_args.append(f"--rtsp-transport={rtsp_mode}")

    # Safe hardware decode default (auto-safe); operators can opt into v4l2m2m-copy via RELAYTV_MPV_HWDEC or MPV_ARGS.
    mode_norm = (mode or "auto").strip().lower()
    if _interactive_mpv(mode_norm) and not _has_opt(extra, "--cursor-autohide"):
        mpv_args.append(f"--cursor-autohide={cursor_policy.mpv_cursor_autohide_value()}")
    env_mode_norm = (os.getenv("RELAYTV_MODE") or "").strip().lower()
    raw_hwdec = (os.getenv("RELAYTV_MPV_HWDEC") or "").strip()
    eff_hwdec = raw_hwdec or DEFAULT_SAFE_HWDEC
    headless_without_gpu = (
        (mode_norm == "headless" or env_mode_norm == "headless")
        and not raw_hwdec
        and not os.path.exists("/dev/dri")
    )
    if eff_hwdec and not headless_without_gpu and not _has_opt(mpv_args + extra, "--hwdec"):
        mpv_args.append(f"--hwdec={eff_hwdec}")

    # Keep defaults mostly mpv-driven, but allow a lightweight ARM safety net
    # for sync stability when users do not provide an explicit profile.
    arm_fast_default = _env_bool("RELAYTV_ARM_FAST_PROFILE", False)
    arm_machine = (platform.machine() or "").lower() in ("aarch64", "arm64")
    if (
        arm_fast_default
        and (arm_machine or decode_profile == "arm_safe")
        and not _has_opt(mpv_args + extra, "--profile")
    ):
        mpv_args.append("--profile=fast")

    # File-scoped options are collected here and wrapped in a --{ ... --}
    # group around the stream URL. Passing them as globals would make them
    # stick on the mpv process, so every later `loadfile` on a reused player
    # would inherit the first video's external audio track / start pos.
    file_opts: list[str] = []
    if audio_url:
        file_opts.append(f"--audio-file={audio_url}")

    headers = http_headers or {}
    if headers.get("User-Agent"):
        mpv_args.append(f"--user-agent={headers['User-Agent']}")
    if headers.get("Referer"):
        mpv_args.append(f"--referrer={headers['Referer']}")

    start_value = _mpv_start_option_value(start_pos)
    if start_value:
        file_opts.append(f"--start={start_value}")

    # In X11 sessions, route notifications through RelayTV's overlay and
    # suppress mpv playback banners/messages that can appear on every file start.
    suppress_mpv_osd = _x11_mode_active(mode) or _x11_mode_active(None) or _x11_overlay_enabled()
    if suppress_mpv_osd:
        mpv_args += [
            "--osd-level=0",
            "--osd-playing-msg=",
            "--term-playing-msg=",
            "--osc=no",
        ]
    if _overlay_osd_debug_enabled():
        debug_log(
            "osd",
            f"build_mpv_args mode={mode!r} x11_selected={_x11_mode_active(mode)} x11_env={_x11_mode_active(None)} x11_overlay={_x11_overlay_enabled()} suppress_mpv_osd={suppress_mpv_osd}",
        )

    # Keep mpv defaults, but honor explicit operator/UI audio-device selection
    # when provided so deployments can target the correct HDMI/ALSA sink.
    audio_dev = _effective_audio_device(settings)
    if audio_dev:
        mpv_args.append(f"--audio-device={audio_dev}")

    # Persisted user volume should survive track changes and app restarts.
    volume = _configured_start_volume()
    mpv_args.append(f"--volume={volume:g}")

    provider_hint = _provider_hint_for_stream(stream_url, fallback_now_playing=True)
    ytdl_allowed = _env_bool("RELAYTV_MPV_YTDL", True) and (
        not _should_force_ytdl_off(stream_url, provider_hint)
    )
    if ytdl_allowed:
        mpv_args.append("--ytdl=yes")
        ytdl_path = (os.getenv("RELAYTV_MPV_YTDL_PATH") or "yt-dlp").strip()
        mpv_args.append(f"--script-opts=ytdl_hook-ytdl_path={ytdl_path}")
        ytdl_format = (
            str(ytdl_format_override).strip()
            if ytdl_format_override is not None
            else _effective_ytdl_format(settings, provider=provider_hint)
        )

        if ytdl_format:
            mpv_args.append(f"--ytdl-format={ytdl_format}")
        ytdl_raw = (
            str(ytdl_raw_options_override).strip()
            if ytdl_raw_options_override is not None
            else (os.getenv("RELAYTV_MPV_YTDL_RAW_OPTIONS") or "").strip()
        )
        if ytdl_raw:
            mpv_args.append(f"--ytdl-raw-options={ytdl_raw}")
        if _is_rtsp_stream(stream_url, provider_hint):
            # Disable ytdl_hook per-file only so a cold-started RTSP player can
            # still seamlessly load ytdl_hook-backed streams later.
            file_opts.append("--ytdl=no")
    else:
        mpv_args.append("--ytdl=no")

    # Video output mode
    mode = (mode or "auto").strip().lower()
    if mode == "drm":
        # DRM/KMS requires explicit VO/context selection.
        mpv_args += [
            "--vo=gpu",
            "--gpu-context=drm",
            f"--script={_DRM_NOTIFY_SCRIPT}",
        ]
        _append_drm_output_args(mpv_args, extra, settings)

    sub_lang = _effective_sub_lang(settings, provider=provider_hint)
    if sub_lang:
        sub_off = sub_lang == "off"
        if sub_off:
            mpv_args.append("--sid=no")
        else:
            formatted_sub = _format_mpv_lang_list(sub_lang)
            if formatted_sub:
                mpv_args.append("--sub-auto=fuzzy")
                mpv_args.append(f"--slang={formatted_sub}")

    audio_lang = _effective_audio_lang(settings, provider=provider_hint)
    if audio_lang:
        formatted_audio = _format_mpv_lang_list(audio_lang)
        if formatted_audio:
            mpv_args.append(f"--alang={formatted_audio}")
    # Keep base-wins cold-start precedence (matching warm reuse in _load_stream_in_existing_mpv);
    # protected structural flags were already stripped from extra above.
    mpv_args = _first_wins_dedupe(mpv_args + extra)
    if file_opts:
        if str(stream_url).startswith("-"):
            mpv_args.extend(["--{", *file_opts, "--", stream_url, "--}"])
        else:
            mpv_args.extend(["--{", *file_opts, stream_url, "--}"])
    else:
        mpv_args.extend(["--", stream_url])
    return mpv_args


def _video_output_healthy(timeout: float = 2.0) -> bool:
    """Best-effort check that mpv has an active video output path."""
    deadline = time.time() + max(0.1, timeout)
    native_age = max(0.5, min(timeout, 1.5))
    while time.time() < deadline:
        if not _is_playing():
            return False
        native_state = _qt_shell_runtime_output_state(max_age_sec=native_age)
        if native_state is not None:
            has_video = bool(native_state.get("current_vo"))
            has_audio = bool(native_state.get("current_ao")) or isinstance(
                native_state.get("aid"), int
            )
            degraded = native_state.get("sample_detail") == "property_read_degraded"
            playback_active = bool(native_state.get("playback_active"))
            if has_video or (degraded and playback_active):
                return True
            if has_audio:
                return False
            time.sleep(0.1)
            continue
        try:
            props = mpv_get_many(["current-vo", "video-params", "audio-params"])
        except Exception:
            props = {}

        cur_vo = props.get("current-vo")
        vparams = props.get("video-params")
        aparams = props.get("audio-params")

        has_video = bool(cur_vo) or isinstance(vparams, dict)
        has_audio = isinstance(aparams, dict)
        if has_video:
            return True

        # If we only have audio after startup settles, treat as video init failure.
        if has_audio:
            return False

        time.sleep(0.1)
    return False


def _drm_no_video_fallback_allowed() -> bool:
    return _env_bool("RELAYTV_DRM_VIDEO_FALLBACK_TO_X11", True)


def _configured_start_volume() -> float:
    """Return persisted/default startup volume clamped to mpv's 0..200 range."""
    settings = getattr(state, "get_settings", lambda: {})()
    configured_volume = settings.get("volume")
    try:
        return max(0.0, min(200.0, float(configured_volume)))
    except Exception:
        return 100.0


def _configured_explicit_audio_device(settings: dict[str, Any] | None = None) -> str:
    s = settings if isinstance(settings, dict) else getattr(state, "get_settings", lambda: {})()
    raw_setting = str(s.get("audio_device") or "").strip()
    if raw_setting:
        return "" if raw_setting.lower() == "auto" else raw_setting
    raw_env = str(runtime_config.snapshot().raw("MPV_AUDIO_DEVICE") or "").strip()
    return "" if raw_env.lower() == "auto" else raw_env


def _effective_audio_device(settings: dict[str, Any] | None = None) -> str:
    """Resolve audio device preference with auto-detect fallback.

    Priority:
      1) Persisted settings `audio_device`
      2) Explicit env `MPV_AUDIO_DEVICE`
      3) Best-effort hardware detect from `devices.detect_audio_device()`
    """
    s = settings if isinstance(settings, dict) else getattr(state, "get_settings", lambda: {})()
    explicit = _configured_explicit_audio_device(s)
    if explicit:
        return devices.normalize_audio_device_for_mpv(explicit)

    connector = normalize_drm_connector(
        s.get("drm_connector") or runtime_config.snapshot().raw("RELAYTV_DRM_CONNECTOR") or ""
    )
    try:
        detected = (devices.detect_audio_device(connector) or "").strip()
    except Exception:
        detected = ""
    return detected


def _audio_device_explicitly_configured(settings: dict[str, Any] | None = None) -> bool:
    return bool(_configured_explicit_audio_device(settings))


def _audio_output_ready() -> bool:
    native_state = _qt_shell_runtime_output_state(max_age_sec=1.5)
    if native_state is not None:
        ao = str(native_state.get("current_ao") or "").strip()
        aid = native_state.get("aid")
        if ao:
            return True
        if isinstance(aid, int) and not isinstance(aid, bool) and aid > 0:
            return True
        sample_detail = str(native_state.get("sample_detail") or "").strip().lower()
        if sample_detail in _QT_IPC_RECOVERY:
            # Avoid switching audio devices while the watchdog owns recovery.
            return True
        if sample_detail == "property_read_degraded" and native_state.get("playback_active"):
            return True
        if not (sample_detail.startswith("subprocess_runtime") and not ao and aid is None):
            return False
    try:
        props = mpv_get_many(["current-ao", "audio-params", "current-tracks/audio/id"])
    except Exception:
        return False
    if isinstance(props.get("audio-params"), dict):
        return True
    ao = props.get("current-ao")
    if isinstance(ao, str) and ao.strip():
        return True
    aid = props.get("current-tracks/audio/id")
    return isinstance(aid, (int, float)) and int(aid) > 0


def _recover_audio_output_if_needed(settings: dict[str, Any] | None = None) -> None:
    """Best-effort audio recovery after startup.

    If no explicit audio device is configured and AO didn't initialize, fall back
    to mpv auto sink/device selection and reselect audio track.
    """
    # Give mpv a brief moment to settle after initial startup.
    time.sleep(0.08)
    if _audio_output_ready():
        return
    try:
        mpv_set("aid", "auto")
    except Exception:
        pass
    if _audio_output_ready():
        return
    if _audio_device_explicitly_configured(settings):
        return
    fallback_dev = (_effective_audio_device(settings) or "").strip()
    try:
        mpv_set("audio-device", fallback_dev or "auto")
    except Exception:
        pass
    try:
        mpv_set("aid", "auto")
    except Exception:
        pass


def _sync_mpv_language_preferences(
    settings: dict[str, Any] | None = None,
    *,
    provider: str | None = None,
    reset_when_unset: bool = False,
) -> None:
    """Apply effective provider-scoped audio/subtitle language preferences to live mpv."""
    global _LAST_MPV_SUB_FORCED_OFF, _LAST_MPV_SUB_HIDDEN
    from . import mpv_options

    if settings is None:
        settings = getattr(state, "get_settings", lambda: {})()
    audio_lang = _effective_audio_lang(settings, provider=provider)
    sub_lang = _effective_sub_lang(settings, provider=provider)

    if reset_when_unset:
        if (
            not audio_lang
            and not sub_lang
            and not _ACTIVE_LANG_OVERRIDES
            and not _LAST_MPV_SUB_FORCED_OFF
            and not _LAST_MPV_SUB_HIDDEN
        ):
            return
        if (
            _qt_shell_backend_enabled()
            and (not _qt_runtime_uses_external_mpv())
            and (not os.path.exists(IPC_PATH))
        ):
            idle_snap = _qt_shell_runtime_snapshot(max_age_sec=10.0)
            if (
                isinstance(idle_snap, dict)
                and idle_snap.get("alive") is True
                and idle_snap.get("mpv_runtime_initialized") is not True
            ):
                _ACTIVE_LANG_OVERRIDES.clear()
                _LAST_MPV_SUB_FORCED_OFF = False
                _LAST_MPV_SUB_HIDDEN = False
                return

    prev_audio = _ACTIVE_LANG_OVERRIDES.get("audio_lang", "")
    prev_sub = _ACTIVE_LANG_OVERRIDES.get("sub_lang", "")
    lang_opts: dict[str, object] = {}

    if audio_lang:
        formatted_audio = _format_mpv_lang_list(audio_lang)
        if formatted_audio and (not reset_when_unset or audio_lang != prev_audio):
            lang_opts["audio_lang"] = formatted_audio
        _ACTIVE_LANG_OVERRIDES["audio_lang"] = audio_lang
    elif reset_when_unset and prev_audio:
        lang_opts["audio_lang"] = ""
        _ACTIVE_LANG_OVERRIDES.pop("audio_lang", None)

    sub_forced_for_compute = _LAST_MPV_SUB_FORCED_OFF if reset_when_unset else False
    if sub_lang == "off":
        if not reset_when_unset or prev_sub != "off" or not _LAST_MPV_SUB_FORCED_OFF:
            lang_opts["sub_off"] = True
            lang_opts["sub_lang"] = ""
        _ACTIVE_LANG_OVERRIDES["sub_lang"] = "off"
        _LAST_MPV_SUB_FORCED_OFF = True
    elif sub_lang:
        formatted_sub = _format_mpv_lang_list(sub_lang)
        if formatted_sub and (not reset_when_unset or sub_lang != prev_sub or _LAST_MPV_SUB_FORCED_OFF):
            lang_opts["sub_off"] = False
            lang_opts["sub_lang"] = formatted_sub
        elif reset_when_unset and _LAST_MPV_SUB_FORCED_OFF:
            lang_opts["sub_off"] = False
            lang_opts["sub_lang"] = formatted_sub
        _ACTIVE_LANG_OVERRIDES["sub_lang"] = sub_lang
        _LAST_MPV_SUB_FORCED_OFF = False
    elif reset_when_unset and (prev_sub or _LAST_MPV_SUB_FORCED_OFF):
        lang_opts["sub_off"] = False
        lang_opts["sub_lang"] = ""
        _ACTIVE_LANG_OVERRIDES.pop("sub_lang", None)
        _LAST_MPV_SUB_FORCED_OFF = False
    else:
        _ACTIVE_LANG_OVERRIDES.pop("sub_lang", None)
        _LAST_MPV_SUB_FORCED_OFF = False

    if _LAST_MPV_SUB_HIDDEN and sub_lang != "off":
        lang_opts["sub_visibility"] = True

    if lang_opts:
        updates, _ = mpv_options.compute_load_stream_property_updates(
            lang_opts,
            sub_forced_off=sub_forced_for_compute,
        )
        for prop, value in updates:
            try:
                mpv_set(prop, value)
                if prop == "sub-visibility":
                    _LAST_MPV_SUB_HIDDEN = False
            except Exception:
                pass


def enable_live_subtitle_track(track_id: int) -> None:
    """Undo both item-local Off writes, including the next-load bookkeeping."""
    global _LAST_MPV_SUB_FORCED_OFF, _LAST_MPV_SUB_HIDDEN
    intent = current_playback_intent()
    mpv_set("sid", track_id)
    if not playback_intent_current(intent):
        raise HTTPException(409, "superseded")
    _LAST_MPV_SUB_FORCED_OFF = False
    _LAST_MPV_SUB_HIDDEN = False
    try:
        mpv_set("sub-visibility", True)
    except Exception:
        pass


def disable_live_subtitle_track() -> None:
    """Turn subtitles off for the current item only, and record it for the next load.

    ``sid=no`` and hidden subtitles outlive the item on a reused mpv, so without the
    bookkeeping the next item would silently start with subtitles off. Raises if mpv
    rejects ``sid``; hiding subtitles on top of that is best effort.
    """
    global _LAST_MPV_SUB_FORCED_OFF, _LAST_MPV_SUB_HIDDEN

    intent = current_playback_intent()
    mpv_set("sid", "no")
    if not playback_intent_current(intent):
        raise HTTPException(409, "superseded")
    _LAST_MPV_SUB_FORCED_OFF = True
    # A timed-out set may still have landed, so record it before trying.
    _LAST_MPV_SUB_HIDDEN = True
    try:
        mpv_set("sub-visibility", False)
    except Exception:
        pass


def apply_live_audio_preference(
    settings: dict[str, Any] | None = None,
    *,
    provider: str | None = None,
) -> str:
    """Apply a changed audio preference to live mpv and record it for the next load.

    The loader only sends ``alang`` when it differs from the recorded value, so every
    live change has to go through here rather than setting the property directly.

    Returns the effective audio preference. Raises if mpv rejects it; the recorded
    value then still describes what mpv has, so the next load retries.
    """
    audio_lang = _effective_audio_lang(settings, provider=provider)
    mpv_set("alang", _format_mpv_lang_list(audio_lang))
    if audio_lang:
        _ACTIVE_LANG_OVERRIDES["audio_lang"] = audio_lang
    else:
        _ACTIVE_LANG_OVERRIDES.pop("audio_lang", None)
    return audio_lang


def apply_live_subtitle_preference(
    settings: dict[str, Any] | None = None,
    *,
    provider: str | None = None,
    previous_settings: dict[str, Any] | None = None,
) -> tuple[str, bool]:
    """Apply a changed subtitle preference to live mpv and record it for the next load.

    The loader only re-enables subtitles when ``_LAST_MPV_SUB_FORCED_OFF`` says mpv
    was left at ``sid=no``, so every live change has to go through here rather than
    setting the properties directly. ``previous_settings`` covers an "off" that
    reached mpv without that bookkeeping.

    Returns ``(effective_sub_lang, restored)``, where ``restored`` means this change
    left "off" and track selection was handed back to mpv. Raises if mpv rejects a
    property; the forced-off flag then stays set so the next load retries the reset.
    """
    global _LAST_MPV_SUB_FORCED_OFF, _LAST_MPV_SUB_HIDDEN
    from . import mpv_options

    sub_lang = _effective_sub_lang(settings, provider=provider)
    sub_off = sub_lang == "off"
    was_off = _LAST_MPV_SUB_FORCED_OFF or (
        isinstance(previous_settings, dict)
        and _effective_sub_lang(previous_settings, provider=provider) == "off"
    )
    updates, next_sub_off = mpv_options.compute_load_stream_property_updates(
        {
            "sub_off": sub_off,
            "sub_lang": "" if sub_off else _format_mpv_lang_list(sub_lang),
        },
        sub_forced_off=was_off,
    )
    restored = was_off and not sub_off
    if restored or (_LAST_MPV_SUB_HIDDEN and not sub_off):
        updates.append(("sub-visibility", True))

    _LAST_MPV_SUB_FORCED_OFF = was_off or sub_off
    for prop, value in updates:
        mpv_set(prop, value)
    if sub_lang:
        _ACTIVE_LANG_OVERRIDES["sub_lang"] = sub_lang
    else:
        _ACTIVE_LANG_OVERRIDES.pop("sub_lang", None)
    _LAST_MPV_SUB_FORCED_OFF = next_sub_off
    if not sub_off:
        _LAST_MPV_SUB_HIDDEN = False
    return sub_lang, restored


def _apply_startup_mpv_runtime_settings(
    settings: dict[str, Any] | None = None,
    *,
    provider: str | None = None,
) -> None:
    """Best-effort runtime settings used by both classic and Qt backends."""
    if settings is None:
        settings = getattr(state, "get_settings", lambda: {})()
    try:
        mpv_set("volume", _configured_start_volume())
    except Exception:
        pass
    _sync_mpv_language_preferences(settings, provider=provider, reset_when_unset=False)


def _load_stream_in_existing_mpv(
    stream_url: str,
    audio_url: str | None = None,
    start_pos: float | None = None,
    *,
    http_headers: dict[str, str] | None = None,
    ytdl_format_override: str | None = None,
    ytdl_raw_options_override: str | None = None,
    pause: bool | None = False,
) -> bool:
    """Try seamless in-process stream replacement on an already-running mpv."""
    global _ACTIVE_HTTP_HEADERS, _ACTIVE_YTDL_OVERRIDES
    global _LAST_MPV_SUB_FORCED_OFF, _LAST_MPV_SUB_HIDDEN
    global _ACTIVE_AUDIO_DEVICE, _ACTIVE_VOLUME
    global _LAST_SYNCED_SETTINGS_VOLUME, _LAST_SYNCED_AUDIO_SETTINGS_KEY
    global _LAST_SYNCED_YTDL_FORMAT
    if _drm_qt_enabled():
        # Never post a load to the previous child's control file during
        # startup. start_mpv waits for the new heartbeat on a cold start.
        if (
            _DRM_QT_OWNER_KMS != _drm_output_settings(state.get_settings())
            or not _qt_shell_runtime_startup_ready(max_age_sec=3.0)
        ):
            return False
    elif not _env_bool("RELAYTV_MPV_SEAMLESS_REPLACE", True):
        return False
    if (
        _qt_shell_backend_enabled()
        and (not _qt_runtime_uses_external_mpv())
        and (not _idle_qt_shell_enabled())
    ):
        sess = str(getattr(state, "SESSION_STATE", "") or "").strip().lower()
        has_now = isinstance(getattr(state, "NOW_PLAYING", None), dict)
        if not (has_now or sess in ("playing", "paused")):
            return False
    # Qt startup transitions can temporarily report "playing" while only the
    # idle shell is alive. Gate seamless replace on a real media runtime.
    runtime_alive = False
    if _qt_shell_backend_enabled():
        if _qt_runtime_uses_external_mpv():
            runtime_alive = _qt_external_mpv_running()
        else:
            snap = _qt_shell_runtime_snapshot(max_age_sec=3.0)
            playback_active = False
            idle_shell_reusable = False
            qt_runtime_alive = False
            if isinstance(snap, dict):
                path = str(snap.get("mpv_runtime_path") or "").strip()
                control_file = str(snap.get("control_file") or "").strip()
                qt_runtime_alive = snap.get("alive") is True
                stream_loaded = snap.get("mpv_runtime_stream_loaded")
                playback_started = snap.get("mpv_runtime_playback_started")
                core_idle = snap.get("mpv_runtime_core_idle")
                eof_reached = snap.get("mpv_runtime_eof_reached")
                runtime_error = str(snap.get("mpv_runtime_error") or "").strip().lower()
                sample_detail = str(snap.get("mpv_runtime_sample_detail") or "").strip().lower()
                playback_active = bool(
                    snap.get("mpv_runtime_playback_active") is True
                    or (path and core_idle is not True)
                    or (
                        (stream_loaded is True or playback_started is True)
                        and core_idle is not True
                    )
                    or (
                        eof_reached is True
                        and (path or stream_loaded is True or playback_started is True)
                    )
                )
                idle_shell_reusable = bool(
                    (_qt_shell_running() or qt_runtime_alive)
                    and control_file
                    and not runtime_error.startswith("loadfile_failed")
                    and not sample_detail.startswith("loadfile_failed")
                )
            if (not idle_shell_reusable) and _qt_shell_running():
                idle_shell_reusable = bool(str(_qt_shell_runtime_control_file() or "").strip())
            runtime_alive = (
                playback_active
                or idle_shell_reusable
                or qt_runtime_alive
                or _qt_runtime_active(require_active_session=False)
            )
    else:
        proc = MPV_PROC
        try:
            runtime_alive = bool(proc and proc.poll() is None)
        except Exception:
            runtime_alive = False
    if not runtime_alive:
        return False
    control_available = os.path.exists(IPC_PATH)
    if not control_available:
        snap = _qt_shell_runtime_snapshot(max_age_sec=10.0)
        control_available = isinstance(snap, dict) and bool(
            str(snap.get("control_file") or "").strip()
        )
    if (
        (not control_available)
        and _qt_shell_backend_enabled()
        and (not _qt_runtime_uses_external_mpv())
        and _qt_shell_running()
    ):
        control_available = bool(str(_qt_shell_runtime_control_file() or "").strip())
    if not control_available:
        return False

    raw_stream_url = stream_url
    headers = http_headers or {}
    _sync_active_runtime_owner()
    use_qt_control = _qt_shell_runtime_accepts_mpv_commands()
    if use_qt_control and (
        (ytdl_format_override is not None or ytdl_raw_options_override is not None)
        and _qt_shell_backend_enabled()
        and (not _qt_runtime_uses_external_mpv())
        and (not os.path.exists(IPC_PATH))
    ):
        idle_snap = _qt_shell_runtime_snapshot(max_age_sec=10.0)
        if (
            isinstance(idle_snap, dict)
            and idle_snap.get("alive") is True
            and idle_snap.get("mpv_runtime_initialized") is None
            and "mpv_runtime_core_idle" not in idle_snap
            and not str(idle_snap.get("mpv_runtime_sample_detail") or "").strip()
        ):
            _ACTIVE_YTDL_OVERRIDES.clear()
            _ACTIVE_LANG_OVERRIDES.clear()
            _clear_active_audio_volume_state()
            return False

    from . import mpv_options

    load_options: dict[str, Any] = {}
    ytdl_format_gen = _YTDL_FORMAT_GENERATION
    lang_settings = getattr(state, "get_settings", lambda: {})()
    if _YTDL_FORMAT_GENERATION != ytdl_format_gen:
        ytdl_format_gen = _YTDL_FORMAT_GENERATION
        lang_settings = getattr(state, "get_settings", lambda: {})()

    now = getattr(state, "NOW_PLAYING", None)
    # Resume reloads the current item without a pending provider, and a Jellyfin
    # stream URL does not identify its provider.
    resumed_item = (
        now
        if not _PENDING_LOAD_PROVIDER
        and isinstance(now, dict)
        and str(now.get("stream") or "").strip() == str(raw_stream_url or "").strip()
        else {}
    )
    load_provider = (
        _PENDING_LOAD_PROVIDER
        or str(resumed_item.get("provider") or "").strip().lower()
        or _provider_hint_for_stream(raw_stream_url, fallback_now_playing=False)
    )

    next_ytdl_overrides: dict[str, str] | None = None
    clear_ytdl_overrides = False
    next_synced_ytdl_format: str | None = None
    if _YTDL_FORMAT_GENERATION != ytdl_format_gen:
        ytdl_format_gen = _YTDL_FORMAT_GENERATION
        lang_settings = getattr(state, "get_settings", lambda: {})()
    # A persistent Qt or mpv instance can outlive changes to the quality cap;
    # compute pi_hls_height and ytdl_format from the same settings snapshot.
    if (cap := _pi_hls_height(lang_settings)) is not None:
        load_options["pi_hls_height"] = cap
    if ytdl_format_override is not None or ytdl_raw_options_override is not None:
        next_ytdl_overrides = {
            "ytdl-format": ytdl_format_override or "",
            "ytdl-raw-options": ytdl_raw_options_override or "",
        }
        load_options["ytdl_format"] = next_ytdl_overrides["ytdl-format"]
        load_options["ytdl_raw_options"] = next_ytdl_overrides["ytdl-raw-options"]
        next_synced_ytdl_format = next_ytdl_overrides["ytdl-format"]
    elif _ACTIVE_YTDL_OVERRIDES:
        default_ytdl_format = _effective_ytdl_format(lang_settings, provider=load_provider)
        default_ytdl_raw = (os.getenv("RELAYTV_MPV_YTDL_RAW_OPTIONS") or "").strip()
        load_options["ytdl_format"] = default_ytdl_format
        load_options["ytdl_raw_options"] = default_ytdl_raw
        clear_ytdl_overrides = True
        next_synced_ytdl_format = default_ytdl_format
    else:
        default_ytdl_format = _effective_ytdl_format(lang_settings, provider=load_provider)
        generic_ytdl_format = (
            _effective_ytdl_format(lang_settings)
            if _LAST_SYNCED_YTDL_FORMAT is None
            else ""
        )
        if (
            _LAST_SYNCED_YTDL_FORMAT is not None
            and default_ytdl_format != _LAST_SYNCED_YTDL_FORMAT
        ) or (
            _LAST_SYNCED_YTDL_FORMAT is None
            and bool(default_ytdl_format)
            and default_ytdl_format != generic_ytdl_format
        ):
            load_options["ytdl_format"] = default_ytdl_format
            next_synced_ytdl_format = default_ytdl_format

    update_http_headers = False
    if headers or _ACTIVE_HTTP_HEADERS:
        load_options["user_agent"] = headers.get("User-Agent", "")
        load_options["referrer"] = headers.get("Referer", "")
        update_http_headers = True

    stream_url = youtube_stream.proxy_url(stream_url)
    audio_url = youtube_stream.proxy_url(audio_url)
    audio_lang = _effective_audio_lang(lang_settings, provider=load_provider)
    sub_lang = _effective_sub_lang(lang_settings, provider=load_provider)
    prev_audio = _ACTIVE_LANG_OVERRIDES.get("audio_lang", "")
    prev_sub = _ACTIVE_LANG_OVERRIDES.get("sub_lang", "")
    formatted_audio = _format_mpv_lang_list(audio_lang) if audio_lang else ""
    sub_off = sub_lang == "off"
    formatted_sub = "" if (not sub_lang or sub_off) else _format_mpv_lang_list(sub_lang)
    audio_needs_sync = bool(
        (formatted_audio and audio_lang != prev_audio) or (not audio_lang and prev_audio)
    )
    sub_needs_sync = bool(
        (sub_off and (prev_sub != "off" or not _LAST_MPV_SUB_FORCED_OFF))
        or (
            sub_lang
            and not sub_off
            and (
                (formatted_sub and (sub_lang != prev_sub or _LAST_MPV_SUB_FORCED_OFF))
                or _LAST_MPV_SUB_FORCED_OFF
            )
        )
        or (not sub_lang and (prev_sub or _LAST_MPV_SUB_FORCED_OFF))
    )
    # Subtitles turned off for this one item stay off when that same item resumes,
    # unless the preference it was loaded with has changed since.
    keep_item_sub_off = bool(
        _LAST_MPV_SUB_FORCED_OFF
        and sub_lang == prev_sub
        and str(resumed_item.get("jellyfin_subtitle_stream_index") or "").strip() == "-1"
    )
    if keep_item_sub_off:
        sub_needs_sync = False
    if audio_needs_sync or sub_needs_sync:
        if use_qt_control:
            load_options["audio_lang"] = formatted_audio
            if not keep_item_sub_off:
                load_options["sub_lang"] = formatted_sub
                load_options["sub_off"] = sub_off
        else:
            if audio_needs_sync:
                load_options["audio_lang"] = formatted_audio
            if sub_needs_sync:
                load_options["sub_lang"] = formatted_sub
                load_options["sub_off"] = sub_off
    if _LAST_MPV_SUB_HIDDEN and not sub_off and not keep_item_sub_off:
        load_options["sub_visibility"] = True

    current_audio_key = _audio_settings_key(lang_settings)
    explicit_audio = current_audio_key[0]
    if _LAST_SYNCED_AUDIO_SETTINGS_KEY is not None:
        need_audio_device_sync = current_audio_key != _LAST_SYNCED_AUDIO_SETTINGS_KEY
    elif _ACTIVE_AUDIO_DEVICE is not None:
        need_audio_device_sync = _ACTIVE_AUDIO_DEVICE != (explicit_audio or "auto")
    else:
        need_audio_device_sync = bool(explicit_audio)
    desired_audio = "auto"
    if need_audio_device_sync:
        effective_audio = (_effective_audio_device(lang_settings) or "").strip()
        desired_audio = effective_audio or "auto"
        load_options["audio_device"] = desired_audio

    target_volume = _configured_start_volume()
    need_volume_sync = (_LAST_SYNCED_SETTINGS_VOLUME is not None) and (
        abs(float(_LAST_SYNCED_SETTINGS_VOLUME) - float(target_volume)) > 1e-6
    )
    if need_volume_sync:
        load_options["volume"] = target_volume

    if use_qt_control:
        load_kwargs: dict[str, Any] = {}
        if _normalize_start_pos(start_pos) is not None:
            load_kwargs["start_pos"] = start_pos
        try:
            accepts_options = False
            accepts_pause = False
            try:
                sig = inspect.signature(_qt_shell_runtime_load_stream)
                params = sig.parameters.values()
                has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
                accepts_options = has_var_kw or any(p.name == "options" for p in params)
                accepts_pause = has_var_kw or any(p.name == "pause" for p in params)
            except (TypeError, ValueError):
                accepts_options = True
                accepts_pause = True
            if load_options and accepts_options:
                load_kwargs["options"] = load_options
            if accepts_pause:
                load_kwargs["pause"] = pause
            resp = _qt_shell_runtime_load_stream(stream_url, audio_url, **load_kwargs)
        except Exception:
            return False
        if not isinstance(resp, dict) or resp.get("error") != "success":
            return False
        if _drm_qt_enabled() and not _qt_shell_running():
            return False

        if next_ytdl_overrides is not None:
            _ACTIVE_YTDL_OVERRIDES.update(next_ytdl_overrides)
        elif clear_ytdl_overrides:
            _ACTIVE_YTDL_OVERRIDES.clear()
        if next_synced_ytdl_format is not None and _YTDL_FORMAT_GENERATION == ytdl_format_gen:
            _LAST_SYNCED_YTDL_FORMAT = next_synced_ytdl_format
        if update_http_headers:
            _ACTIVE_HTTP_HEADERS = dict(headers)
        if audio_needs_sync or sub_needs_sync:
            if audio_lang:
                _ACTIVE_LANG_OVERRIDES["audio_lang"] = audio_lang
            else:
                _ACTIVE_LANG_OVERRIDES.pop("audio_lang", None)
            if keep_item_sub_off:
                pass
            elif sub_off:
                _ACTIVE_LANG_OVERRIDES["sub_lang"] = "off"
                _LAST_MPV_SUB_FORCED_OFF = True
            elif sub_lang:
                _ACTIVE_LANG_OVERRIDES["sub_lang"] = sub_lang
                _LAST_MPV_SUB_FORCED_OFF = False
            else:
                _ACTIVE_LANG_OVERRIDES.pop("sub_lang", None)
                _LAST_MPV_SUB_FORCED_OFF = False
        if "sub_visibility" in load_options:
            _LAST_MPV_SUB_HIDDEN = False
        if need_audio_device_sync:
            _ACTIVE_AUDIO_DEVICE = desired_audio
            _LAST_SYNCED_AUDIO_SETTINGS_KEY = current_audio_key
        if need_volume_sync:
            _ACTIVE_VOLUME = target_volume
            _LAST_SYNCED_SETTINGS_VOLUME = target_volume
    else:
        prop_updates, next_sub_off = mpv_options.compute_load_stream_property_updates(
            load_options,
            sub_forced_off=_LAST_MPV_SUB_FORCED_OFF,
        )
        lang_props = {"alang", "slang", "sid", "sub-auto", "sub-visibility"}
        for prop, value in prop_updates:
            if prop in lang_props:
                try:
                    mpv_set(prop, value)
                    if prop == "sub-visibility":
                        _LAST_MPV_SUB_HIDDEN = False
                except Exception:
                    pass
                continue
            try:
                response = mpv_command(["set_property", prop, value])
            except Exception:
                return False
            if not isinstance(response, dict) or response.get("error") != "success":
                return False
            if prop in ("ytdl-format", "ytdl-raw-options"):
                if next_ytdl_overrides is not None:
                    _ACTIVE_YTDL_OVERRIDES[prop] = str(value)
                elif clear_ytdl_overrides:
                    _ACTIVE_YTDL_OVERRIDES.pop(prop, None)

        if clear_ytdl_overrides:
            _ACTIVE_YTDL_OVERRIDES.clear()
        if next_synced_ytdl_format is not None and _YTDL_FORMAT_GENERATION == ytdl_format_gen:
            _LAST_SYNCED_YTDL_FORMAT = next_synced_ytdl_format
        if update_http_headers:
            _ACTIVE_HTTP_HEADERS = dict(headers)
        if audio_needs_sync or sub_needs_sync:
            if audio_lang:
                _ACTIVE_LANG_OVERRIDES["audio_lang"] = audio_lang
            else:
                _ACTIVE_LANG_OVERRIDES.pop("audio_lang", None)
            if sub_off:
                _ACTIVE_LANG_OVERRIDES["sub_lang"] = "off"
            elif sub_lang:
                _ACTIVE_LANG_OVERRIDES["sub_lang"] = sub_lang
            else:
                _ACTIVE_LANG_OVERRIDES.pop("sub_lang", None)
            _LAST_MPV_SUB_FORCED_OFF = next_sub_off
        if need_audio_device_sync:
            _ACTIVE_AUDIO_DEVICE = desired_audio
            _LAST_SYNCED_AUDIO_SETTINGS_KEY = current_audio_key
        if need_volume_sync:
            _ACTIVE_VOLUME = target_volume
            _LAST_SYNCED_SETTINGS_VOLUME = target_volume

        if pause is True:
            try:
                pause_resp = mpv_command(["set_property", "pause", True])
            except Exception:
                return False
            if not isinstance(pause_resp, dict) or pause_resp.get("error") != "success":
                return False

        cmd: list[object] = ["loadfile", str(stream_url), "replace"]
        start_value = _mpv_start_option_value(start_pos)
        loadfile_opts: list[str] = []
        if start_value:
            loadfile_opts.append(f"start={start_value}")
        if audio_url:
            loadfile_opts.append(_mpv_format_loadfile_opt("audio-files-append", audio_url))
        if _is_rtsp_stream(stream_url):
            loadfile_opts.append("ytdl=no")
        if loadfile_opts:
            cmd.extend(["-1", ",".join(loadfile_opts)])
        try:
            resp = mpv_command(cmd)
        except Exception:
            return False
        if not isinstance(resp, dict) or resp.get("error") != "success":
            return False
        if pause is False:
            try:
                pause_resp = mpv_command(["set_property", "pause", False])
            except Exception:
                return False
            if not isinstance(pause_resp, dict) or pause_resp.get("error") != "success":
                return False

    _mpv_cache_clear_media_state()
    if pause is not None:
        _mpv_cache_update({"pause": pause})

    # Existing "up-next armed" state points at the old timeline.
    _note_playback_load_started_ts()
    _reset_mpv_up_next_state()
    _reset_live_stream_stall_state()
    return True


def start_mpv(
    stream_url: str,
    audio_url: str | None = None,
    start_pos: float | None = None,
    *,
    http_headers: dict[str, str] | None = None,
    ytdl_format_override: str | None = None,
    ytdl_raw_options_override: str | None = None,
    video_mode: str | None = None,
    pause: bool | None = False,
):
    """Start mpv fullscreen with an IPC socket so we can control it.

    Video mode:
      - RELAYTV_VIDEO_MODE=auto (default): try DRM first; if it fails quickly, fall back to X11.
      - RELAYTV_VIDEO_MODE=x11: force X11 mode.
      - RELAYTV_VIDEO_MODE=drm: force DRM/KMS mode.
    """
    global MPV_PROC, _ACTIVE_YTDL_OVERRIDES
    if _drm_qt_enabled():
        # The display owner outlives every stream. Cold launches also start
        # idle and use the acknowledged load path so a failed initial load
        # cannot appear successful just because the shell came up.
        _mark_playback_transition()
        _ensure_drm_qt_playback_shell()
        if not _load_stream_in_existing_mpv(
            stream_url,
            audio_url=audio_url,
            start_pos=start_pos,
            http_headers=http_headers,
            ytdl_format_override=ytdl_format_override,
            ytdl_raw_options_override=ytdl_raw_options_override,
            pause=pause,
        ):
            raise HTTPException(status_code=503, detail="EGLFS shell failed to load stream")
        return
    stream_url = youtube_stream.proxy_url(stream_url)
    audio_url = youtube_stream.proxy_url(audio_url)
    process_start_option_active = _normalize_start_pos(start_pos) is not None
    # Resolve can take longer than the initial transition window. Refresh it
    # here so watchdogs do not relaunch the idle shell while playback startup
    # is tearing down the idle runtime and spawning the media runtime.
    _mark_playback_transition()
    stop_splash_screen()
    if _qt_shell_backend_enabled():
        try:
            from . import x11_overlay

            x11_overlay.stop_overlay()
        except Exception:
            pass
    stop_mpv(restart_splash=False)
    _note_playback_load_started_ts()
    _reset_mpv_up_next_state()

    def _record_startup_ytdl_overrides() -> None:
        global _ACTIVE_HTTP_HEADERS, _ACTIVE_YTDL_OVERRIDES
        _ACTIVE_HTTP_HEADERS = dict(http_headers or {})
        if ytdl_format_override is not None or ytdl_raw_options_override is not None:
            _ACTIVE_YTDL_OVERRIDES = {
                "ytdl-format": str(ytdl_format_override or "").strip(),
                "ytdl-raw-options": str(ytdl_raw_options_override or "").strip(),
            }
            _record_startup_ytdl_format(ytdl_format_override)
        else:
            _ACTIVE_YTDL_OVERRIDES = {}
            _record_startup_ytdl_format(
                _effective_ytdl_format(
                    settings,
                    provider=_provider_hint_for_stream(stream_url or "", fallback_now_playing=True),
                )
            )
        _record_startup_audio_volume_state(
            _effective_audio_device(settings), _configured_start_volume()
        )

    # Remove stale socket
    _cleanup_ipc_socket()

    settings = getattr(state, "get_settings", lambda: {})()
    explicit_mode = (
        normalize_video_mode(video_mode, strict=False)
        if video_mode is not None and str(video_mode).strip()
        else None
    )
    mode = explicit_mode or normalize_video_mode(
        settings.get("video_mode")
        or runtime_config.snapshot().raw("RELAYTV_VIDEO_MODE", "auto")
        or "auto",
        strict=False,
    )
    debug = _env_bool("MPV_DEBUG") or _env_bool("RELAYTV_DEBUG")
    if _overlay_osd_debug_enabled():
        debug_log(
            "osd",
            f"start_mpv requested_mode={mode!r} display={os.getenv('DISPLAY')!r} xdg_session_type={os.getenv('XDG_SESSION_TYPE')!r}",
        )

    startup_timeout = float(os.getenv("RELAYTV_MPV_STARTUP_TIMEOUT", "5"))

    if _qt_shell_backend_enabled():
        if _qt_runtime_uses_external_mpv():
            MPV_PROC = _start_qt_external_mpv(
                stream_url,
                audio_url=audio_url,
                fallback_to_x11=False,
                fallback_reason="",
                start_pos=start_pos,
                http_headers=http_headers,
                ytdl_format_override=ytdl_format_override,
                ytdl_raw_options_override=ytdl_raw_options_override,
            )
            if not wait_for_ipc_ready(timeout=startup_timeout):
                stop_mpv(restart_splash=False)
                raise HTTPException(
                    status_code=500, detail="qt external mpv started but IPC not ready"
                )
            _set_mpv_process_start_option_active(process_start_option_active)
            healthy = _qt_external_video_healthy_with_grace()
            _record_qt_external_video_health(healthy)
            if not healthy:
                debug_log("player", "Qt external mpv came up without video output")
                if _has_x11_display():
                    debug_log("player", "Retrying Qt external mpv with X11 EGL fallback")
                    stop_mpv(restart_splash=False)
                    MPV_PROC = _start_qt_external_mpv(
                        stream_url,
                        audio_url=audio_url,
                        fallback_to_x11=True,
                        fallback_reason="video_unhealthy",
                        start_pos=start_pos,
                        http_headers=http_headers,
                        ytdl_format_override=ytdl_format_override,
                        ytdl_raw_options_override=ytdl_raw_options_override,
                    )
                    if not wait_for_ipc_ready(timeout=startup_timeout):
                        stop_mpv(restart_splash=False)
                        raise HTTPException(
                            status_code=500,
                            detail="qt external mpv x11 fallback started but IPC not ready",
                        )
                    _set_mpv_process_start_option_active(process_start_option_active)
                else:
                    _set_qt_external_runtime_reason("video_unhealthy_no_x11")
            _record_startup_ytdl_overrides()
            _apply_startup_mpv_runtime_settings()
            _recover_audio_output_if_needed(settings)
            return

        _start_qt_shell(
            stream_url,
            audio_url=audio_url,
            start_pos=start_pos,
            http_headers=http_headers,
            ytdl_format_override=ytdl_format_override,
            ytdl_raw_options_override=ytdl_raw_options_override,
        )
        if not wait_for_ipc_ready(timeout=startup_timeout):
            stop_mpv(restart_splash=False)
            raise HTTPException(status_code=500, detail="qt shell started but mpv IPC not ready")
        _record_startup_ytdl_overrides()
        _set_mpv_process_start_option_active(process_start_option_active)
        _apply_startup_mpv_runtime_settings()
        _recover_audio_output_if_needed(settings)
        return

    def _spawn(mode_to_use: str) -> subprocess.Popen:
        args = _build_mpv_args(
            stream_url,
            audio_url,
            mode_to_use,
            start_pos=start_pos,
            http_headers=http_headers,
            ytdl_format_override=ytdl_format_override,
            ytdl_raw_options_override=ytdl_raw_options_override,
        )
        if debug:
            logger.info("starting_mpv mode=%s args=%s", mode_to_use, _redacted_mpv_args(args))
        return _spawn_standalone_mpv(args, _mpv_launch_env(), mode_to_use)

    if mode == "x11":
        MPV_PROC = _spawn("x11")
        if not wait_for_ipc_ready(timeout=startup_timeout):
            stop_mpv(restart_splash=False)
            raise HTTPException(status_code=500, detail="mpv started but IPC not ready")
        _record_startup_ytdl_overrides()
        _set_mpv_process_start_option_active(process_start_option_active)
        _apply_startup_mpv_runtime_settings(settings)
        _recover_audio_output_if_needed(settings)
        return

    if mode == "drm":
        MPV_PROC = _spawn("drm")
        if not wait_for_ipc_ready(timeout=startup_timeout):
            stop_mpv(restart_splash=False)
            raise HTTPException(status_code=500, detail="mpv started but IPC not ready")
        _set_mpv_process_start_option_active(process_start_option_active)
        if not _video_output_healthy(timeout=2.0):
            debug_log("player", "DRM mode came up without video output")
            if _drm_no_video_fallback_allowed() and _has_x11_display():
                debug_log("player", "Falling back from DRM to X11 due to missing video output")
                stop_mpv(restart_splash=False)
                MPV_PROC = _spawn("x11")
                if not wait_for_ipc_ready(timeout=startup_timeout):
                    stop_mpv(restart_splash=False)
                    raise HTTPException(
                        status_code=500, detail="mpv x11 fallback started but IPC not ready"
                    )
                _set_mpv_process_start_option_active(process_start_option_active)
        _record_startup_ytdl_overrides()
        _apply_startup_mpv_runtime_settings(settings)
        _recover_audio_output_if_needed(settings)
        return

    # auto: prefer DRM when possible, but fall back to X11 if DRM fails (e.g., desktop holds DRM master)
    MPV_PROC = _spawn("drm")
    try:
        MPV_PROC.wait(timeout=0.6)
        # Exited quickly -> fallback if X11 is available
        if _has_x11_display():
            MPV_PROC = _spawn("x11")
    except subprocess.TimeoutExpired:
        # Still running => assume OK
        pass

    if not wait_for_ipc_ready(timeout=startup_timeout):
        stop_mpv(restart_splash=False)
        raise HTTPException(status_code=500, detail="mpv started but IPC not ready")

    if not _video_output_healthy(timeout=2.0):
        debug_log("player", "Auto mode detected no video output after startup")
        if _drm_no_video_fallback_allowed() and _has_x11_display():
            debug_log("player", "Retrying playback in X11 due to missing video output")
            stop_mpv(restart_splash=False)
            MPV_PROC = _spawn("x11")
            if not wait_for_ipc_ready(timeout=startup_timeout):
                stop_mpv(restart_splash=False)
                raise HTTPException(
                    status_code=500, detail="mpv x11 fallback started but IPC not ready"
                )
            _set_mpv_process_start_option_active(process_start_option_active)

    _record_startup_ytdl_overrides()
    _set_mpv_process_start_option_active(process_start_option_active)
    _apply_startup_mpv_runtime_settings(settings)
    _recover_audio_output_if_needed(settings)


def wait_for_ipc_ready(timeout: float = 5.0) -> bool:
    """Wait for playback control to become reachable.

    Legacy/external mpv still requires IPC readiness. Native Qt embed mode may
    become ready via its runtime heartbeat before IPC is reachable, so accept
    that runtime contract as the startup gate for native Qt playback.
    """
    timeout_sec = max(0.1, timeout)
    deadline = time.time() + timeout_sec
    heartbeat_age = max(0.5, min(timeout_sec, 1.5))
    while time.time() < deadline:
        if _qt_shell_runtime_startup_ready(max_age_sec=heartbeat_age):
            return True
        if _drm_qt_enabled():
            if not _qt_shell_running():
                return False
            time.sleep(0.05)
            continue
        if not _is_playing():
            time.sleep(0.05)
            continue
        if os.path.exists(IPC_PATH):
            try:
                r = _mpv_ipc_request({"command": ["get_property", "pause"]}, timeout=0.5)
                if isinstance(r, dict) and (r.get("error") in ("success", None)):
                    return True
            except Exception:
                pass
        time.sleep(0.05)
    return False


_LOG_SECRET_QUERY_RE = mpv_ipc.LOG_SECRET_QUERY_RE


def _scrub_mpv_log_line(line: str) -> str:
    return mpv_ipc.scrub_mpv_log_line(line)


def get_mpv_log_tail(lines: int = 80) -> list[str]:
    """Return last N lines from mpv log file when configured."""
    return mpv_ipc.get_mpv_log_tail(lines=lines)


@contextmanager
def _ipc_dispatch_guard():
    # Serialize just the send with standalone player replacement. Neither
    # slot acquisition nor acknowledgement waits own the playback lock.
    with nullcontext() if MPV_LOCK.owned_by_current_thread() else MPV_LOCK:
        _check_control_dispatch()
        yield


def _mpv_ipc_request(payload: dict, timeout: float = 1.0) -> dict:
    """Send one JSON IPC command to mpv and return parsed JSON response."""
    options = {}
    if _control_generation.get() is not None:
        # Never downgrade an instance-bound Qt write to an unfenced raw IPC
        # command. Standalone mpv binds to the connected process and checks
        # ownership again after waiting for the IPC slot.
        if _check_control_dispatch().get("playback_instance"):
            raise HTTPException(409, "superseded")
        options = {
            "expected_pid": getattr(MPV_PROC, "pid", None),
            "dispatch_guard": _ipc_dispatch_guard,
        }
    return mpv_ipc.mpv_ipc_request(
        IPC_PATH,
        payload,
        **options,
        timeout=timeout,
        attempts=_mpv_ipc_retry_count(),
        backoff=_mpv_ipc_retry_backoff_sec(),
    )


def _mpv_ipc_request_many(payloads: list[dict], timeout: float = 1.5) -> list[dict]:
    """Send multiple IPC requests over a single UNIX socket connection."""
    return mpv_ipc.mpv_ipc_request_many(
        IPC_PATH,
        payloads,
        timeout=timeout,
        attempts=_mpv_ipc_retry_count(),
        backoff=_mpv_ipc_retry_backoff_sec(),
    )


def mpv_command(cmd_list: list):
    return mpv_ipc.execute_mpv_command(
        cmd_list,
        runtime_accepts_commands=lambda: _qt_shell_runtime_accepts_mpv_commands(),
        runtime_preferred=lambda: _qt_shell_runtime_preferred(),
        runtime_requires_live_ipc=lambda: _qt_shell_runtime_requires_live_mpv_ipc(),
        seek_wait_sec=lambda: _qt_shell_runtime_seek_wait_sec(),
        pause_wait_sec=lambda: _qt_shell_runtime_pause_wait_sec(),
        submit_runtime_command=lambda cmd, timeout_sec=None: _qt_shell_runtime_submit_command(
            cmd, timeout_sec=timeout_sec
        ),
        ipc_request=lambda payload: _mpv_ipc_request(payload),
    )


def mpv_seek_absolute_with_retry(
    sec: float, tries: int = 25, delay: float = 0.12, tolerance: float = 1.0
) -> bool:
    """Seek to absolute time with retries, only succeeding when mpv reports success."""
    return mpv_ipc.seek_absolute_with_retry(
        sec,
        command_fn=lambda cmd: mpv_command(cmd),
        get_fn=lambda prop: mpv_get(prop),
        tries=tries,
        delay=delay,
        tolerance=tolerance,
    )


def _project_plex_conversion_property(key: str, value, *, now: dict | None = None):
    """Translate a conversion stream's zero-based clock and duration to library time."""
    if key not in {"time-pos", "duration"}:
        return value
    if key == "time-pos" and not isinstance(value, (int, float)):
        return value
    if key == "duration" and value is not None and not isinstance(value, (int, float)):
        return value
    if now is None:
        now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
    if (
        not now
        or str(now.get("provider") or "").strip().lower() != "plex"
        or str(now.get("plex_stream_mode") or "").strip().lower() not in {"remux", "transcode"}
    ):
        return value
    try:
        duration = float(now.get("duration_sec"))
    except (TypeError, ValueError):
        duration = 0.0
    try:
        offset = max(0.0, float(now.get("_playback_started_pos") or 0.0))
    except (TypeError, ValueError):
        offset = 0.0
    if key == "duration":
        if duration > 0.0:
            return duration
        if offset > 0.0:
            if isinstance(value, (int, float)) and float(value) > 0.0:
                return offset + float(value)
            return None
        return value
    if offset <= 0.0:
        return value
    projected = max(0.0, float(value)) + offset
    if duration > 0.0:
        projected = min(projected, duration)
    return projected


def _project_plex_conversion_properties(values: dict[str, Any]) -> dict[str, Any]:
    if "time-pos" not in values and "duration" not in values:
        return values
    projected = dict(values)
    if "time-pos" in projected:
        projected["time-pos"] = _project_plex_conversion_property(
            "time-pos",
            projected.get("time-pos"),
        )
    if "duration" in projected:
        projected["duration"] = _project_plex_conversion_property(
            "duration",
            projected.get("duration"),
        )
    return projected


def mpv_get(prop: str):
    key = str(prop or "").strip()
    snap, live_ipc = _qt_mpv_sample([key])
    if _qt_ipc_recovering(snap):
        return _project_plex_conversion_property(key, _qt_mpv_property(snap, key))
    return mpv_ipc.get_property(
        prop,
        ipc_path=IPC_PATH,
        prefer_host=snap is not None,
        live_ipc_required=live_ipc,
        cache_ttl_sec=_mpv_poll_cache_ttl_sec,
        cache_stale_sec=_mpv_poll_cache_stale_sec,
        cache_get=lambda name, max_age: _mpv_cache_get(name, max_age_sec=max_age),
        cache_update=lambda values: _mpv_cache_update(values),
        host_property=lambda name: _qt_mpv_property(snap, name),
        runtime_supports_property=lambda name: _qt_shell_runtime_supports_mpv_property(name),
        command_fn=lambda cmd: mpv_command(cmd),
        project_property=lambda name, val: _project_plex_conversion_property(name, val),
    )


def mpv_get_many(props: list[str], *, fresh: bool = False) -> dict[str, Any]:
    """Get multiple mpv properties in one IPC connection.

    ``fresh`` bypasses both short-lived and stale-cache fallbacks for decisions
    that must observe an effect issued immediately beforehand.
    """
    normalized = [str(p or "").strip() for p in list(props or []) if str(p or "").strip()]
    if not normalized:
        return {}

    def _get_cached_path():
        with _MPV_PROP_CACHE_LOCK:
            return _MPV_PROP_CACHE.get("path")

    snap, live_ipc = _qt_mpv_sample(normalized)
    if _qt_ipc_recovering(snap):
        if fresh:
            return {}
        return _project_plex_conversion_properties(
            {name: _qt_mpv_property(snap, name) for name in normalized}
        )
    return mpv_ipc.get_properties_many(
        normalized,
        fresh=fresh,
        prefer_host=snap is not None,
        live_ipc_required=live_ipc,
        ipc_path=IPC_PATH,
        runtime_snapshot=lambda: snap,
        host_properties=lambda names: {name: _qt_mpv_property(snap, name) for name in names},
        runtime_supports_property=lambda name: _qt_shell_runtime_supports_mpv_property(name),
        cache_ttl_sec=_mpv_poll_cache_ttl_sec,
        cache_stale_sec=_mpv_poll_cache_stale_sec,
        poll_ipc_timeout_sec=_mpv_poll_ipc_timeout_sec,
        cache_get_many=lambda names, max_age_sec, project_playback=False: _mpv_cache_get_many(
            names, max_age_sec=max_age_sec, project_playback=project_playback
        ),
        cache_update=lambda values: _mpv_cache_update(values),
        get_cached_path=_get_cached_path,
        ipc_request_many=lambda payloads, timeout=1.5: _mpv_ipc_request_many(
            payloads, timeout=timeout
        ),
        project_properties=lambda values: _project_plex_conversion_properties(values),
    )


def mpv_set_result(prop: str, value) -> dict[str, Any]:
    global _ACTIVE_AUDIO_DEVICE, _ACTIVE_VOLUME
    key = str(prop or "").strip()
    r = mpv_command(["set_property", prop, value])
    if key == "pause" and _qt_shell_runtime_pause_timeout_tolerable(r):
        r = {
            "error": "success",
            "request_id": str(r.get("request_id") or ""),
            "ack_observed": False,
            "ack_reason": "control_pending",
        }
    if r.get("error") != "success":
        raise HTTPException(status_code=500, detail=f"mpv set_property failed: {r}")
    if key:
        key_lower = key.lower()
        _mpv_cache_update(
            {key: value}, invalidate_tracks=key_lower in {"aid", "sid", "sub-visibility", "sub-auto"}
        )
        if key_lower == "audio-device":
            _sync_active_runtime_owner()
            cleaned_audio = str(value or "").strip()
            _ACTIVE_AUDIO_DEVICE = cleaned_audio if cleaned_audio else "auto"
        elif key_lower == "volume":
            try:
                vol_val = max(0.0, min(200.0, float(value)))
            except Exception:
                vol_val = None
            if vol_val is not None:
                _sync_active_runtime_owner()
                _ACTIVE_VOLUME = vol_val
    return dict(r)


def cec_control_confirmed(result: dict[str, Any]) -> bool:
    """Allow a late Qt acknowledgement without sending a second command."""
    if result.get("error") != "success":
        return False
    if result.get("ack_observed") is not False:
        return True
    request_id = str(result.get("request_id") or "").strip()
    if not request_id:
        return False
    # This worker serializes with the tracker and manual controls. Only spend
    # the remainder of the normal control budget, capped at one extra second.
    remaining = _qt_shell_runtime_control_wait_sec() - _qt_shell_runtime_pause_wait_sec()
    ack = _qt_shell_runtime_wait_for_ack(request_id, timeout_sec=max(0.0, min(1.0, remaining)))
    return ack.get("ok") is True and ack["telemetry"].get("last_control_ok") is True


def mpv_set(prop: str, value):
    mpv_set_result(prop, value)
    return True


def native_qt_runtime_active() -> bool:
    return _qt_runtime_active(require_active_session=False)


def native_qt_playback_explicitly_ended(*, snapshot=...) -> bool:
    snap = _qt_shell_runtime_snapshot(max_age_sec=3.0) if snapshot is ... else snapshot
    if not isinstance(snap, dict):
        return False
    eof_reached = snap.get("mpv_runtime_eof_reached")
    core_idle = snap.get("mpv_runtime_core_idle")
    stream_loaded = snap.get("mpv_runtime_stream_loaded")
    playback_started = snap.get("mpv_runtime_playback_started")
    if eof_reached is True and (core_idle is True or stream_loaded is not True):
        return True
    if core_idle is True and (stream_loaded is not True) and (playback_started is not True):
        return True
    return False


_DEFAULT_QT_END_CHECK = native_qt_playback_explicitly_ended


def queue_handoff_suppress_sec() -> float:
    try:
        base = float(os.getenv("RELAYTV_QUEUE_HANDOFF_SUPPRESS_SEC", "2.0"))
    except Exception:
        base = 2.0
    base = max(0.5, min(20.0, base))
    return base


def _queue_item_identity(item: object) -> str:
    if not isinstance(item, dict):
        return str(item or "").strip()
    return "|".join(
        [
            str(item.get("jellyfin_item_id") or "").strip(),
            str(item.get("jellyfin_media_source_id") or "").strip(),
            str(item.get("url") or "").strip(),
        ]
    )


def _queue_item_play_url(item: object) -> str:
    if isinstance(item, dict):
        return str(item.get("url") or "").strip()
    return str(item or "").strip()


def _queue_prefetch_ttl_sec() -> float:
    raw = (os.getenv("RELAYTV_QUEUE_PREFETCH_TTL_SEC") or "900").strip()
    try:
        return max(30.0, min(float(raw), 3600.0))
    except Exception:
        return 900.0


def _queue_prefetch_providers() -> set[str]:
    raw = (os.getenv("RELAYTV_QUEUE_PREFETCH_PROVIDERS") or "").strip().lower()
    if not raw:
        return set(media_identity.default_queue_prefetch_providers())
    return {p.strip() for p in raw.split(",") if p.strip()}


def _url_looks_like_live_stream(url: str, provider: str) -> bool:
    return media_identity.url_looks_like_live_stream(url, provider)


def _item_looks_like_live_stream(item: object) -> bool:
    return media_identity.classify_item_live_semantics(
        item,
        play_url=_queue_item_play_url(item),
    ).is_live


def _provider_item_is_live_stream(item: object, url: str, provider: str) -> bool:
    if _item_looks_like_live_stream(item):
        return True
    if provider != "rumble" or not url:
        return False
    try:
        info = ytdlp_info(url)
    except Exception:
        info = None
    if not isinstance(info, dict):
        return False
    live_status = str(info.get("live_status") or "").strip()
    is_live = bool(info.get("is_live")) or live_status.strip().lower() in ("is_live", "live")
    if is_live and isinstance(item, dict):
        item["is_live"] = True
        if live_status:
            item["live_status"] = live_status
    return is_live


_QUEUE_PREFETCH_DEFER_COOLDOWN_SEC = 300.0
_QUEUE_PREFETCH_ERROR_COOLDOWN_SEC = 120.0


def _item_prefetch_cooling_down(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    try:
        skip_until = float(item.get("_prefetch_skip_until") or 0.0)
    except (TypeError, ValueError):
        return False
    return skip_until > time.time()


def _item_should_prefetch_stream(item: object) -> bool:
    url = _queue_item_play_url(item)
    if not url:
        return False
    if isinstance(item, dict):
        provider = str(item.get("provider") or "").strip().lower()
        if _item_http_headers(item):
            return False
    else:
        provider = ""
    if not provider:
        provider = str(provider_from_url(url) or "").strip().lower()
    if _item_looks_like_live_stream(item):
        return False
    prefer_mpv_ytdl = _env_bool("RELAYTV_MPV_YTDL", True)
    force_resolve_provider = provider in _providers_forced_to_resolve()
    prefetch_provider = provider in _queue_prefetch_providers()
    return bool(
        (not prefer_mpv_ytdl) or force_resolve_provider or prefetch_provider or is_youtube_url(url)
    )


def _item_supports_metadata_prefetch(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    if bool(item.get("peer_hosted")):
        return False
    if (
        item.get("jellyfin_item_id")
        or item.get("plex_item_id")
        or item.get("iptv_source_id")
        or item.get("iptv_channel_id")
        or item.get("upload_id")
    ):
        return False
    url = str(item.get("url") or "").strip()
    if not url or media_identity.is_sentinel_media_url(url) is not None:
        return False
    provider = str(item.get("provider") or provider_from_url(url) or "").strip().lower()
    if not media_identity.get_provider_spec(provider).uses_ytdlp:
        return False
    return True


def _item_needs_metadata_prefetch(item: object) -> bool:
    if not _item_supports_metadata_prefetch(item):
        return False
    if bool(item.get("_metadata_lightweight")):
        return True
    title = str(item.get("title") or "").strip()
    url = str(item.get("url") or "").strip()
    thumb = str(item.get("thumbnail") or item.get("thumbnail_local") or "").strip()
    return (not title) or title == url or (not thumb)


def _wait_for_resolved_media_availability(item: object) -> None:
    """Honor yt-dlp's delay before opening a newly signed media URL."""
    if not isinstance(item, dict):
        return
    try:
        available_at = float(
            item.get("_playback_available_at") or item.get("_resolved_available_at") or 0.0
        )
    except (TypeError, ValueError):
        return
    wait_sec = available_at - int(time.time())
    if wait_sec <= 0.0:
        return
    wait_sec = min(15.0, wait_sec) + 0.2
    logger.info("resolved_media_availability_wait wait_sec=%.2f", wait_sec)
    time.sleep(wait_sec)


def _fresh_prefetched_stream(item: object) -> tuple[str, str | None] | None:
    if not isinstance(item, dict):
        return None
    url = str(item.get("url") or "").strip()
    if not url:
        return None
    try:
        ts = float(item.get("_resolved_at") or 0.0)
    except Exception:
        ts = 0.0
    now_ts = time.time()
    if ts <= 0.0 or ts > (now_ts + 1.0) or (now_ts - ts) > _queue_prefetch_ttl_sec():
        return None
    if str(item.get("_resolved_source_url") or "").strip() != url:
        return None
    stream = str(item.get("_resolved_stream") or "").strip()
    if not stream:
        return None
    try:
        from .resolver import validate_resolved_stream_url

        stream = validate_resolved_stream_url(stream)
        raw_audio = str(item.get("_resolved_audio") or "").strip()
        audio = validate_resolved_stream_url(raw_audio) if raw_audio else None
    except Exception:
        return None
    return stream, audio


def _store_prefetched_stream(
    item: dict[str, Any],
    url: str,
    stream: str,
    audio: str | None,
    available_at: object = None,
) -> None:
    item.pop("_prefetch_skip_until", None)
    item["_resolved_source_url"] = str(url or "").strip()
    item["_resolved_stream"] = str(stream or "").strip()
    item["_resolved_audio"] = str(audio or "").strip() if audio else ""
    item["_resolved_at"] = float(time.time())
    try:
        available_ts = float(available_at or 0.0)
    except (TypeError, ValueError):
        available_ts = 0.0
    if available_ts > 0.0:
        item["_resolved_available_at"] = available_ts
    else:
        item.pop("_resolved_available_at", None)


def _clear_prefetched_stream(item: dict[str, Any]) -> None:
    for key in (
        "_resolved_source_url",
        "_resolved_stream",
        "_resolved_audio",
        "_resolved_at",
        "_resolved_available_at",
    ):
        item.pop(key, None)


def _resolved_playback_source(
    item: dict[str, Any],
    url: str,
    result: object,
) -> tuple[str, str | None, str | None, str | None]:
    stream, audio = result
    live_status = str(getattr(result, "live_status", "") or "").strip().lower()
    if live_status:
        item["live_status"] = live_status
    if live_status in ("is_live", "live"):
        item["is_live"] = True
    try:
        available_at = float(getattr(result, "available_at", 0.0) or 0.0)
    except (TypeError, ValueError):
        available_at = 0.0
    if available_at > 0.0:
        item["_playback_available_at"] = available_at
    else:
        item.pop("_playback_available_at", None)
    if str(getattr(result, "transport", "direct") or "direct") == "mpv_ytdl":
        _clear_prefetched_stream(item)
        item["_prefetch_skip_until"] = float(time.time()) + _QUEUE_PREFETCH_DEFER_COOLDOWN_SEC
        ytdl_format = str(getattr(result, "ytdl_format", "") or "").strip()
        ytdl_raw = str(getattr(result, "ytdl_raw_options", "") or "").strip()
        operator_raw = (os.getenv("RELAYTV_MPV_YTDL_RAW_OPTIONS") or "").strip()
        if operator_raw:
            ytdl_raw = ",".join(part for part in (operator_raw, ytdl_raw) if part)
        return str(stream), (str(audio) if audio else None), ytdl_format, ytdl_raw
    else:
        _store_prefetched_stream(item, url, stream, audio, available_at)
    return str(stream), (str(audio) if audio else None), None, None


def _queue_prefetch_should_cancel(url: str, last_queued_state: list[float]) -> bool:
    target = normalize_shared_url(str(url or "").strip())
    if not target:
        return True
    now_mono = time.monotonic()
    with state.QUEUE_LOCK:
        in_queue = any(
            isinstance(q, dict)
            and normalize_shared_url(str(q.get("url") or "").strip()) == target
            for q in (state.QUEUE or [])
        )
    if in_queue:
        last_queued_state[0] = now_mono
        return False
    with _INTENT_LOCK:
        current_active = _PLAYBACK_INTENT in _PLAYBACK_ACTIVE_INTENTS
        current_target = _ACTIVE_PLAY_TARGET_URLS.get(_PLAYBACK_INTENT, "")
    if current_active and current_target == target:
        return False
    # If an unrelated play explicitly claimed the current intent, cancel immediately.
    if current_active and current_target and current_target != target:
        return True
    # Preserve a short handoff grace only while queue-advance / active intent
    # transition is popping the head item and entering play_item(item).
    if (current_active or auto_next_transitioning()) and (now_mono - last_queued_state[0]) < 1.5:
        return False
    return True


def _prefetch_queue_item_worker(item: dict[str, Any], url: str) -> None:
    safe_url = public_media.sanitize_public_url(url) or "<media-url>"
    last_queued_state = [time.monotonic()]
    try:
        with resolve_cancel_scope(
            lambda: _queue_prefetch_should_cancel(url, last_queued_state)
        ):
            provider = str(item.get("provider") or provider_from_url(url)).strip().lower()
            if _provider_item_is_live_stream(item, url, provider):
                return
            result = resolve_streams(url)
        _resolved_playback_source(item, url, result)
        debug_log(
            "player",
            f"queue prefetch resolved provider={item.get('provider') or provider_from_url(url)} url={safe_url!r}",
        )
    except ResolverCancelledError:
        debug_log("player", f"queue prefetch cancelled url={safe_url!r}")
    except Exception as exc:
        item["_prefetch_skip_until"] = float(time.time()) + _QUEUE_PREFETCH_ERROR_COOLDOWN_SEC
        debug_log("player", f"queue prefetch failed url={safe_url!r} err={exc}")
    finally:
        with _QUEUE_PREFETCH_LOCK:
            _QUEUE_PREFETCH_INFLIGHT.discard(url)


def _apply_enriched_metadata_to_active_playback(item: dict[str, Any], url: str) -> None:
    if not isinstance(item, dict):
        return
    from . import playback_service

    updated_now: dict[str, Any] | None = None
    should_persist_session = False
    with state.SESSION_LOCK:
        current_now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
        matched_now = bool(
            isinstance(current_now, dict)
            and playback_service.same_playback_item(
                current_now,
                item,
                left_url=str(current_now.get("url") or ""),
                right_url=url,
            )
        )
        candidate_now = (
            dict(current_now) if matched_now and isinstance(current_now, dict) else None
        )
        now_changed = False
        if isinstance(candidate_now, dict):
            new_title = str(item.get("title") or "").strip()
            cur_title = str(candidate_now.get("title") or "").strip()
            cur_url = str(candidate_now.get("url") or url or "").strip()
            if (
                new_title
                and new_title != cur_url
                and (
                    not cur_title
                    or cur_title == cur_url
                    or bool(current_now.get("_metadata_lightweight"))
                    or _is_generic_runtime_title(cur_title, cur_url)
                )
                and candidate_now.get("title") != new_title
            ):
                candidate_now["title"] = new_title
                now_changed = True
            for key in ("thumbnail", "thumbnail_local", "channel", "live_status"):
                val = str(item.get(key) or "").strip()
                if val and candidate_now.get(key) != val:
                    candidate_now[key] = val
                    now_changed = True
            if bool(item.get("is_live")) and not bool(candidate_now.get("is_live")):
                candidate_now["is_live"] = True
                now_changed = True
            if "_metadata_lightweight" in candidate_now:
                candidate_now.pop("_metadata_lightweight", None)
                now_changed = True
            latest_now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
            if (
                latest_now is current_now
                and isinstance(latest_now, dict)
                and playback_service.same_playback_item(
                    latest_now,
                    item,
                    left_url=str(latest_now.get("url") or ""),
                    right_url=url,
                )
            ):
                updated_now = candidate_now
                if now_changed:
                    try:
                        playback_service.update_now_playing(updated_now, persist=False)
                        should_persist_session = True
                    except TypeError:
                        playback_service.update_now_playing(updated_now)
    if should_persist_session:
        state.persist_session()

    history_targets: list[tuple[str, dict[str, Any]]] = []
    item_history_id = str(item.get("history_id") or "").strip()
    now_history_id = (
        str(updated_now.get("history_id") or "").strip()
        if isinstance(updated_now, dict)
        else ""
    )
    if item_history_id:
        item_source = (
            updated_now
            if isinstance(updated_now, dict) and now_history_id == item_history_id
            else item
        )
        history_targets.append((item_history_id, item_source))
    if (
        isinstance(updated_now, dict)
        and now_history_id
        and now_history_id != item_history_id
    ):
        history_targets.append((now_history_id, updated_now))

    for history_id, source in history_targets:
        history_updates: dict[str, Any] = {}
        for key in ("title", "thumbnail", "thumbnail_local", "channel"):
            val = str(source.get(key) or "").strip()
            if val:
                history_updates[key] = val
        if history_updates:
            try:
                state.history_update(history_id, history_updates)
            except Exception:
                pass


def _prefetch_queue_item_metadata_worker(
    item: dict[str, Any], url: str, persist_queue: bool
) -> None:
    try:
        changed = enrich_item_metadata(item)
        if changed and persist_queue:
            try:
                state.persist_queue()
            except Exception:
                pass
        _apply_enriched_metadata_to_active_playback(item, url)
        debug_log(
            "player", f"queue metadata prefetch {'updated' if changed else 'skipped'} url={url!r}"
        )
    except Exception as exc:
        debug_log("player", f"queue metadata prefetch failed url={url!r} err={exc}")
    finally:
        with _QUEUE_METADATA_PREFETCH_LOCK:
            _QUEUE_METADATA_PREFETCH_INFLIGHT.discard(url)


def prefetch_now_playing_metadata(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    if not str(item.get("history_id") or "").strip():
        return False
    if not isinstance(state.NOW_PLAYING, dict):
        return False
    if not _item_needs_metadata_prefetch(item):
        return False
    url = str(item.get("url") or "").strip()
    if not url:
        return False
    metadata_thread = None
    with _QUEUE_METADATA_PREFETCH_LOCK:
        if url not in _QUEUE_METADATA_PREFETCH_INFLIGHT:
            _QUEUE_METADATA_PREFETCH_INFLIGHT.add(url)
            metadata_thread = threading.Thread(
                target=_prefetch_queue_item_metadata_worker,
                args=(item, url, False),
                daemon=True,
                name="relaytv-now-playing-metadata-prefetch",
            )
    if metadata_thread is not None:
        metadata_thread.start()
        return True
    return False


def prefetch_queue_item_stream(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    url = str(item.get("url") or "").strip()
    if not url:
        return False

    started = False
    metadata_thread = None
    if _item_needs_metadata_prefetch(item):
        with _QUEUE_METADATA_PREFETCH_LOCK:
            if url not in _QUEUE_METADATA_PREFETCH_INFLIGHT:
                _QUEUE_METADATA_PREFETCH_INFLIGHT.add(url)
                metadata_thread = threading.Thread(
                    target=_prefetch_queue_item_metadata_worker,
                    args=(item, url, True),
                    daemon=True,
                    name="relaytv-queue-metadata-prefetch",
                )
                started = True
    if metadata_thread is not None:
        metadata_thread.start()

    if not _item_should_prefetch_stream(item):
        return started
    if _fresh_prefetched_stream(item) is not None:
        return True
    if _item_prefetch_cooling_down(item):
        return started
    stream_thread = None
    with _QUEUE_PREFETCH_LOCK:
        if url in _QUEUE_PREFETCH_INFLIGHT:
            return True
        _QUEUE_PREFETCH_INFLIGHT.add(url)
        stream_thread = threading.Thread(
            target=_prefetch_queue_item_worker,
            args=(item, url),
            daemon=True,
            name="relaytv-queue-prefetch",
        )
    if stream_thread is not None:
        stream_thread.start()
    return True


def _mpv_up_next_eligible_item(item: object) -> bool:
    """Return True when queue head is safe for mpv seamless up-next handoff."""
    url = _queue_item_play_url(item)
    if not url:
        return False
    if media_identity.is_sentinel_media_url(url) is not None:
        return False
    if isinstance(item, dict):
        provider = str(item.get("provider") or "").strip().lower()
    else:
        provider = ""
    if not provider:
        provider = str(provider_from_url(url) or "").strip().lower()
    prefer_mpv_ytdl = _env_bool("RELAYTV_MPV_YTDL", True)
    force_resolve_provider = provider in _providers_forced_to_resolve()
    # Keep resolver-only providers out of mpv's internal queue to avoid false
    # handoff consumption when extractor/auth fails before playback starts.
    if (not prefer_mpv_ytdl) or force_resolve_provider:
        return False
    # IPTV and Plex carry opaque catalog references that must be re-resolved
    # (and redacted in NOW_PLAYING/history/session), RTSP cameras often cap
    # concurrent connections so queued feeds must not be pre-opened, and any
    # header-bearing item needs its per-channel headers installed. mpv's direct
    # playlist handoff does none of these, so route them through play_item.
    if not media_identity.provider_supports_mpv_up_next(provider):
        return False
    if isinstance(item, dict) and _item_http_headers(item):
        return False
    if _item_should_prefetch_stream(item):
        return False
    return True


def queue_preload_pending() -> bool:
    with _MPV_UPNEXT_LOCK:
        return bool(_MPV_UPNEXT_ARMED_ID or _MPV_UPNEXT_ARMED_URL or _MPV_UPNEXT_PENDING)


def _reset_mpv_up_next_state(*, pending: bool = False) -> None:
    global _MPV_UPNEXT_ARMED_ID, _MPV_UPNEXT_ARMED_URL, _MPV_UPNEXT_ARMED_AT, _MPV_UPNEXT_PENDING
    with _MPV_UPNEXT_LOCK:
        _MPV_UPNEXT_PENDING = pending
        _MPV_UPNEXT_ARMED_ID = ""
        _MPV_UPNEXT_ARMED_URL = ""
        _MPV_UPNEXT_ARMED_AT = 0.0


def _set_mpv_process_start_option_active(active: bool) -> None:
    global _MPV_PROCESS_START_OPTION_ACTIVE
    with _MPV_UPNEXT_LOCK:
        _MPV_PROCESS_START_OPTION_ACTIVE = bool(active)


def _mpv_up_next_load_target(item: object) -> tuple[list[object], str] | None:
    """Return the mpv loadfile command and armed media URL for queue head."""
    if _MPV_PROCESS_START_OPTION_ACTIVE:
        return None
    if isinstance(item, dict) and item.get("_relaytv_interrupt_preserved") is True:
        return None
    head_url = _queue_item_play_url(item)
    if not head_url:
        return None
    if _mpv_up_next_eligible_item(item):
        target = youtube_stream.proxy_url(head_url)
        return (["loadfile", target, "append-play"], target)
    prefetched = _fresh_prefetched_stream(item)
    if prefetched is None:
        return None
    stream_url, audio_url = prefetched
    if not stream_url:
        return None
    stream_url = youtube_stream.proxy_url(stream_url)
    cmd: list[object] = ["loadfile", stream_url, "append-play"]
    if audio_url:
        audio_url = youtube_stream.proxy_url(audio_url)
        cmd.extend(["-1", _mpv_format_loadfile_opt("audio-files-append", audio_url)])
    return cmd, stream_url


def _current_playlist_bounds() -> tuple[int, int] | None:
    props = mpv_get_many(["playlist-pos", "playlist-count"], fresh=True)
    pos, count = props.get("playlist-pos"), props.get("playlist-count")
    if type(pos) is not int or type(count) is not int or not 0 <= pos < count:
        return None
    return pos, count


def _playlist_edit(command: list, expected_generation: str | None) -> dict:
    """Fence edits after the bounds read, without locking across a slow sample."""
    if expected_generation is None:
        return mpv_command(command)
    from . import playback_service

    playback_service.require_generation(expected_generation)
    with control_dispatch(expected_generation):
        result = mpv_command(command)
    playback_service.require_generation(expected_generation)
    return result


def _remove_mpv_playlist_entry(index: int, expected_generation: str | None) -> bool:
    result = _playlist_edit(["playlist-remove", index], expected_generation)
    return isinstance(result, dict) and result.get("error") == "success"


def _clear_mpv_playlist_after_current(expected_generation: str | None = None) -> bool:
    bounds = _current_playlist_bounds()
    if bounds is None:
        return False
    pos, count = bounds
    return all(_remove_mpv_playlist_entry(idx, expected_generation) for idx in range(count - 1, pos, -1))


def _clear_mpv_playlist_before_current(expected_generation: str | None = None) -> bool:
    bounds = _current_playlist_bounds()
    if bounds is None:
        return False
    pos, _ = bounds
    return all(_remove_mpv_playlist_entry(0, expected_generation) for _ in range(pos))


def _prime_mpv_up_next_from_queue(*, force: bool = False, expected_generation: str | None = None) -> bool:
    """Serialize trim and append without holding queue or player state locks over IPC."""
    with _MPV_UPNEXT_RECONCILE_LOCK:
        return _reconcile_mpv_up_next(force=force, expected_generation=expected_generation)


def _reconcile_mpv_up_next(*, force: bool, expected_generation: str | None = None) -> bool:
    global _MPV_UPNEXT_ARMED_ID, _MPV_UPNEXT_ARMED_URL, _MPV_UPNEXT_ARMED_AT, _MPV_UPNEXT_PENDING
    if str(getattr(state, "SESSION_STATE", "idle") or "idle").strip().lower() == "closed":
        _reset_mpv_up_next_state()
        return False
    with _MPV_UPNEXT_LOCK:
        needs_cleanup = bool(_MPV_UPNEXT_ARMED_ID or _MPV_UPNEXT_PENDING)
    if not _is_playing():
        _reset_mpv_up_next_state(pending=needs_cleanup)
        return False
    if not os.path.exists(IPC_PATH):
        snap = _qt_shell_runtime_snapshot(max_age_sec=10.0)
        if not isinstance(snap, dict) or not str(snap.get("control_file") or "").strip():
            _reset_mpv_up_next_state(pending=needs_cleanup)
            return False

    with state.QUEUE_LOCK:
        head = state.QUEUE[0] if state.QUEUE else None

    # An appended file can start before our EOF handler restores an
    # interrupted item. Never wait on a restore that may itself be priming.
    from . import playback_service

    target = None
    if head is not None and not playback_service.temporary_restore_pending(blocking=False):
        target = _mpv_up_next_load_target(head)
        if target is None:
            try:
                prefetch_queue_item_stream(head)
            except Exception:
                pass
    if target is None and not needs_cleanup:
        return False

    head_id = _queue_item_identity(head)
    if target is not None and not force:
        with _MPV_UPNEXT_LOCK:
            if head_id == _MPV_UPNEXT_ARMED_ID and target[1] == _MPV_UPNEXT_ARMED_URL:
                return True

    # Invalidate the fast path *before* editing. A failed read, partial
    # trim or lost append reply leaves work for the next ordinary tick,
    # even if the desired head is unchanged or the queue is now empty.
    playback_service.require_generation(expected_generation)
    _reset_mpv_up_next_state(pending=True)
    try:
        fence = {"expected_generation": expected_generation} if expected_generation is not None else {}
        if not _clear_mpv_playlist_before_current(**fence) or not _clear_mpv_playlist_after_current(**fence):
            return False
        if target is None:
            _reset_mpv_up_next_state()
            return False
        load_cmd, armed_url = target
        result = _playlist_edit(load_cmd, expected_generation)
        if not isinstance(result, dict) or result.get("error") != "success":
            return False
    except HTTPException as exc:
        if expected_generation is not None and exc.status_code == 409:
            raise
        return False
    except Exception:
        return False

    with _MPV_UPNEXT_LOCK:
        _MPV_UPNEXT_PENDING = False
        _MPV_UPNEXT_ARMED_ID = head_id
        _MPV_UPNEXT_ARMED_URL = armed_url
        _MPV_UPNEXT_ARMED_AT = time.time()
    return True


def prime_mpv_up_next_from_queue(*, force: bool = False, expected_generation: str | None = None) -> bool:
    """Public wrapper for routes/tests."""
    if expected_generation is not None:
        return _prime_mpv_up_next_from_queue(force=force, expected_generation=expected_generation)
    return _prime_mpv_up_next_from_queue(force=force)


class QueueAdvanceEmptyError(RuntimeError):
    """Raised when queue advance is requested but no queued item is available."""


class QueueAdvanceSuppressedError(RuntimeError):
    """Raised when auto-next queue advance is suppressed by explicit user close/stop."""


def _interrupt_preserved_item(item: object) -> bool:
    return isinstance(item, dict) and item.get("_relaytv_interrupt_preserved") is True


def _auto_next_suppressed() -> bool:
    if str(getattr(state, "SESSION_STATE", "idle") or "idle").strip().lower() == "closed":
        return True
    return False


def _attempt_playlist_next_handoff(
    *, expected_generation: str | None = None, poll_sleep: Callable[[float], None] | None = None
) -> str | None:
    from . import playback_service

    intent = current_playback_intent()
    previous = playback_service.session_identity(state.NOW_PLAYING)
    with state.QUEUE_LOCK:
        if not state.QUEUE:
            raise QueueAdvanceEmptyError("Queue is empty")
        head = state.QUEUE[0]
    # mpv playlist-next cannot apply app-level resume seeks for queued items.
    # If queue head carries a resume position, force dequeue/play_item handoff.
    if isinstance(head, dict):
        try:
            head_resume = (
                float(head.get("resume_pos")) if head.get("resume_pos") is not None else None
            )
        except Exception:
            head_resume = None
        if head_resume is not None and head_resume > 0.0:
            return None
    else:
        head_resume = None

    if not head:
        raise QueueAdvanceEmptyError("Queue is empty")

    with _MPV_UPNEXT_LOCK:
        already_armed = bool(_MPV_UPNEXT_ARMED_ID and _MPV_UPNEXT_ARMED_URL)
    if already_armed and not is_playing():
        seamless_ready = True
    else:
        try:
            fence = {"expected_generation": expected_generation} if expected_generation is not None else {}
            seamless_ready = bool(prime_mpv_up_next_from_queue(force=False, **fence))
        except HTTPException as exc:
            if expected_generation is not None and exc.status_code == 409:
                raise
            seamless_ready = False
        except Exception:
            seamless_ready = False
    if not seamless_ready:
        return None

    playback_service.require_generation(expected_generation)
    try:
        with control_dispatch(expected_generation):
            result = mpv_command(["playlist-next", "force"])
    except HTTPException as exc:
        if exc.status_code == 409 and expected_generation is not None:
            raise
        return None
    except Exception:
        result = {"error": "exception"}
    if not isinstance(result, dict) or result.get("error") != "success":
        return None

    try:
        confirm_polls = int(os.getenv("RELAYTV_QUEUE_HANDOFF_CONFIRM_POLLS", "20"))
    except Exception:
        confirm_polls = 20
    confirm_polls = max(1, min(confirm_polls, 60))
    try:
        confirm_interval = float(
            os.getenv("RELAYTV_QUEUE_HANDOFF_CONFIRM_POLL_INTERVAL_SEC", "0.05")
        )
    except Exception:
        confirm_interval = 0.05
    confirm_interval = max(0.01, min(confirm_interval, 0.25))

    last_props: dict[str, Any] = {}
    for i in range(confirm_polls):
        try:
            sample = mpv_get_many(
                ["playlist-pos", "playlist-count", "time-pos", "path", "pause"],
                fresh=True,
            )
            last_props = sample if isinstance(sample, dict) else {}
        except Exception:
            last_props = {}
        if expected_generation is not None and (
            not playback_intent_current(intent)
            or playback_service.session_identity(state.NOW_PLAYING) != previous
        ):
            raise HTTPException(409, "superseded")
        try:
            if _consume_mpv_queued_next_if_started(
                last_props, force_playlist_advance=True, expected_intent=intent,
            ):
                if expected_generation is not None and not playback_intent_current(intent):
                    raise HTTPException(409, "superseded")
                return "mpv_playlist_next"
        except HTTPException:
            raise
        except Exception:
            pass
        if i < (confirm_polls - 1):
            if callable(poll_sleep):
                poll_sleep(confirm_interval)
            else:
                time.sleep(confirm_interval)

    # A successful IPC response only confirms that mpv accepted the command;
    # it does not mean the next playlist entry actually started. Publishing an
    # unconfirmed handoff as success leaves the queue head in place, so the
    # natural-end worker retries playlist-next forever while the UI alternates
    # between its transition and idle surfaces. Retire the stale internal
    # playlist and let advance_queue_playback use its normal dequeue/play_item
    # fallback in this same, serialized advance operation.
    logger.warning(
        "mpv_playlist_next_unconfirmed playlist_pos=%s playlist_count=%s path_present=%s action=dequeue_play_item",
        last_props.get("playlist-pos"),
        last_props.get("playlist-count"),
        bool(str(last_props.get("path") or "").strip()),
    )
    playback_service.require_generation(expected_generation)
    try:
        cleanup = _playlist_edit(["playlist-clear"], expected_generation)
        if not isinstance(cleanup, dict) or cleanup.get("error") != "success":
            logger.warning("mpv_playlist_next_cleanup_failed error=%s", cleanup)
    except Exception as exc:
        logger.warning("mpv_playlist_next_cleanup_failed error=%s", exc)
    _reset_mpv_up_next_state()
    return None


def _player_tv_t(key: str, *, count: int | float | None = None, **variables: object) -> str:
    """Resolve a TV notification string against the configured TV locale."""
    from . import i18n

    settings_payload = None
    try:
        current = state.get_settings() if hasattr(state, "get_settings") else None
        if isinstance(current, dict):
            raw_loc = current.get("locale")
            if raw_loc is not None and str(raw_loc).strip().lower() not in ("", "auto"):
                settings_payload = current
    except Exception:
        settings_payload = None
    return i18n.tv_t(key, settings_payload=settings_payload, count=count, **variables)


def _notify_warn_toast(text: str) -> None:
    """Deliver a warn toast from a daemon thread.

    The toast path can block on Qt shell IPC and callers may hold
    ADVANCE_LOCK, so never toast inline.
    """

    def _run() -> None:
        try:
            from .routes import _push_overlay_toast

            _push_overlay_toast(text=text, duration=6.0, level="warn", icon="play")
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True).start()


def _notify_bot_check_toast(text: str) -> None:
    """Deliver a bot-check warn toast without blocking the caller."""
    _notify_warn_toast(text)


def _notify_bot_check_skip(item: object) -> None:
    """Toast that a queue item was skipped because YouTube demanded a bot check."""
    label = ""
    if isinstance(item, dict):
        label = str(item.get("title") or item.get("url") or "").strip()
    text = (
        _player_tv_t("tv.toast.skipped_bot_check_titled", title=label)
        if label
        else _player_tv_t("tv.toast.skipped_bot_check")
    )
    _notify_bot_check_toast(text)


def _notify_unplayable_skip(item: object) -> None:
    """Toast that a queue item was skipped because it is unplayable."""
    label = ""
    if isinstance(item, dict):
        label = str(item.get("title") or item.get("url") or "").strip()
    else:
        label = str(item or "").strip()
    text = (
        _player_tv_t("tv.toast.skipped_unplayable_titled", title=label)
        if label
        else _player_tv_t("tv.toast.skipped_unplayable")
    )
    _notify_warn_toast(text)


def _notify_upcoming_skip(item: object, reason: str = "") -> None:
    """Toast that a queue item was skipped because it has not premiered or gone live yet."""
    label = ""
    if isinstance(item, dict):
        label = str(item.get("title") or item.get("url") or "").strip()
    else:
        label = str(item or "").strip()
    effective_reason = reason or _player_tv_t("tv.toast.reason_upcoming")
    text = (
        _player_tv_t("tv.toast.skipped_upcoming_titled", reason=effective_reason, title=label)
        if label
        else _player_tv_t("tv.toast.skipped_upcoming", reason=effective_reason)
    )
    _notify_warn_toast(text)


def _notify_post_live_processing(item: object) -> None:
    title = ""
    if isinstance(item, dict):
        title = str(item.get("title") or item.get("url") or "").strip()
    else:
        title = str(item or "").strip()
    text = (
        _player_tv_t("tv.toast.post_live_processing_titled", title=title)
        if title
        else _player_tv_t("tv.toast.post_live_processing")
    )
    _notify_warn_toast(text)


def _notify_post_live_relay(item: object) -> None:
    """Set expectations for relayed replays: plays from the start, no seeking."""
    text = _player_tv_t("tv.toast.post_live_relay_playing")

    def _run() -> None:
        try:
            from .routes import _push_overlay_toast

            _push_overlay_toast(
                text=text,
                duration=6.0,
                level="info",
                icon="play",
            )
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True).start()


def _post_live_relay_source(item: object, result: object) -> str | None:
    """Start a relay pipeline for a still-processing replay.

    Returns the loopback stream URL for mpv, or None when the relay is
    disabled or failed to start — callers then fall back to skip+toast, so
    the worst outcome of a relay problem is the pre-relay behavior.
    """
    if not postlive_relay.relay_enabled():
        return None
    try:
        session = postlive_relay.create_session(
            str(getattr(result, "stream", "") or ""),
            str(getattr(result, "ytdl_format", "") or ""),
            tuple(getattr(result, "ytdlp_args", ()) or ()),
        )
    except Exception as exc:
        logger.warning("post_live_relay_unavailable error=%s", str(exc)[:300])
        return None
    title = ""
    if isinstance(item, dict):
        title = str(item.get("title") or item.get("url") or "").strip()
    logger.info(
        "post_live_relay_started token=%s title=%s",
        session.token,
        title[:120],
    )
    _notify_post_live_relay(item)
    return postlive_relay.relay_url(session.token)


_POST_LIVE_UPGRADE_POLL_SEC = 2.0
_POST_LIVE_UPGRADE_PATH_MISS_LIMIT = 10


def _notify_post_live_seek_ready() -> None:
    try:
        from .routes import _push_overlay_toast

        _push_overlay_toast(
            text=_player_tv_t("tv.toast.post_live_seek_ready"),
            duration=5.0,
            level="info",
            icon="play",
        )
    except Exception:
        pass


def _relay_token_from_url(stream_url: str) -> str:
    text = str(stream_url or "").strip()
    marker = "/postlive/"
    if marker not in text or not text.endswith(".mkv"):
        return ""
    return text.rsplit("/", 1)[-1][: -len(".mkv")]


def close_postlive_relay_for_item(
    item_or_url: object,
    *,
    reason: str,
    exclude_token: str = "",
) -> None:
    """Close any active post-live relay session owned by an ending item."""
    candidates: list[str] = []
    if isinstance(item_or_url, dict):
        for key in ("stream", "_resolved_stream", "url"):
            val = str(item_or_url.get(key) or "").strip()
            if val:
                candidates.append(val)
        prep = item_or_url.get("_prepared_post_live_relay")
        if isinstance(prep, dict):
            prep_stream = str(prep.get("stream") or "").strip()
            if prep_stream:
                candidates.append(prep_stream)
    elif isinstance(item_or_url, str):
        candidates.append(item_or_url.strip())
    seen: set[str] = set()
    for raw_url in candidates:
        tok = _relay_token_from_url(raw_url)
        if not tok or tok == exclude_token or tok in seen:
            continue
        seen.add(tok)
        try:
            postlive_relay.close_session(tok, reason=reason)
        except Exception:
            pass


_POST_LIVE_UPGRADED_LOCK = threading.Lock()
_POST_LIVE_UPGRADED_SPOOLS: dict[str, str] = {}
_PLAYBACK_LOAD_STARTED_TS: float = 0.0


def _note_playback_load_started_ts(ts: float | None = None) -> None:
    global _PLAYBACK_LOAD_STARTED_TS
    _PLAYBACK_LOAD_STARTED_TS = float(time.time() if ts is None else ts)


def _record_upgraded_postlive_spool(token: str, spool_path: str) -> None:
    tok = str(token or "").strip()
    spool = str(spool_path or "").strip()
    if not tok or not spool:
        return
    with _POST_LIVE_UPGRADED_LOCK:
        _POST_LIVE_UPGRADED_SPOOLS[tok] = spool
        while len(_POST_LIVE_UPGRADED_SPOOLS) > 32:
            oldest = next(iter(_POST_LIVE_UPGRADED_SPOOLS))
            _POST_LIVE_UPGRADED_SPOOLS.pop(oldest, None)
    try:
        from . import playback_service

        should_persist = False
        with state.SESSION_LOCK:
            current = state.NOW_PLAYING
            if (
                isinstance(current, dict)
                and _relay_token_from_url(str(current.get("stream") or "")) == tok
                and current.get("_postlive_spool_path") != spool
            ):
                updated = dict(current)
                updated["_postlive_spool_path"] = spool
                try:
                    playback_service.update_now_playing(updated, persist=False)
                    should_persist = True
                except TypeError:
                    playback_service.update_now_playing(updated)
        if should_persist:
            state.persist_session()
    except Exception:
        pass


def _upgraded_postlive_spool_path(token: str, now_item: dict | None = None) -> str:
    tok = str(token or "").strip()
    candidates: list[str] = []
    if isinstance(now_item, dict):
        recorded_item_spool = str(now_item.get("_postlive_spool_path") or "").strip()
        if recorded_item_spool:
            candidates.append(recorded_item_spool)
    if tok:
        with _POST_LIVE_UPGRADED_LOCK:
            recorded_spool = str(_POST_LIVE_UPGRADED_SPOOLS.get(tok) or "").strip()
        if recorded_spool:
            candidates.append(recorded_spool)
        try:
            ready = postlive_relay.spool_ready_path(tok)
            if ready:
                candidates.append(str(ready).strip())
        except Exception:
            pass
    for cand in candidates:
        if cand and os.path.exists(cand):
            return cand
    return ""


def _is_progressive_postlive_item(item: dict | None) -> bool:
    """True while a post-live item is reading the unseekable progressive relay."""
    if not isinstance(item, dict):
        return False
    tok = _relay_token_from_url(str(item.get("stream") or ""))
    if not tok:
        return False
    return not bool(_upgraded_postlive_spool_path(tok, item))


def _post_live_upgrade_step(token: str, expected_url: str, path_misses: int) -> tuple[str, int]:
    """One poll of the relay-to-local-file upgrade watch.

    Returns (verdict, path_misses): 'wait' to keep polling, 'stop' when the
    upgrade is impossible or no longer relevant, 'upgraded' after swapping
    mpv onto the finalized spool file.
    """
    spool = postlive_relay.spool_ready_path(token)
    if spool is None and postlive_relay.get_session(token) is None:
        return "stop", path_misses
    try:
        current = mpv_get("path")
    except Exception:
        current = None
    current_text = str(current or "").strip()
    if current_text and current_text != expected_url:
        return "stop", path_misses
    if not current_text:
        # Only swap on a positive match: an idle or EOF'd player must not
        # be yanked back into the replay.
        path_misses += 1
        if path_misses > _POST_LIVE_UPGRADE_PATH_MISS_LIMIT:
            return "stop", path_misses
        return "wait", path_misses
    if spool is None:
        return "wait", 0
    pos = None
    try:
        raw_pos = mpv_get("time-pos")
        if raw_pos is not None:
            pos = max(0.0, float(raw_pos))
    except Exception:
        pos = None
    with MPV_LOCK:
        now_item = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
        if (
            isinstance(now_item, dict)
            and _relay_token_from_url(str(now_item.get("stream") or "")) == token
            and now_item.get("closed") is True
        ):
            return "stop", 0
        try:
            locked_current = str(mpv_get("path") or "").strip()
        except Exception:
            locked_current = ""
        if locked_current != expected_url:
            return "stop", 0
        swapped = _load_stream_in_existing_mpv(spool, start_pos=pos, pause=None)
    if not swapped:
        # Seamless replace declined; the progressive stream keeps playing
        # exactly as before, just without the timeline upgrade.
        return "stop", 0
    _record_upgraded_postlive_spool(token, str(spool))
    logger.info("post_live_relay_upgraded token=%s spool=%s start_pos=%s", token, spool, pos)
    _notify_post_live_seek_ready()
    return "upgraded", 0


def _arm_post_live_relay_upgrade(stream_url: str) -> None:
    """Watch a relay playback and swap mpv onto the finalized spool file.

    Once the download completes, ffmpeg seeks back and writes duration and
    cues, turning the spool into an ordinary seekable mkv. Reloading it at
    the current position upgrades the session from progressive/no-timeline
    to full seeking; until then playback continues off the tail-followed
    stream untouched.
    """
    token = _relay_token_from_url(stream_url)
    if not token:
        return

    def _run() -> None:
        misses = 0
        while True:
            time.sleep(_POST_LIVE_UPGRADE_POLL_SEC)
            try:
                verdict, misses = _post_live_upgrade_step(token, stream_url, misses)
            except Exception:
                return
            if verdict != "wait":
                return

    threading.Thread(target=_run, name="relaytv-postlive-upgrade", daemon=True).start()


def _playback_start_timeout_sec() -> float:
    raw = (os.getenv("RELAYTV_PLAYBACK_START_TIMEOUT_SEC") or "45").strip()
    try:
        return max(0.0, float(raw))
    except Exception:
        return 45.0


_VOLATILE_MEDIA_QUERY_KEYS = frozenset(
    {
        "access_token",
        "api_key",
        "apikey",
        "auth",
        "expires",
        "exp",
        "signature",
        "sig",
        "token",
        "x-emby-token",
        "x-jellyfin-token",
        "x-plex-token",
        "jwt",
    }
)


def _same_media_ref(left: object, right: object) -> bool:
    """Compare queue and telemetry paths, preserving media selectors like id= and v=."""

    def parts(raw: str) -> tuple[str, str, str, list[tuple[str, str]]] | None:
        try:
            parsed = urlsplit(raw)
            if not (parsed.scheme and parsed.netloc):
                return None
            query = sorted(
                (key.lower(), value)
                for key, value in parse_qsl(parsed.query, keep_blank_values=True)
                if key.lower() not in _VOLATILE_MEDIA_QUERY_KEYS
            )
        except ValueError:
            return None
        return parsed.scheme.lower(), parsed.netloc.lower(), parsed.path, query

    a, b = str(left or "").strip(), str(right or "").strip()
    if not a or not b:
        return False
    if a == b:
        return True
    normalized = parts(a)
    return normalized is not None and normalized == parts(b)


def cec_sample_matches_playback(props: dict[str, Any], now: dict | None) -> bool:
    """mpv can enter the next file before the tracker publishes NOW_PLAYING."""
    with _MPV_UPNEXT_LOCK:
        armed_url = _MPV_UPNEXT_ARMED_URL
        armed = bool(_MPV_UPNEXT_ARMED_ID or armed_url)
    path = props.get("path")
    if armed:
        # The same URL may appear twice in the playlist. A path match
        # alone cannot identify which instance would receive the command.
        position = props.get("playlist-pos")
        if position is None:
            if _same_media_ref(path, armed_url):
                return False
        elif position not in (0, "0"):
            return False
    return _telemetry_matches_active_playback_path(
        path, now, require_match=armed or auto_next_transitioning()
    )


_playlist_path: tuple[str, str] = ("", "")


def remember_playlist_path(reference: str, path: str) -> None:
    global _playlist_path
    _playlist_path = reference, path


def _telemetry_matches_active_playback_path(
    runtime_path: str | None, now_item: dict | None, *, require_match: bool = False
) -> bool:
    path = str(runtime_path or "").strip()
    if not path or not isinstance(now_item, dict):
        return not require_match
    reference, private_path = _playlist_path
    if reference and now_item.get("url") == reference:
        return bool(private_path and _same_media_ref(path, private_path))
    candidates: set[str] = set()
    for key in ("stream", "_resolved_stream", "_postlive_spool_path", "_local_stream_path", "url"):
        raw_val = str(now_item.get(key) or "").strip()
        if not raw_val:
            continue
        candidates.add(raw_val)
        try:
            proxied = str(youtube_stream.peek_proxy_url(raw_val) or "").strip()
            if proxied:
                candidates.add(proxied)
        except Exception:
            pass
    tok = _relay_token_from_url(str(now_item.get("stream") or ""))
    if tok:
        spool_cand = _upgraded_postlive_spool_path(tok, now_item)
        if spool_cand:
            candidates.add(spool_cand)
    if not candidates:
        return not require_match
    return path in candidates or any(_same_media_ref(path, candidate) for candidate in candidates)


def _playback_runtime_started() -> bool:
    """Return True once the current media actually produced playback.

    Queries mpv IPC directly instead of ``mpv_get``: its stale-cache fallback
    can echo the previous media's time-pos while the new stream is still
    stuck loading, which is exactly the state this check must detect.
    """
    try:
        r = mpv_command(["get_property", "time-pos"])
        if isinstance(r, dict) and r.get("error") == "success":
            data = r.get("data")
            if isinstance(data, (int, float)) and not isinstance(data, bool) and float(data) >= 0.0:
                return True
    except Exception:
        pass
    try:
        telemetry = qt_shell_runtime_telemetry(max_age_sec=5.0) or {}
        if telemetry.get("available", True) is not True:
            return False
        now_item = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
        load_started = float(_PLAYBACK_LOAD_STARTED_TS or 0.0)
        if isinstance(now_item, dict):
            try:
                started_attr = float(now_item.get("started") or 0.0)
            except (TypeError, ValueError):
                started_attr = 0.0
            if started_attr > load_started:
                load_started = started_attr
        sample_ts: float | None = None
        raw_ts = telemetry.get("ts")
        if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
            sample_ts = float(raw_ts)
        else:
            raw_age = telemetry.get("age_sec")
            if isinstance(raw_age, (int, float)) and not isinstance(raw_age, bool):
                sample_ts = time.time() - float(raw_age)
        if sample_ts is not None and load_started > 0.0 and sample_ts < load_started:
            return False
        runtime_path = str(telemetry.get("mpv_runtime_path") or "").strip()
        if runtime_path and not _telemetry_matches_active_playback_path(runtime_path, now_item):
            return False
        raw_tpos = telemetry.get("mpv_runtime_time_pos")
        has_decoded_tpos = (
            isinstance(raw_tpos, (int, float))
            and not isinstance(raw_tpos, bool)
            and float(raw_tpos) >= 0.0
        )
        if telemetry.get("mpv_runtime_playback_started") is True or has_decoded_tpos:
            return True
    except Exception:
        pass
    return False


def _rearm_retained_playback_start(failed_intent: int) -> None:
    """Called under _INTENT_LOCK only by the current, failed replacement."""
    if (
        _PENDING_PLAYBACK_START is not None
        and _PLAYBACK_PUBLISHED_INTENT not in (None, failed_intent)
        and _PLAYBACK_LOAD_STARTED_INTENT == _PLAYBACK_PUBLISHED_INTENT
        and isinstance(state.NOW_PLAYING, dict)
    ):
        _arm_playback_start_watchdog(state.NOW_PLAYING, retained=True)


def _arm_playback_start_watchdog(now_item: dict, *, retained: bool = False) -> None:
    """Abort a stream that never starts instead of leaving a silent black screen.

    A resolved URL can accept the connection and then serve nothing (e.g. a
    just-ended YouTube live stream returns 204 for its segment base URL), which
    stalls mpv in loading forever with no user feedback. If the media produces
    no playback within the timeout, toast a warning and hand off to the normal
    end-of-playback policy (advance the queue, or return to idle).

    Called under _INTENT_LOCK as part of publishing a load or retaining it
    after a failed replacement. Only the worker samples the runtime.
    """
    global _PENDING_PLAYBACK_START
    timeout = _playback_start_timeout_sec()
    if timeout <= 0 or not isinstance(now_item, dict):
        return
    history_id = str(now_item.get("history_id") or "")
    started_marker = now_item.get("started")
    label = str(now_item.get("title") or now_item.get("url") or "").strip()
    if not history_id:
        return
    watched_proc = MPV_PROC
    watched_shell = QT_SHELL_PROC
    watched_intent = _PLAYBACK_INTENT
    owner = (
        _PLAYBACK_PUBLISHED_INTENT,
        history_id,
        started_marker,
        id(watched_proc),
        id(watched_shell),
    )
    if retained:
        # The previous thread may already have retired during resolution.
        # Reuse the original deadline only for its still-pending load.
        if (
            _PENDING_PLAYBACK_START is None
            or _PENDING_PLAYBACK_START[0] != owner
            or state.SESSION_STATE not in ("playing", "paused")
        ):
            return
        deadline = _PENDING_PLAYBACK_START[1]
    else:
        deadline = time.monotonic() + timeout
        _PENDING_PLAYBACK_START = (owner, deadline)

    def _same_playback() -> bool:
        current = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
        return (
            isinstance(current, dict)
            and str(current.get("history_id") or "") == history_id
            and current.get("started") == started_marker
            and MPV_PROC is watched_proc
            and QT_SHELL_PROC is watched_shell
            and playback_intent_current(watched_intent)
        )

    def _recovering() -> bool:
        # Qt may need the whole startup grace period to reap a silent child.
        # Its supervisor owns the restart, including the current queue entry.
        snap, _ = _qt_mpv_sample(["time-pos"])
        return _qt_ipc_recovering(snap)

    def _watch() -> None:
        global _PLAYBACK_TRANSITION_UNTIL
        poll_sec = max(0.05, min(2.0, timeout / 5.0))
        while time.monotonic() < deadline:
            time.sleep(poll_sec)
            if not _same_playback():
                return
            if not _recovering() and _playback_runtime_started():
                return
        if not _same_playback() or _recovering() or _playback_runtime_started():
            return
        if str(getattr(state, "SESSION_STATE", "") or "").strip().lower() == "paused":
            return
        logger.warning("playback_start_timeout after_sec=%s title=%s", int(timeout), label[:120])
        _notify_warn_toast(
            _player_tv_t("tv.toast.cant_start_stream_titled", title=label)
            if label
            else _player_tv_t("tv.toast.cant_start_stream")
        )
        # A seamless load can reuse this child while stop waits for the
        # command lane. Serialize the check and send with loadfile.
        with MPV_LOCK:
            if not _same_playback() or state.SESSION_STATE == "paused":
                return
            if retained:
                # A failed resolver extended the transition window. Its
                # guard would otherwise suppress natural_end on an empty queue.
                with _INTENT_LOCK, _PLAYBACK_TRANSITION_LOCK:
                    if watched_intent != _PLAYBACK_INTENT:
                        return
                    _PLAYBACK_TRANSITION_UNTIL = 0.0
            try:
                mpv_command(["stop"])
            except Exception:
                pass
        close_postlive_relay_for_item(
            now_item,
            reason="playback start timeout",
        )
        # A successor can take over while stop is in flight. Never mark it
        # idle or schedule recovery against its process.
        if not _same_playback():
            return
        try:
            from . import playback_service

            if watched_proc is not None and _drm_mode_for_process(watched_proc):
                playback_service.natural_end(drm_owner=(watched_proc, watched_intent))
            else:
                playback_service.natural_end()
        except Exception as exc:
            logger.warning("playback_start_timeout_recover_failed error=%s", exc)

    def _run() -> None:
        global _PENDING_PLAYBACK_START
        try:
            _watch()
        finally:
            with _INTENT_LOCK:
                if watched_intent == _PLAYBACK_INTENT:
                    _PENDING_PLAYBACK_START = None

    threading.Thread(target=_run, daemon=True).start()


def advance_queue_playback(
    *,
    mode: str,
    expected_generation: str | None = None,
    prefer_playlist_next: bool = False,
    poll_sleep: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Advance playback to the next queue item using one shared handoff path."""
    from . import playback_service

    handoff_guard = queue_handoff_suppress_sec()
    if expected_generation is None:
        playback_service.suppress_auto_next(handoff_guard)
    # Keep explicit Next behavior, but automatic advancement must preserve
    # unclassified resolver failures: yt-dlp timeouts also surface as HTTP 400.
    allow_skip_unplayable = mode in {"next", "play_next"}
    skipped_unplayable = 0

    with state.ADVANCE_LOCK, playback_queue_handoff():
        playback_service.require_generation(expected_generation)
        with state.QUEUE_LOCK:
            empty = not state.QUEUE
        # Legacy /next still prefers a seamless *queued* handoff. Only
        # generation-bound TV controls may step an independent mpv playlist.
        if mode == "next" and expected_generation is not None:
            if playback_service.pending_playlist_next():
                return playback_service.pending_next_result()
            if empty:
                return playback_service.advance_independent_playlist(
                    expected_generation=expected_generation, poll_sleep=poll_sleep,
                )
        if expected_generation is not None:
            playback_service.suppress_auto_next(handoff_guard)
        if mode == "auto_next" and _auto_next_suppressed():
            raise QueueAdvanceSuppressedError("auto-next suppressed while session is closed")
        if prefer_playlist_next:
            fence = {"expected_generation": expected_generation} if expected_generation is not None else {}
            method = _attempt_playlist_next_handoff(poll_sleep=poll_sleep, **fence)
            if method:
                playback_service.suppress_auto_next(handoff_guard, extend_only=True)
                return {
                    "status": "playing_next",
                    "now_playing": state.NOW_PLAYING,
                    "method": method,
                }
        control_intent = None
        while True:
            if control_intent is None:
                playback_service.require_generation(expected_generation)
            elif not playback_intent_current(control_intent):
                raise HTTPException(409, "superseded")
            prev_now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
            with state.QUEUE_LOCK:
                if not state.QUEUE:
                    if skipped_unplayable > 0:
                        raise QueueAdvanceEmptyError("No playable items remain in queue")
                    raise QueueAdvanceEmptyError("Queue is empty")
                if mode == "auto_next" and _interrupt_preserved_item(state.QUEUE[0]):
                    if not _runtime_gap_completion_plausible(prev_now):
                        raise QueueAdvanceSuppressedError(
                            "auto-next suppressed for interrupted resume item"
                        )
                next_item = state.QUEUE.pop(0)
                queue_revision = state.queue_revision()
                snapshot = {"queue": list(state.QUEUE), "saved_at": int(time.time())}

            try:
                state.persist_queue_payload(snapshot)
            except Exception as exc:
                logger.warning("queue_persist_failed source=advance_queue_playback error=%s", exc)

            if mode == "auto_next" and _auto_next_suppressed():
                with state.QUEUE_LOCK:
                    state.QUEUE.insert(0, next_item)
                    rollback = {"queue": list(state.QUEUE), "saved_at": int(time.time())}
                try:
                    state.persist_queue_payload(rollback)
                except Exception as exc:
                    logger.warning(
                        "queue_rollback_persist_failed source=auto_next_suppressed error=%s", exc
                    )
                raise QueueAdvanceSuppressedError("auto-next suppressed after dequeue")

            update_history_progress(
                prev_now,
                completed=(
                    _natural_end_item_completed(prev_now)
                    if mode == "auto_next"
                    else _history_item_completed(prev_now)
                ),
                force=True,
            )
            _emit_jellyfin_stopped_from_now(prev_now)
            _emit_plex_timeline_from_now(prev_now, "stopped")
            start_pos = next_item.get("resume_pos") if isinstance(next_item, dict) else None
            try:
                if expected_generation is not None and control_intent is None:
                    control_intent = playback_service.claim_control_intent(expected_generation)
                now = play_item(
                    next_item,
                    use_resolver=True,
                    cec=None if mode == "auto_next" else False,
                    clear_queue=False,
                    mode=mode,
                    **({"playback_intent": control_intent, "raise_on_superseded": True}
                       if control_intent is not None else {}),
                    start_pos=(float(start_pos) if start_pos is not None else None),
                )
            except Exception as exc:
                if expected_generation is not None and (
                    isinstance(exc, PlaybackSupersededError)
                    or (isinstance(exc, HTTPException) and exc.detail == "superseded")
                ):
                    playback_service.restore_superseded_queue_head(next_item, queue_revision)
                    raise HTTPException(409, "superseded") from None
                # A bot check will not clear on retry, so skip the item in
                # every mode; re-queueing it makes auto-next retry it forever.
                bot_check = isinstance(exc, YouTubeBotCheckError)
                post_live_processing = isinstance(exc, YouTubePostLiveProcessingError)
                upcoming = isinstance(exc, YouTubeUpcomingError)
                unavailable = isinstance(exc, YouTubeUnavailableError)
                # A queued IPTV channel whose source was deleted or refreshed to
                # inactive resolves to a 404 that will never recover; skip it in
                # every mode so it cannot permanently block queue advancement.
                iptv_stale = (
                    isinstance(exc, HTTPException)
                    and int(getattr(exc, "status_code", 0) or 0) == 404
                    and isinstance(next_item, dict)
                    and str(next_item.get("provider") or "").strip().lower() == "iptv"
                )
                plex_stale = False
                if (
                    isinstance(next_item, dict)
                    and str(next_item.get("provider") or "").strip().lower() == "plex"
                ):
                    try:
                        from .integrations.plex_client import PlexError

                        plex_stale = (
                            isinstance(exc, PlexError)
                            and int(getattr(exc, "status_code", 0) or 0) == 404
                        )
                    except Exception:
                        plex_stale = False
                skip_unplayable = (
                    bot_check
                    or post_live_processing
                    or upcoming
                    or unavailable
                    or iptv_stale
                    or plex_stale
                    or (
                        allow_skip_unplayable
                        and isinstance(exc, HTTPException)
                        and int(getattr(exc, "status_code", 0) or 0) in (400, 404)
                    )
                )
                if skip_unplayable:
                    skipped_unplayable += 1
                    logger.warning(
                        "queue_skip_unplayable mode=%s skipped=%s bot_check=%s post_live_processing=%s upcoming=%s title=%s error=%s",
                        mode,
                        skipped_unplayable,
                        bot_check,
                        post_live_processing,
                        upcoming,
                        str(next_item.get("title") or next_item.get("url") or "")
                        if isinstance(next_item, dict)
                        else str(next_item or ""),
                        exc,
                    )
                    if bot_check:
                        _notify_bot_check_skip(next_item)
                    elif upcoming:
                        _notify_upcoming_skip(next_item, getattr(exc, "reason", ""))
                    elif not post_live_processing:
                        _notify_unplayable_skip(next_item)
                    continue
                with state.QUEUE_LOCK:
                    state.QUEUE.insert(0, next_item)
                    rollback = {"queue": list(state.QUEUE), "saved_at": int(time.time())}
                try:
                    state.persist_queue_payload(rollback)
                except Exception as persist_exc:
                    logger.warning(
                        "queue_rollback_persist_failed source=advance_queue_exception error=%s",
                        persist_exc,
                    )
                raise

            playback_service.suppress_auto_next(handoff_guard, extend_only=True)
            result = {
                "status": "playing_next",
                "now_playing": now,
                "method": "dequeue_play_item",
            }
            if skipped_unplayable > 0:
                result["skipped_unplayable"] = skipped_unplayable
            return result


def _consume_mpv_queued_next_if_started(
    props: dict[str, Any] | None = None,
    *,
    force_playlist_advance: bool = False,
    expected_intent: int | None = None,
) -> bool:
    """When mpv auto-advances to queued item, consume queue head into app state."""
    from . import playback_service

    intent = current_playback_intent() if expected_intent is None else expected_intent
    if str(getattr(state, "SESSION_STATE", "idle") or "idle").strip().lower() == "closed":
        _reset_mpv_up_next_state()
        return False

    if not _is_playing():
        return False

    with _MPV_UPNEXT_LOCK:
        armed_id = str(_MPV_UPNEXT_ARMED_ID or "")
        armed_url = str(_MPV_UPNEXT_ARMED_URL or "")
    if not armed_id:
        return False

    if not isinstance(props, dict):
        props = mpv_get_many(["playlist-pos", "time-pos", "path"])
    try:
        playlist_pos = int(props.get("playlist-pos") or 0)
    except Exception:
        playlist_pos = 0
    if playlist_pos < 1:
        return False

    prev_now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
    prev_url = _queue_item_play_url(prev_now) if isinstance(prev_now, dict) else ""

    # For explicit user-initiated /next we can trust playlist-pos advancement
    # from mpv even if path/time-pos telemetry lags briefly behind.
    path_confirms_advanced = bool(force_playlist_advance)
    current_path = str(props.get("path") or "").strip()
    if current_path and not force_playlist_advance:
        if armed_url and _same_media_ref(current_path, armed_url):
            path_confirms_advanced = True
        elif prev_url and _same_media_ref(current_path, prev_url):
            return False

    # Guard against false queue consumption when mpv playlist metadata drifts:
    # only consume when current playback position appears to have reset relative
    # to the previous now-playing resume position.
    time_pos: float | None
    try:
        raw_time_pos = props.get("time-pos")
        time_pos = float(raw_time_pos) if raw_time_pos is not None else None
    except Exception:
        time_pos = None
    try:
        min_drop = float(os.getenv("RELAYTV_MPV_UPNEXT_MIN_POSITION_DROP_SEC", "5.0"))
    except Exception:
        min_drop = 5.0
    try:
        max_when_unknown_prev = float(
            os.getenv("RELAYTV_MPV_UPNEXT_CONSUME_MAX_TIMEPOS_SEC", "20.0")
        )
    except Exception:
        max_when_unknown_prev = 20.0
    prev_resume: float | None = None
    if isinstance(prev_now, dict):
        try:
            raw_prev_resume = prev_now.get("resume_pos")
            prev_resume = float(raw_prev_resume) if raw_prev_resume is not None else None
        except Exception:
            prev_resume = None
    if not path_confirms_advanced:
        if (prev_resume is not None) and (time_pos is not None):
            if time_pos >= max(0.0, prev_resume - min_drop):
                return False
        elif (
            (prev_resume is None) and (time_pos is not None) and (time_pos > max_when_unknown_prev)
        ):
            return False

    if not playback_intent_current(intent):
        return False
    previous = playback_service.session_identity(prev_now)
    consumed = None
    with state.QUEUE_LOCK:
        if state.QUEUE:
            idx = next(
                (i for i, q in enumerate(state.QUEUE) if _queue_item_identity(q) == armed_id), None
            )
            if idx is None and armed_url:
                idx = next(
                    (
                        i
                        for i, q in enumerate(state.QUEUE)
                        if _same_media_ref(_queue_item_play_url(q), armed_url)
                    ),
                    None,
                )
            if idx is not None:
                candidate_item = state.QUEUE[idx]
                if _interrupt_preserved_item(
                    candidate_item
                ) and not _runtime_gap_completion_plausible(prev_now):
                    _reset_mpv_up_next_state()
                    return False
                consumed = candidate_item
                revision = state.queue_revision()

    if not playback_intent_current(intent):
        return False
    if consumed is None:
        _reset_mpv_up_next_state()
        try:
            _prime_mpv_up_next_from_queue(force=True)
        except Exception:
            pass
        return False

    completed = (
        _natural_end_item_completed(prev_now)
        if not force_playlist_advance
        else _history_item_completed(prev_now)
    )
    url = _queue_item_play_url(consumed)
    title = url
    provider = provider_from_url(url)
    now_item: dict[str, Any] = {
        "input": url,
        "url": url,
        "title": title,
        "provider": provider,
        "stream": url,
        "audio": None,
        "started": int(time.time()),
        "mode": "auto_next_queue",
        "_playback_started_pos": 0.0,
    }
    if isinstance(consumed, dict):
        now_item["title"] = consumed.get("title") or title
        now_item["provider"] = consumed.get("provider") or provider
        now_item["thumbnail"] = consumed.get("thumbnail")
        now_item["thumbnail_local"] = consumed.get("thumbnail_local")
        now_item["channel"] = consumed.get("channel")
        raw_consumed_dur = (
            consumed.get("duration_sec")
            if consumed.get("duration_sec") is not None
            else consumed.get("duration")
        )
        try:
            consumed_dur = float(raw_consumed_dur) if raw_consumed_dur is not None else None
        except (TypeError, ValueError):
            consumed_dur = None
        if consumed_dur is not None and math.isfinite(consumed_dur) and consumed_dur > 0.0:
            now_item["duration_sec"] = consumed_dur
        if consumed.get("live_status"):
            now_item["live_status"] = consumed.get("live_status")
        consumed_live_status = str(consumed.get("live_status") or "").strip().lower()
        if _item_looks_like_live_stream(consumed) and consumed_live_status not in {
            "was_live",
            "not_live",
            "post_live",
            "is_upcoming",
        }:
            now_item["is_live"] = True
        prefetched = _fresh_prefetched_stream(consumed)
        if prefetched is not None:
            prefetched_stream, prefetched_audio = prefetched
            now_item["stream"] = prefetched_stream
            now_item["audio"] = prefetched_audio
        if consumed.get("jellyfin_item_id"):
            now_item["jellyfin_item_id"] = consumed.get("jellyfin_item_id")
        if consumed.get("jellyfin_media_source_id"):
            now_item["jellyfin_media_source_id"] = consumed.get("jellyfin_media_source_id")
        if consumed.get("jellyfin_stream_mode"):
            now_item["jellyfin_stream_mode"] = consumed.get("jellyfin_stream_mode")
        if consumed.get("jellyfin_stream_reason"):
            now_item["jellyfin_stream_reason"] = consumed.get("jellyfin_stream_reason")
        if consumed.get("jellyfin_audio_stream_index") is not None:
            now_item["jellyfin_audio_stream_index"] = consumed.get("jellyfin_audio_stream_index")
        if consumed.get("jellyfin_subtitle_stream_index") is not None:
            now_item["jellyfin_subtitle_stream_index"] = consumed.get(
                "jellyfin_subtitle_stream_index"
            )
        if isinstance(consumed.get("audio_streams"), list):
            now_item["audio_streams"] = list(consumed["audio_streams"])
        if isinstance(consumed.get("subtitle_streams"), list):
            now_item["subtitle_streams"] = list(consumed["subtitle_streams"])
        for jf_key in (
            "jellyfin_play_session_id",
            "jellyfin_subtitle_burned_in",
            "jellyfin_controlling_user_id",
            "browse_server_id",
            "browse_server_type",
            "audio_language",
            "subtitle_language",
            "jellyfin_audio_language",
            "jellyfin_subtitle_language",
            "_jellyfin_metadata_user_id",
        ):
            if consumed.get(jf_key):
                now_item[jf_key] = consumed.get(jf_key)
        if consumed.get("history_id"):
            now_item["history_id"] = consumed.get("history_id")
        if consumed.get("_resolved_source_url") == url and consumed.get("_resolved_stream"):
            now_item["_resolved_source_url"] = consumed.get("_resolved_source_url")
            now_item["_resolved_stream"] = consumed.get("_resolved_stream")
            now_item["_resolved_audio"] = consumed.get("_resolved_audio") or ""
            now_item["_resolved_at"] = consumed.get("_resolved_at") or time.time()

    now_provider_low = str(now_item.get("provider") or "").strip().lower()
    if now_provider_low in ("jellyfin", "emby") or now_item.get("jellyfin_item_id"):
        if now_provider_low not in ("jellyfin", "emby"):
            now_item["provider"] = str(now_item.get("browse_server_type") or "jellyfin").strip().lower() or "jellyfin"
        if not now_item.get("jellyfin_item_id"):
            extracted_iid = str(jellyfin_receiver.extract_item_id_from_url(url) or "").strip()
            if extracted_iid:
                now_item["jellyfin_item_id"] = extracted_iid
        if not now_item.get("jellyfin_media_source_id"):
            extracted_msid = _extract_jellyfin_media_source_id_from_url(url)
            if extracted_msid:
                now_item["jellyfin_media_source_id"] = extracted_msid
        if not now_item.get("jellyfin_stream_mode"):
            now_item["jellyfin_stream_mode"] = "transcode" if ".m3u8" in url.lower() else "direct"
        try:
            from .integrations import jellyfin_service

            if (
                now_item.get("jellyfin_audio_stream_index") is None
                or str(now_item.get("jellyfin_audio_stream_index")).strip() == ""
            ):
                extracted_audio_idx = jellyfin_service.extract_audio_stream_index_from_url(url)
                if extracted_audio_idx:
                    now_item["jellyfin_audio_stream_index"] = extracted_audio_idx
            if (
                now_item.get("jellyfin_subtitle_stream_index") is None
                or str(now_item.get("jellyfin_subtitle_stream_index")).strip() == ""
            ):
                extracted_sub_idx = jellyfin_service.extract_subtitle_stream_index_from_url(url)
                if extracted_sub_idx:
                    now_item["jellyfin_subtitle_stream_index"] = extracted_sub_idx
        except Exception:
            pass

    if time_pos is not None:
        now_item["resume_pos"] = time_pos

    # Prepare outside the locks. Commit only against the same queue decision
    # and media. Pop last so a failed publication never requires reinsertion
    # over a newer Clear or queue edit.
    def publish():
        with state.QUEUE_LOCK, state.SESSION_LOCK:
            if (
                state.SESSION_STATE == "closed"
                or playback_service.session_identity(state.NOW_PLAYING) != previous
                or state.queue_revision() != revision
                or idx >= len(state.QUEUE) or state.QUEUE[idx] is not consumed
            ):
                raise HTTPException(409, "superseded")
            note_playback_started(0.0)
            if _accepts_kwarg(_add_history_entry, "persist"):
                _add_history_entry(now_item, persist=False)
            else:
                _add_history_entry(now_item)
            state.update_session(
                now_playing=now_item, session_state="playing", pause_reason=None, new_control=True,
                session_position=time_pos or 0.0, persist=False,
            )
            state.QUEUE.pop(idx)
            _reset_mpv_up_next_state()

    if not apply_playback_intent(intent, publish):
        return False
    try:
        state.persist_queue()
    except Exception as e:
        logger.warning("queue_persist_failed source=consume_up_next error=%s", e)
    update_history_progress(prev_now, completed=completed, force=True)
    state.persist_history()
    state.persist_session()
    _emit_jellyfin_stopped_from_now(prev_now)
    _emit_plex_timeline_from_now(prev_now, "stopped")
    if not playback_intent_current(intent):
        return True
    if _LAST_MPV_SUB_FORCED_OFF or _LAST_MPV_SUB_HIDDEN:
        _sync_mpv_language_preferences(provider=now_item["provider"], reset_when_unset=True)
    if str(now_item.get("provider") or "").strip().lower() in ("jellyfin", "emby") and now_item.get(
        "jellyfin_item_id"
    ):
        try:
            from .integrations import jellyfin_service

            jellyfin_service.apply_startup_stream_tracks(
                audio_stream_index=now_item.get("jellyfin_audio_stream_index"),
                subtitle_stream_index=now_item.get("jellyfin_subtitle_stream_index"),
                expected_item_id=str(now_item["jellyfin_item_id"]),
                playback_intent=intent,
            )
            jellyfin_service.emit_playback_start_hint()
        except Exception:
            pass
    if playback_intent_current(intent):
        _prime_mpv_up_next_from_queue(force=True)
    return True


def _providers_forced_to_resolve() -> set[str]:
    """Providers that should bypass mpv's yt-dlp hook and use server-side resolving."""
    raw = (os.getenv("RELAYTV_FORCE_RESOLVE_PROVIDERS") or "").strip().lower()
    if not raw:
        return set(media_identity.default_force_resolve_providers())
    return {p.strip() for p in raw.split(",") if p.strip()}


def _add_history_entry(now: dict, *, persist: bool = True) -> None:
    """Attach one durable history record to a playback instance."""
    history_id = str(now.get("history_id") or "").strip() or uuid.uuid4().hex
    now["history_id"] = history_id
    options = {} if persist else {"persist": False}
    # Resume paths retain the same history record instead of creating a duplicate.
    if state.history_contains(history_id):
        state.history_update(history_id, {"completed": False}, **options)
        return
    entry = {
        "history_id": history_id,
        "ts": int(time.time()),
        "mode": now.get("mode"),
        "url": now.get("url"),
        "title": now.get("title"),
        "provider": now.get("provider"),
        "resume_pos": max(0.0, float(now.get("resume_pos") or 0.0)),
    }
    for key in (
        "channel",
        "jellyfin_item_id",
        "jellyfin_media_source_id",
        "jellyfin_controlling_user_id",
        "plex_item_id",
        "plex_part_id",
        "plex_audio_id",
        "plex_subtitle_id",
        "plex_server_machine_id",
        "plex_stream_mode",
        "plex_container",
        "plex_video_codec",
        "plex_audio_codec",
        "type",
        "thumbnail",
        "thumbnail_local",
    ):
        if now.get(key):
            entry[key] = now[key]
    iptv_sid = str(now.get("iptv_source_id") or "").strip()
    iptv_cid = str(now.get("iptv_channel_id") or "").strip()
    is_iptv = (
        str(now.get("provider") or "").strip().lower() == "iptv"
        and bool(iptv_sid)
        and bool(iptv_cid)
    )
    is_plex = str(now.get("provider") or "").strip().lower() == "plex" and bool(
        now.get("plex_item_id")
    )
    if is_iptv:
        # Carry opaque catalog references so persistence redacts the credential
        # stream URL and history replay re-resolves the stream and headers.
        entry["iptv_source_id"] = iptv_sid
        entry["iptv_channel_id"] = iptv_cid
    elif is_plex:
        entry["url"] = media_identity.build_plex_sentinel_url()
        for key in ("year", "subtitle", "duration_sec", "plex_video_height"):
            if now.get(key):
                entry[key] = now[key]
    elif now.get("_resolved_source_url") == now.get("url") and now.get("_resolved_stream"):
        # Cache resolved streams only for ordinary URL providers.
        entry["_resolved_source_url"] = now.get("_resolved_source_url")
        entry["_resolved_stream"] = now.get("_resolved_stream")
        entry["_resolved_audio"] = now.get("_resolved_audio") or ""
        try:
            resolved_at = float(now.get("_resolved_at") or 0.0)
        except Exception:
            resolved_at = 0.0
        if resolved_at > 0.0:
            entry["_resolved_at"] = resolved_at
    state.history_add(entry, **options)


def prune_history_progress_tracking() -> None:
    """Drop throttle timestamps for history entries that no longer exist."""
    with state.HISTORY_LOCK:
        live = {
            str(e.get("history_id") or "").strip()
            for e in state.HISTORY
            if isinstance(e, dict)
        }
        for key in _HISTORY_PROGRESS_LAST_PERSIST.keys() - live:
            _HISTORY_PROGRESS_LAST_PERSIST.pop(key, None)


def update_history_progress(
    now: dict | None,
    *,
    position_sec: float | None = None,
    duration_sec: float | None = None,
    completed: bool | None = None,
    force: bool = False,
) -> None:
    """Persist the last resume position for the active playback history entry."""
    if not isinstance(now, dict):
        return
    history_id = str(now.get("history_id") or "").strip()
    if not history_id:
        return
    now_ts = time.monotonic()
    if not force and completed is None:
        with state.HISTORY_LOCK:
            last_saved = _HISTORY_PROGRESS_LAST_PERSIST.get(history_id, 0.0)
        if (now_ts - last_saved) < 5.0:
            return
    updates: dict[str, object] = {}
    if completed is True:
        updates["resume_pos"] = 0.0
        updates["completed"] = True
    elif completed is False:
        updates["completed"] = False
    else:
        raw_pos = position_sec if position_sec is not None else now.get("resume_pos")
        try:
            pos = float(raw_pos) if raw_pos is not None else None
            if pos is not None and pos >= 0:
                updates["resume_pos"] = pos
        except Exception:
            pass
    raw_duration = duration_sec if duration_sec is not None else now.get("duration_sec")
    try:
        duration = float(raw_duration) if raw_duration is not None else None
        if duration is not None and duration > 0:
            updates["duration_sec"] = duration
    except Exception:
        pass
    if updates and state.history_update(history_id, updates):
        # Persistence runs outside HISTORY_LOCK. A clear or eviction can
        # finish before the write returns, so check ownership once more.
        with state.HISTORY_LOCK:
            if not any(str(entry.get("history_id") or "").strip() == history_id for entry in state.HISTORY):
                return
            _HISTORY_PROGRESS_LAST_PERSIST[history_id] = now_ts
            limit = state.HISTORY_LIMIT
            prune = limit > 0 and len(_HISTORY_PROGRESS_LAST_PERSIST) > limit
        if prune:
            prune_history_progress_tracking()


def _effective_playback_position(
    now: dict | None,
    *,
    duration: float | None = None,
    runtime_pos: float | None = None,
) -> float | None:
    if not isinstance(now, dict):
        return None
    pos: float | None = None
    try:
        raw_resume = now.get("resume_pos")
        if raw_resume is not None:
            cand = float(raw_resume)
            if math.isfinite(cand) and cand >= 0.0:
                pos = cand
    except (TypeError, ValueError):
        pos = None
    if runtime_pos is not None and math.isfinite(runtime_pos) and runtime_pos >= 0.0:
        if pos is None or runtime_pos > pos:
            pos = float(runtime_pos)
    seek_baseline = active_playback_seek_baseline(now)
    if seek_baseline is not None:
        seek_pos, seek_at = seek_baseline
        try:
            started_at = float(now.get("started") or 0.0)
        except (TypeError, ValueError):
            started_at = 0.0
        if started_at <= 0.0 or seek_at >= started_at:
            projected = seek_pos + max(0.0, time.time() - seek_at)
            if duration is not None and math.isfinite(duration) and duration > 0.0:
                projected = min(projected, duration)
            if pos is None or projected > pos:
                pos = projected
    return pos


def _history_item_completed(now: dict | None) -> bool:
    """Return true only when playback reached the actual end of a finite item."""
    if not isinstance(now, dict):
        return False
    try:
        duration = float(now.get("duration_sec"))
    except Exception:
        return False
    if not math.isfinite(duration) or duration <= 0:
        return False
    position = _effective_playback_position(now, duration=duration)
    if position is None or position < 0:
        return False
    return position >= (duration * 0.98) or (duration - position) <= 10.0


# Serialize local seek writes and their baseline updates, never the slow
# position sample or a Plex restart. The baseline lock stays IPC-free.
_SEEK_COMMAND_LOCK = threading.Lock()
_SEEK_COMMAND_REVISION = 0


@contextmanager
def seek_command(expected_revision: int | None = None):
    """An older TV key must yield to a pending or completed HTTP seek."""
    global _SEEK_COMMAND_REVISION
    if not _SEEK_COMMAND_LOCK.acquire(blocking=expected_revision is None):
        yield False
        return
    current = expected_revision is None or expected_revision == _SEEK_COMMAND_REVISION
    try:
        yield current
    finally:
        # A timed-out command may still have taken effect.
        if current:
            _SEEK_COMMAND_REVISION += 1
        _SEEK_COMMAND_LOCK.release()


_PLAYBACK_SEEK_LOCK = threading.Lock()
_PLAYBACK_SEEK_STATE: dict[str, object] = {
    "identity": None,
    "pos": None,
    "at": 0.0,
}
_PLAYBACK_EOF_STATE: dict[str, object] = {
    "identity": None,
    "eof_reached": False,
    "explicitly_ended": False,
}
_LIVE_STREAM_COMPLETED_STALL: dict[str, object] = {
    "identity": None,
    "pos": None,
}


def _playback_seek_identity(now: dict | None) -> tuple[object, ...] | None:
    if not isinstance(now, dict):
        return None
    hid = str(now.get("history_id") or "").strip()
    url = str(now.get("url") or now.get("stream") or "").strip()
    started = now.get("started")
    if not (hid or url or started is not None):
        return None
    return (hid, started, url)


def _reset_playback_seek_state() -> None:
    with _PLAYBACK_SEEK_LOCK:
        _PLAYBACK_SEEK_STATE.update({"identity": None, "pos": None, "at": 0.0})
        _PLAYBACK_EOF_STATE.update(
            {"identity": None, "eof_reached": False, "explicitly_ended": False}
        )
        _LIVE_STREAM_COMPLETED_STALL.update({"identity": None, "pos": None})


def _record_playback_eof_observation(
    now: dict | None,
    *,
    eof_reached: bool = False,
    explicitly_ended: bool = False,
) -> None:
    if not (eof_reached or explicitly_ended):
        return
    identity = _playback_seek_identity(now)
    if identity is None:
        return
    with _PLAYBACK_SEEK_LOCK:
        if _PLAYBACK_EOF_STATE.get("identity") == identity:
            _PLAYBACK_EOF_STATE["eof_reached"] = bool(
                _PLAYBACK_EOF_STATE.get("eof_reached") or eof_reached
            )
            _PLAYBACK_EOF_STATE["explicitly_ended"] = bool(
                _PLAYBACK_EOF_STATE.get("explicitly_ended") or explicitly_ended
            )
        else:
            _PLAYBACK_EOF_STATE.update(
                {
                    "identity": identity,
                    "eof_reached": bool(eof_reached),
                    "explicitly_ended": bool(explicitly_ended),
                }
            )


def _observed_playback_eof_flags(now: dict | None) -> tuple[bool, bool]:
    identity = _playback_seek_identity(now)
    if identity is None:
        return False, False
    with _PLAYBACK_SEEK_LOCK:
        if _PLAYBACK_EOF_STATE.get("identity") != identity:
            return False, False
        return (
            bool(_PLAYBACK_EOF_STATE.get("eof_reached")),
            bool(_PLAYBACK_EOF_STATE.get("explicitly_ended")),
        )


def _record_live_stream_completed_stall(now: dict | None, pos_sample: float) -> None:
    identity = _playback_seek_identity(now)
    if identity is None or not math.isfinite(pos_sample) or pos_sample < 0.0:
        return
    with _PLAYBACK_SEEK_LOCK:
        _LIVE_STREAM_COMPLETED_STALL.update({"identity": identity, "pos": float(pos_sample)})


def _recorded_live_stall_position(now: dict | None) -> float | None:
    identity = _playback_seek_identity(now)
    if identity is None:
        return None
    with _PLAYBACK_SEEK_LOCK:
        if _LIVE_STREAM_COMPLETED_STALL.get("identity") != identity:
            return None
        raw_pos = _LIVE_STREAM_COMPLETED_STALL.get("pos")
    try:
        pos = float(raw_pos) if raw_pos is not None else None
    except (TypeError, ValueError):
        return None
    if pos is None or not math.isfinite(pos) or pos < 0.0:
        return None
    return pos


def note_playback_seek(target_sec: float | None) -> None:
    """Record an explicit user seek baseline without mutating NOW_PLAYING in-place."""
    if target_sec is None:
        return
    try:
        pos = float(target_sec)
    except (TypeError, ValueError):
        return
    if not math.isfinite(pos) or pos < 0.0:
        return
    with state.SESSION_LOCK:
        now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
        identity = _playback_seek_identity(now)
    if identity is None:
        return
    with _PLAYBACK_SEEK_LOCK:
        _PLAYBACK_SEEK_STATE.update(
            {
                "identity": identity,
                "pos": pos,
                "at": time.time(),
            }
        )


def active_playback_seek_baseline(now: dict | None = None) -> tuple[float, float] | None:
    """Return (seek_pos, seek_at) when an explicit seek applies to ``now``."""
    target_now = (
        now
        if isinstance(now, dict)
        else (state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None)
    )
    identity = _playback_seek_identity(target_now)
    if identity is None:
        return None
    with _PLAYBACK_SEEK_LOCK:
        state_identity = _PLAYBACK_SEEK_STATE.get("identity")
        raw_pos = _PLAYBACK_SEEK_STATE.get("pos")
        raw_at = _PLAYBACK_SEEK_STATE.get("at")
    if state_identity != identity:
        return None
    try:
        seek_pos = float(raw_pos) if raw_pos is not None else None
        seek_at = float(raw_at) if raw_at is not None else None
    except (TypeError, ValueError):
        return None
    if (
        seek_pos is None
        or seek_at is None
        or not math.isfinite(seek_pos)
        or not math.isfinite(seek_at)
        or seek_pos < 0.0
    ):
        return None
    return seek_pos, seek_at


def _item_is_completable_live_stream(now: dict | None) -> bool:
    """Return true for active non-IPTV/non-RTSP live broadcasts (excluding archived VODs)."""
    return media_identity.classify_item_live_semantics(now).is_completable_broadcast


def _unbounded_stream_completion_plausible(now: dict | None) -> bool:
    """Return true when a live broadcast or progressive post-live relay ended naturally."""
    if not isinstance(now, dict):
        return False
    try:
        started_at = float(now.get("started"))
    except Exception:
        started_at = 0.0
    elapsed = max(0.0, time.time() - started_at) if started_at > 0.0 else None
    try:
        raw_pos = now.get("resume_pos")
        pos = float(raw_pos) if raw_pos is not None else None
    except Exception:
        pos = None
    if pos is not None and not math.isfinite(pos):
        pos = None
    if pos is None:
        pos = _recorded_live_stall_position(now)
    if pos is None or pos < 0.0:
        return False
    if _item_is_completable_live_stream(now):
        return True

    try:
        raw_duration = now.get("duration_sec")
        duration = float(raw_duration) if raw_duration is not None else None
    except Exception:
        duration = None
    if duration is not None and math.isfinite(duration) and duration > 0.0:
        return False
    if elapsed is not None and elapsed < 2.0:
        return False
    live_status = str(now.get("live_status") or "").strip().lower()
    is_post_live_relay = bool(_relay_token_from_url(str(now.get("stream") or ""))) or (
        live_status == "post_live"
    )
    if not is_post_live_relay:
        return False
    try:
        started_pos = max(0.0, float(now.get("_playback_started_pos") or 0.0))
    except Exception:
        started_pos = 0.0
    return (pos - started_pos) >= 2.0


def _durationless_or_short_completion_plausible(
    now: dict | None,
    *,
    duration: float | None,
    pos: float | None,
    started_at: float,
    started_pos: float,
    eof_reached: bool = False,
    explicitly_ended: bool = False,
) -> bool:
    if not isinstance(now, dict):
        return False
    if _item_looks_like_live_stream(now):
        return False
    live_status = str(now.get("live_status") or "").strip().lower()
    if live_status in {"is_live", "live", "is_upcoming"}:
        return False
    obs_eof, obs_ended = _observed_playback_eof_flags(now)
    eof = bool(eof_reached or obs_eof)
    ended = bool(explicitly_ended or obs_ended)

    is_plex_conversion = (
        str(now.get("provider") or "").strip().lower() == "plex"
        and str(now.get("plex_stream_mode") or "").strip().lower() in {"remux", "transcode"}
    )
    elapsed = max(0.0, time.time() - started_at) if started_at > 0.0 else None

    if duration is None:
        if is_plex_conversion and not eof:
            return False
        if pos is not None and (pos - started_pos) >= 2.0:
            return elapsed is None or elapsed >= 2.0
        if eof:
            return (pos is not None and pos > 0.0) or (elapsed is not None and elapsed >= 0.2)
        return False

    if 0.0 < duration <= 2.5 and (eof or ended):
        expected_runtime = max(0.0, duration - started_pos)
        if expected_runtime <= 0.0:
            return True
        if elapsed is None:
            return bool(eof)
        required = min(expected_runtime * 0.75, max(0.15, expected_runtime - 0.25))
        return elapsed >= required
    return False


def _natural_end_item_completed(now: dict | None) -> bool:
    """Return true when a naturally ended item should be marked completed in history."""
    if _history_item_completed(now) or _unbounded_stream_completion_plausible(now):
        return True
    if not isinstance(now, dict):
        return False
    try:
        raw_dur = now.get("duration_sec")
        dur = float(raw_dur) if raw_dur is not None else None
    except Exception:
        dur = None
    if dur is not None and (not math.isfinite(dur) or dur <= 0.0):
        dur = None
    try:
        started_at = float(now.get("started") or 0.0)
    except Exception:
        started_at = 0.0
    try:
        started_pos = max(0.0, float(now.get("_playback_started_pos") or 0.0))
    except Exception:
        started_pos = 0.0
    pos = _effective_playback_position(now, duration=dur)
    return _durationless_or_short_completion_plausible(
        now,
        duration=dur,
        pos=pos,
        started_at=started_at,
        started_pos=started_pos,
    )


def _runtime_gap_completion_plausible(
    now: dict | None,
    *,
    eof_reached: bool = False,
    explicitly_ended: bool = False,
    runtime_pos: float | None = None,
    runtime_duration: float | None = None,
) -> bool:
    """Return true when a dead runtime plausibly represents natural completion."""
    if _unbounded_stream_completion_plausible(now):
        return True
    if not isinstance(now, dict):
        return False
    try:
        raw_duration = now.get("duration_sec")
        duration = float(raw_duration) if raw_duration is not None else None
    except Exception:
        duration = None
    if duration is not None and (not math.isfinite(duration) or duration <= 0.0):
        duration = None
    if (
        duration is None
        and runtime_duration is not None
        and math.isfinite(runtime_duration)
        and runtime_duration > 0.0
    ):
        duration = float(runtime_duration)
    try:
        started_at = float(now.get("started") or 0.0)
    except Exception:
        started_at = 0.0
    try:
        started_pos = max(0.0, float(now.get("_playback_started_pos") or 0.0))
    except Exception:
        started_pos = 0.0

    pos = _effective_playback_position(now, duration=duration, runtime_pos=runtime_pos)

    if duration is None:
        return _durationless_or_short_completion_plausible(
            now,
            duration=None,
            pos=pos,
            started_at=started_at,
            started_pos=started_pos,
            eof_reached=eof_reached,
            explicitly_ended=explicitly_ended,
        )

    completed_by_pos = (
        pos is not None
        and pos >= 0.0
        and (pos >= (duration * 0.98) or (duration - pos) <= 10.0)
    )
    if not completed_by_pos:
        return _durationless_or_short_completion_plausible(
            now,
            duration=duration,
            pos=pos,
            started_at=started_at,
            started_pos=started_pos,
            eof_reached=eof_reached,
            explicitly_ended=explicitly_ended,
        )

    if started_at <= 0.0:
        return True
    baseline_at = started_at
    baseline_pos = started_pos
    seek_baseline = active_playback_seek_baseline(now)
    if seek_baseline is not None:
        seek_pos, seek_at = seek_baseline
        if seek_at >= started_at:
            baseline_pos = seek_pos
            baseline_at = seek_at
    expected_runtime = max(0.0, duration - baseline_pos)
    if expected_runtime <= 0.0:
        return True
    elapsed = max(0.0, time.time() - baseline_at)
    required_elapsed = min(max(0.0, expected_runtime - 10.0), expected_runtime * 0.75)
    return elapsed >= required_elapsed


_PLAY_ITEM_LOCAL = threading.local()


def clear_last_play_superseded() -> None:
    """Reset the current thread's superseded-play marker before a new attempt."""
    _PLAY_ITEM_LOCAL.superseded = False
    _PLAY_ITEM_LOCAL.published = False


def last_play_published() -> bool:
    """A play can publish successfully and still lose ownership before returning."""
    return bool(getattr(_PLAY_ITEM_LOCAL, "published", False))


def last_play_superseded() -> bool:
    """Return True when the current thread's most recent play_item call was superseded."""
    return bool(getattr(_PLAY_ITEM_LOCAL, "superseded", False))


def play_item(
    item_or_text,
    use_resolver: bool,
    cec: bool | None,
    clear_queue: bool,
    mode: str,
    start_pos: float | None = None,
    *,
    raise_on_superseded: bool = False,
    playback_intent: int | None = None,
    video_mode: str | None = None,
    pause: bool | None = False,
):
    """Play a queue item dict or a raw shared URL/text.

    Public CEC booleans request takeover (True) or follow automatic policy
    (False). Internal reloads use None to leave TV power and input alone.
    """
    # Claim before any resolving, IPTV lookup, relay preparation, or
    # availability wait, so this play both supersedes older ones and can be
    # superseded itself. Any non-startup play also cancels pending startup
    # session restore so a deferred restore never replays the new item.
    if mode != "startup_resume":
        global _SESSION_RESTORE_ATTEMPTED, _SESSION_RESTORE_JF_AUTH_WAIT_STARTED
        _SESSION_RESTORE_ATTEMPTED = True
        _SESSION_RESTORE_JF_AUTH_WAIT_STARTED = None
    clear_last_play_superseded()
    intent = claim_playback_intent() if playback_intent is None else playback_intent
    target_url = _canonical_play_target_url(item_or_text)
    with _INTENT_LOCK:
        _PLAYBACK_ACTIVE_INTENTS.add(intent)
        if target_url:
            _ACTIVE_PLAY_TARGET_URLS[intent] = target_url
    try:
        if (
            isinstance(item_or_text, dict)
            and str(item_or_text.get("provider") or "").strip().lower() == "plex"
            and bool(str(item_or_text.get("plex_item_id") or "").strip())
        ):
            from .integrations import plex_auth

            with plex_auth.PLEX_LIFECYCLE_LOCK:
                return _play_item_owned(
                    item_or_text,
                    intent,
                    use_resolver=use_resolver,
                    cec=cec,
                    clear_queue=clear_queue,
                    mode=mode,
                    start_pos=start_pos,
                    video_mode=video_mode,
                    pause=pause,
                )
        return _play_item_owned(
            item_or_text,
            intent,
            use_resolver=use_resolver,
            cec=cec,
            clear_queue=clear_queue,
            mode=mode,
            start_pos=start_pos,
            video_mode=video_mode,
            pause=pause,
        )
    except _PlaybackSuperseded as exc:
        # A newer Play, or a Stop/Close, took over while this one was still
        # resolving. Report whatever actually owns playback now rather than
        # this call's stale intention.
        _PLAY_ITEM_LOCAL.superseded = True
        logger.info("play_item_superseded stage=%s intent=%d mode=%s", exc, intent, mode)
        if raise_on_superseded:
            raise
        current = state.NOW_PLAYING
        return current if isinstance(current, dict) else {}
    except Exception:
        # If this play superseded an earlier play that had already loaded media
        # into mpv (so its load was never published) and this play itself failed
        # before publishing, tear down the uncommitted runtime so audio/video is
        # never orphaned on screen without a NOW_PLAYING owner.
        global _PLAYBACK_LOAD_STARTED_INTENT, _PLAYBACK_INFLIGHT_LOAD_INTENT, _PLAYBACK_PUBLISHED_INTENT
        try:
            with MPV_LOCK:
                with _INTENT_LOCK:
                    still_current = intent == _PLAYBACK_INTENT
                    uncommitted_load = (
                        _PLAYBACK_LOAD_STARTED_INTENT is not None
                        and _PLAYBACK_LOAD_STARTED_INTENT != _PLAYBACK_PUBLISHED_INTENT
                    )
                    if still_current:
                        _rearm_retained_playback_start(intent)
                if still_current and (uncommitted_load or state.NOW_PLAYING is None):
                    if uncommitted_load or is_playing():
                        stop_mpv(restart_splash=True)
                    with _INTENT_LOCK:
                        if intent == _PLAYBACK_INTENT:
                            _PLAYBACK_LOAD_STARTED_INTENT = None
                            _PLAYBACK_INFLIGHT_LOAD_INTENT = 0
                            _PLAYBACK_PUBLISHED_INTENT = None
                    if uncommitted_load and state.NOW_PLAYING is not None:
                        state.update_session(
                            now_playing=None,
                            session_state="idle",
                            pause_reason=None,
                            session_position=None,
                        )
        except Exception:
            pass
        raise
    finally:
        with _INTENT_LOCK:
            _PLAYBACK_ACTIVE_INTENTS.discard(intent)
            _ACTIVE_PLAY_TARGET_URLS.pop(intent, None)


def _play_item_owned(
    item_or_text,
    intent: int,
    *,
    use_resolver: bool,
    cec: bool | None,
    clear_queue: bool,
    mode: str,
    start_pos: float | None = None,
    video_mode: str | None = None,
    pause: bool | None = False,
):
    """play_item's body, guarded by ``intent`` at every irreversible effect."""

    def _cleanup_superseded_streams(
        *,
        relay_stream: str = "",
        plex_stream: str = "",
    ) -> None:
        if relay_stream:
            # Retired work releases what it prepared: a relay left running
            # would keep a yt-dlp and an ffmpeg alive against a play nobody
            # is waiting for.
            token = _relay_token_from_url(relay_stream)
            if token:
                try:
                    postlive_relay.close_session(token, reason="playback superseded")
                except Exception:
                    pass
        if plex_stream:
            try:
                from .integrations import plex_service

                plex_service.stop_transcode_stream(plex_stream)
            except Exception:
                pass

    def _require_owned(
        stage: str,
        *,
        relay_stream: str = "",
        plex_stream: str = "",
    ) -> None:
        if playback_intent_current(intent):
            return
        _cleanup_superseded_streams(
            relay_stream=relay_stream,
            plex_stream=plex_stream,
        )
        raise _PlaybackSuperseded(stage)

    def _run_owned(
        stage: str,
        effect,
        *,
        relay_stream: str = "",
        plex_stream: str = "",
    ):
        """Run a short irreversible effect atomically with intent ownership.

        A plain check immediately before clearing the queue still leaves a
        check/act window in which a newer Play can claim the generation. Keep
        only the short mutation itself under the intent lock; resolution and
        availability waits remain fully concurrent.
        """
        with _INTENT_LOCK:
            owned = intent == _PLAYBACK_INTENT
            if owned:
                return effect()
        _cleanup_superseded_streams(
            relay_stream=relay_stream,
            plex_stream=plex_stream,
        )
        raise _PlaybackSuperseded(stage)

    _require_owned("pre_history_update")
    _outgoing_now: dict[str, Any] | None = None
    _mark_playback_transition()
    if isinstance(item_or_text, dict):
        item = dict(item_or_text)
    else:
        try:
            with resolve_cancel_scope(lambda: not playback_intent_current(intent)):
                item = make_item(str(item_or_text), lightweight=False)
        except ResolverCancelledError:
            _require_owned("item_prepare")
            with resolve_cancel_scope(lambda: not playback_intent_current(intent)):
                item = make_item(str(item_or_text), lightweight=False)

    prepared_relay = item.pop("_prepared_post_live_relay", None)
    prepared_relay_stream = ""
    if isinstance(prepared_relay, dict):
        prepared_relay_stream = str(prepared_relay.get("stream") or "").strip()

    if str(item.get("provider") or "").strip().lower() == "iptv" and item.get("iptv_source_id"):
        from .integrations import iptv_service

        item = iptv_service.resolve_queue_item(item)

    if str(item.get("provider") or "").strip().lower() == "plex" and item.get("plex_item_id"):
        from .integrations import plex_service

        item = plex_service.catalog_service.resolve_playback_item(
            item,
            start_pos=start_pos,
        )

    from . import media_identity

    if media_identity.is_sentinel_media_url(item.get("url")) == "jellyfin":
        _parsed_sentinel = media_identity.parse_jellyfin_sentinel_url(item.get("url")) or {}
        _jf_server_id = str(
            item.get("browse_server_id") or _parsed_sentinel.get("server_id") or ""
        ).strip()
        if _jf_server_id.lower() == "external":
            item.pop("_jellyfin_deferred_resolve", None)
        elif _jf_server_id and _jf_server_id.lower() not in {"jf_primary", "jellyfin_primary"}:
            from .integrations import browse_service

            item = browse_service.resolve_playback_item(item, start_pos=start_pos)
            item.pop("_jellyfin_deferred_resolve", None)
        else:
            from .integrations import jellyfin_service

            item = jellyfin_service.resolve_playback_item(item, start_pos=start_pos)
            item.pop("_jellyfin_deferred_resolve", None)
    else:
        item.pop("_jellyfin_deferred_resolve", None)

    # make_item and catalog resolution may block. Nothing below may touch
    # device or queue state until the result is known to belong to the
    # still-current Play.
    prepared_plex_stream = (
        str(item.get("url") or "")
        if str(item.get("provider") or "").strip().lower() == "plex"
        else ""
    )
    _require_owned(
        "post_item_prepare",
        relay_stream=prepared_relay_stream,
        plex_stream=prepared_plex_stream,
    )
    raw = validate_user_url(item["url"])
    item["url"] = raw
    provider = str(item.get("provider") or provider_from_url(raw) or "").strip().lower()
    title = (
        item.get("title")
        or (_fallback_item_title(raw, "rtsp") if provider == "rtsp" else public_media.sanitize_public_url(raw))
        or raw
    )
    http_headers = _item_http_headers(item)
    play_t0 = time.monotonic()
    debug_log(
        "player", f"play_item start mode={mode} provider={provider} use_resolver={use_resolver}"
    )
    if provider == "iptv":
        debug_log(
            "player",
            f"iptv_catalog_ref={item.get('iptv_source_id')!r}/{item.get('iptv_channel_id')!r}",
        )
    else:
        safe_raw = public_media.sanitize_public_url(raw) or "<media-url>"
        debug_log("player", f"raw_url={safe_raw!r}")
    maybe_take_over_tv(cec, intent=intent)
    _require_owned(
        "post_cec_takeover",
        relay_stream=prepared_relay_stream,
        plex_stream=prepared_plex_stream,
    )

    if clear_queue:

        def _clear_queue() -> None:
            from . import playback_service

            with playback_service.queue_commit():
                state.QUEUE.clear()

        _run_owned(
            "pre_queue_clear",
            _clear_queue,
            relay_stream=prepared_relay_stream,
            plex_stream=prepared_plex_stream,
        )
        state.persist_queue()

    stream, audio = (raw, None)
    prefer_mpv_ytdl = _env_bool("RELAYTV_MPV_YTDL", True)
    provider = str(provider or "").strip().lower()
    plex_playback = provider == "plex"
    trusted_local_stream = ""
    if provider == "upload" and isinstance(item, dict):
        local_candidate = str(item.get("_local_stream_path") or "").strip()
        if local_candidate and os.path.exists(local_candidate):
            trusted_local_stream = local_candidate
    # Resolver-only providers must preflight live pages too. The resolver is
    # where provider transport fallbacks are selected; a live result returns
    # the page URL with those winning options preserved for mpv's yt-dlp hook.
    force_resolve_provider = provider in _providers_forced_to_resolve()
    prefetched = _fresh_prefetched_stream(item)
    should_resolve = (
        use_resolver
        and provider != "rtsp"
        and (not trusted_local_stream)
        and (
            not prefer_mpv_ytdl
            or is_youtube_url(raw)
            or force_resolve_provider
            or prefetched is not None
        )
    )
    ytdl_format_override = None
    ytdl_raw_options_override = None
    relay_playback = False
    transient_handoff = item.pop("_transient_mpv_ytdl_handoff", None)
    if isinstance(transient_handoff, dict):
        ytdl_format_override = str(transient_handoff.get("format") or "").strip()
        ytdl_raw_options_override = str(transient_handoff.get("raw_options") or "").strip()
    if force_resolve_provider:
        debug_log("player", f"forcing resolver for provider={provider}")
    if trusted_local_stream:
        stream = trusted_local_stream
    elif should_resolve:
        _mark_playback_transition(window_sec=_resolver_playback_transition_window_sec())
        # A previous x86_64 workaround stopped the idle Qt shell before long
        # YouTube resolves. That avoided one historical NUC crash, but it also
        # caused visible black-screen/desktop bounce from idle on /smart and
        # /play_now because the display left idle before playback was ready.
        # Keep this behavior as an explicit opt-in only.
        if (
            _qt_shell_resolve_prestop_enabled()
            and prefetched is None
            and provider == "youtube"
            and _qt_shell_backend_enabled()
            and (not _qt_runtime_uses_external_mpv())
            and (os.getenv("RELAYTV_QT_SHELL_MODULE") or "relaytv_app.qt_shell_app").strip()
            == "relaytv_app.qt_shell_app"
            and _qt_shell_running()
        ):
            try:
                runtime_profile = dict(video_profile.get_profile() or {})
            except Exception:
                runtime_profile = {}
            decode_profile = str(runtime_profile.get("decode_profile") or "").strip().lower()
            host_arch = (platform.machine() or "").strip().lower()
            sess = str(getattr(state, "SESSION_STATE", "") or "").strip().lower()
            has_now = isinstance(getattr(state, "NOW_PLAYING", None), dict)
            if (
                host_arch in ("x86_64", "amd64")
                and decode_profile != "arm_safe"
                and (not has_now)
                and sess in ("", "idle", "closed")
            ):
                _stop_qt_shell()
        if prepared_relay_stream:
            # restart_current spawned the relay session before stopping
            # playback (so a spawn failure keeps the old stream running);
            # consume it instead of re-resolving and re-spawning.
            _clear_prefetched_stream(item)
            stream, audio = prepared_relay_stream, None
            ytdl_format_override = None
            ytdl_raw_options_override = None
            start_pos = None
            relay_playback = True
            debug_log("player", "using preflighted post-live relay session")
        elif prefetched is not None:
            stream, audio = prefetched
            debug_log("player", "using prefetched resolved stream")
        elif isinstance(transient_handoff, dict):
            stream, audio = raw, None
            debug_log("player", "using preflighted mpv yt-dlp handoff")
        else:
            t_resolve = time.monotonic()
            try:
                with resolve_cancel_scope(lambda: not playback_intent_current(intent)):
                    result = resolve_streams(raw)
            except ResolverCancelledError:
                _require_owned("resolve_streams", plex_stream=prepared_plex_stream)
                with resolve_cancel_scope(lambda: not playback_intent_current(intent)):
                    result = resolve_streams(raw)
            except YouTubePostLiveProcessingError:
                _clear_prefetched_stream(item)
                _notify_post_live_processing(item)
                raise
            if str(getattr(result, "live_status", "") or "").strip().lower() == "post_live":
                # post_live resolves, but while YouTube processes the replay
                # it serves only the live-edge fragment feed (no manifest, no
                # fragment durations for mpv's hook), so mpv alone would start
                # seconds from the end and die (verified on-device). Relay
                # through yt-dlp+ffmpeg instead; skip only if the relay is
                # disabled or fails to start.
                _clear_prefetched_stream(item)
                relay_stream = _post_live_relay_source(item, result)
                if relay_stream is None:
                    _notify_post_live_processing(item)
                    raise YouTubePostLiveProcessingError(str(title or raw))
                # The relay serves ordinary progressive matroska on loopback:
                # no separate audio (ffmpeg muxed it), no ytdl overrides, and
                # no resume position — the stream is not seekable.
                stream, audio = relay_stream, None
                ytdl_format_override = None
                ytdl_raw_options_override = None
                start_pos = None
                relay_playback = True
            else:
                stream, audio, ytdl_format_override, ytdl_raw_options_override = (
                    _resolved_playback_source(item, raw, result)
                )
            debug_log(
                "player",
                f"resolve_streams finished in {int((time.monotonic() - t_resolve) * 1000)}ms",
            )

    if provider == "iptv":
        debug_log("player", "resolved_stream=<iptv-stream> audio=<redacted>")
    else:
        safe_stream = public_media.sanitize_public_url(stream) or ("<media-url>" if stream else "")
        safe_audio = (
            (public_media.sanitize_public_url(audio) or "<media-url>") if audio else None
        )
        debug_log("player", f"resolved_stream={safe_stream!r} audio={safe_audio!r}")

    if not media_identity.provider_allows_start_pos(provider):
        start_pos = None
    resume_start_pos = (
        None
        if not media_identity.provider_allows_start_pos(provider)
        else _normalize_start_pos(start_pos)
    )
    player_start_pos = resume_start_pos
    if plex_playback and str(item.get("plex_stream_mode") or "").strip().lower() in {
        "remux",
        "transcode",
    }:
        # PMS already applies the requested offset when it creates a
        # conversion stream. That stream starts its own media clock at zero,
        # so asking mpv to seek the same offset again is both redundant and
        # unreliable. Public position reads project this zero-based clock back
        # onto the item's absolute timeline.
        player_start_pos = None
    ytdl_handoff_kwargs = (
        {
            "ytdl_format_override": ytdl_format_override,
            "ytdl_raw_options_override": ytdl_raw_options_override,
        }
        if ytdl_format_override is not None or ytdl_raw_options_override is not None
        else {}
    )
    http_header_kwargs = {"http_headers": http_headers} if http_headers else {}
    # Resolution is done. Everything past this point changes what the TV is
    # doing, so nothing proceeds unless this play still owns the intent.
    _require_owned(
        "post_resolve",
        relay_stream=stream if relay_playback else "",
        plex_stream=stream if plex_playback else "",
    )
    _wait_for_resolved_media_availability(item)
    _require_owned(
        "post_availability_wait",
        relay_stream=stream if relay_playback else "",
        plex_stream=stream if plex_playback else "",
    )

    @contextmanager
    def _load_lock():
        # Ownership checks must run under MPV_LOCK. Releasing a retired
        # relay or transcode can wait on the network, so unwind first.
        try:
            with MPV_LOCK:
                yield
        except (_PlaybackSuperseded, _PlaybackPreflightError):
            _cleanup_superseded_streams(
                relay_stream=stream if relay_playback else "",
                plex_stream=stream if plex_playback else "",
            )
            raise

    global _PENDING_LOAD_PROVIDER
    try:
        with _load_lock():
            # Rechecked under the lock: a Stop can land between the wait above and
            # acquiring it, and loading media is the point of no return.
            _require_owned("pre_load")
            drm_qt = _drm_qt_enabled()
            if drm_qt:
                # A rejected connector must leave the published stream intact.
                # Claim a media load only once its display owner is ready.
                _ensure_drm_qt_playback_shell()
            _outgoing_now = (
                dict(state.NOW_PLAYING) if isinstance(state.NOW_PLAYING, dict) else None
            )
            # Drain the previous timeline before opening the new Plex stream.
            # A slow connector check may have lost ownership in the meantime.
            if plex_playback:
                _require_owned("pre_load")
                from .integrations import plex_service as _plex_svc

                plex_teardown_drained = True
                if isinstance(_outgoing_now, dict) and _outgoing_now.get("plex_item_id"):
                    if _accepts_kwarg(_emit_plex_timeline_from_now, "sync"):
                        try:
                            _emit_plex_timeline_from_now(_outgoing_now, "stopped", sync=True)
                        except _plex_svc.PlexTimelineDrainTimeout:
                            plex_teardown_drained = False
                    else:
                        _emit_plex_timeline_from_now(_outgoing_now, "stopped")
                if plex_teardown_drained:
                    try:
                        if _plex_svc.flush_pending_timelines() is False:
                            plex_teardown_drained = False
                    except Exception:
                        pass
                if not plex_teardown_drained:
                    raise _PlaybackPreflightError(
                        status_code=503,
                        detail="Previous Plex playback stop is still in flight; retry shortly",
                    )
            # Claim the actual load only after preflight succeeds. On timeout or
            # supersession mpv still owns the previously published session.
            if not _begin_playback_load(intent):
                _require_owned("pre_load")
            note_playback_started(start_pos)
            t_mpv = time.monotonic()
            # Resolver work can outlast the initial transition window. Refresh it
            # immediately before the playback handoff so background idle workers do
            # not collapse the session while the reused runtime is loading media.
            _mark_playback_transition()
            if _qt_shell_backend_enabled():
                try:
                    from . import x11_overlay

                    x11_overlay.stop_overlay()
                except Exception:
                    pass
            _PENDING_LOAD_PROVIDER = provider
            video_mode_kwargs = {"video_mode": video_mode} if video_mode else {}
            load_accepts_pause = _accepts_kwarg(_load_stream_in_existing_mpv, "pause")
            pause_load_kwargs = (
                {"pause": pause} if (pause is not False and load_accepts_pause) else {}
            )
            try:
                reused_runtime = (
                    False
                    if video_mode and not drm_qt
                    else _load_stream_in_existing_mpv(
                        stream,
                        audio_url=audio,
                        start_pos=player_start_pos,
                        **http_header_kwargs,
                        **ytdl_handoff_kwargs,
                        **pause_load_kwargs,
                    )
                )
                if drm_qt and not reused_runtime:
                    raise HTTPException(status_code=503, detail="EGLFS shell failed to load stream")
                if (not reused_runtime) and (not video_mode) and _qt_shell_backend_enabled():
                    # ARM hosts can expose a brief control-gap at EOF; retry a couple
                    # of times before escalating to full player restart.
                    try:
                        retries = int(os.getenv("RELAYTV_SEAMLESS_REPLACE_RETRIES", "2"))
                    except Exception:
                        retries = 2
                    retries = max(0, min(6, retries))
                    try:
                        delay_sec = float(
                            os.getenv("RELAYTV_SEAMLESS_REPLACE_RETRY_DELAY_SEC", "0.12")
                        )
                    except Exception:
                        delay_sec = 0.12
                    delay_sec = max(0.01, min(1.0, delay_sec))
                    for _ in range(retries):
                        time.sleep(delay_sec)
                        _require_owned("retry_load")
                        reused_runtime = _load_stream_in_existing_mpv(
                            stream,
                            audio_url=audio,
                            start_pos=player_start_pos,
                            **http_header_kwargs,
                            **ytdl_handoff_kwargs,
                            **pause_load_kwargs,
                        )
                        if reused_runtime:
                            break
                if reused_runtime:
                    # Keep auto-idle/orphan watchdogs suppressed while the reused shell
                    # transitions from idle surface to the newly loaded stream.
                    _mark_playback_transition()
                if not reused_runtime:
                    _require_owned("cold_start")
                    start_mpv(
                        stream,
                        audio_url=audio,
                        start_pos=player_start_pos,
                        **http_header_kwargs,
                        **ytdl_handoff_kwargs,
                        **video_mode_kwargs,
                    )
            finally:
                _PENDING_LOAD_PROVIDER = None
            debug_log(
                "player",
                f"{'seamless_replace' if reused_runtime else 'start_mpv'} finished in "
                f"{int((time.monotonic() - t_mpv) * 1000)}ms",
            )

        _require_owned(
            "post_load",
            relay_stream=stream if relay_playback else "",
            plex_stream=stream if plex_playback else "",
        )
        update_history_progress(_outgoing_now, force=True)

        if relay_playback:
            # Once the relay's mux finalizes the spool file, swap mpv onto the
            # local file for a real timeline (seeking, known duration).
            _arm_post_live_relay_upgrade(stream)

        if pause is not None and (
            (reused_runtime and not load_accepts_pause)
            or ((not reused_runtime) and (pause is True or resume_start_pos is not None))
        ):
            try:
                mpv_set("pause", pause)
            except Exception:
                pass

        raw_item_duration = item.get("duration_sec")
        if raw_item_duration is None:
            raw_item_duration = item.get("duration")
        try:
            item_duration_sec = float(raw_item_duration) if raw_item_duration is not None else None
        except (TypeError, ValueError):
            item_duration_sec = None
        if (
            relay_playback
            or item_duration_sec is None
            or not math.isfinite(item_duration_sec)
            or item_duration_sec <= 0.0
        ):
            item_duration_sec = None

        item_live_status = str(item.get("live_status") or "").strip().lower()
        item_is_live = _item_looks_like_live_stream(item) and item_live_status not in {
            "was_live",
            "not_live",
            "post_live",
            "is_upcoming",
        }

        now = {
            "input": raw,
            "url": raw,
            "title": title,
            "provider": provider,
            "stream": stream,
            "audio": audio,
            "started": int(time.time()),
            "mode": mode,
            "thumbnail": item.get("thumbnail"),
            "thumbnail_local": item.get("thumbnail_local"),
            "channel": item.get("channel"),
            **({"duration_sec": item_duration_sec} if item_duration_sec is not None else {}),
            **({"is_live": True} if item_is_live else {}),
            **({"live_status": item.get("live_status")} if item.get("live_status") else {}),
            **({"http_headers": http_headers} if http_headers else {}),
            **({"history_id": item.get("history_id")} if item.get("history_id") else {}),
            **(
                {"jellyfin_item_id": item.get("jellyfin_item_id")}
                if item.get("jellyfin_item_id")
                else {}
            ),
            **(
                {"jellyfin_media_source_id": item.get("jellyfin_media_source_id")}
                if item.get("jellyfin_media_source_id")
                else {}
            ),
            **(
                {"jellyfin_stream_mode": item.get("jellyfin_stream_mode")}
                if item.get("jellyfin_stream_mode")
                else {}
            ),
            **(
                {"jellyfin_subtitle_burned_in": True}
                if item.get("jellyfin_subtitle_burned_in") else {}
            ),
            **(
                {"jellyfin_stream_reason": item.get("jellyfin_stream_reason")}
                if item.get("jellyfin_stream_reason")
                else {}
            ),
            **(
                {"jellyfin_audio_stream_index": item.get("jellyfin_audio_stream_index")}
                if item.get("jellyfin_audio_stream_index") is not None
                else {}
            ),
            **(
                {"jellyfin_subtitle_stream_index": item.get("jellyfin_subtitle_stream_index")}
                if item.get("jellyfin_subtitle_stream_index") is not None
                else {}
            ),
            **(
                {"audio_streams": list(item["audio_streams"])}
                if isinstance(item.get("audio_streams"), list)
                else {}
            ),
            **(
                {"subtitle_streams": list(item["subtitle_streams"])}
                if isinstance(item.get("subtitle_streams"), list)
                else {}
            ),
            **(
                {"audio_language": item.get("audio_language")}
                if item.get("audio_language")
                else {}
            ),
            **(
                {"subtitle_language": item.get("subtitle_language")}
                if item.get("subtitle_language")
                else {}
            ),
            **(
                {"jellyfin_audio_language": item.get("jellyfin_audio_language")}
                if item.get("jellyfin_audio_language")
                else {}
            ),
            **(
                {"jellyfin_subtitle_language": item.get("jellyfin_subtitle_language")}
                if item.get("jellyfin_subtitle_language")
                else {}
            ),
            **(
                {"jellyfin_play_session_id": item.get("jellyfin_play_session_id")}
                if item.get("jellyfin_play_session_id")
                else {}
            ),
            **(
                {"browse_server_id": item.get("browse_server_id")}
                if item.get("browse_server_id")
                else {}
            ),
            **(
                {"browse_server_type": item.get("browse_server_type")}
                if item.get("browse_server_type")
                else {}
            ),
            **(
                {"jellyfin_controlling_user_id": item.get("jellyfin_controlling_user_id")}
                if item.get("jellyfin_controlling_user_id")
                else {}
            ),
            **(
                {"_jellyfin_metadata_user_id": item.get("_jellyfin_metadata_user_id")}
                if item.get("_jellyfin_metadata_user_id")
                else {}
            ),
            **(
                {"iptv_source_id": item.get("iptv_source_id")}
                if item.get("iptv_source_id")
                else {}
            ),
            **(
                {"iptv_channel_id": item.get("iptv_channel_id")}
                if item.get("iptv_channel_id")
                else {}
            ),
            **({"plex_item_id": item.get("plex_item_id")} if item.get("plex_item_id") else {}),
            **({"plex_part_id": item.get("plex_part_id")} if item.get("plex_part_id") else {}),
            **({"plex_audio_id": item.get("plex_audio_id")} if item.get("plex_audio_id") else {}),
            **(
                {"plex_subtitle_id": item.get("plex_subtitle_id")}
                if item.get("plex_subtitle_id")
                else {}
            ),
            **(
                {"plex_server_machine_id": item.get("plex_server_machine_id")}
                if item.get("plex_server_machine_id")
                else {}
            ),
            **(
                {"plex_stream_mode": item.get("plex_stream_mode")}
                if item.get("plex_stream_mode")
                else {}
            ),
            **(
                {"plex_container": item.get("plex_container")}
                if item.get("plex_container")
                else {}
            ),
            **(
                {"plex_video_codec": item.get("plex_video_codec")}
                if item.get("plex_video_codec")
                else {}
            ),
            **(
                {"plex_audio_codec": item.get("plex_audio_codec")}
                if item.get("plex_audio_codec")
                else {}
            ),
        }
        if plex_playback:
            for key in ("type", "year", "subtitle", "plex_video_height"):
                if item.get(key):
                    now[key] = item[key]
        # Relay URLs are single-use loopback tokens: caching one as a resolved
        # stream would replay a dead token (404) instead of re-resolving.
        if stream and stream != raw and not relay_playback:
            now["_resolved_source_url"] = raw
            now["_resolved_stream"] = stream
            now["_resolved_audio"] = audio or ""
            try:
                resolved_at = (
                    float(item.get("_resolved_at") or time.time())
                    if isinstance(item, dict)
                    else time.time()
                )
            except Exception:
                resolved_at = time.time()
            now["_resolved_at"] = resolved_at
        # Keep last resume position on the now_playing dict for close/resume UX.
        if start_pos is not None:
            try:
                now["resume_pos"] = float(start_pos)
                now["_playback_started_pos"] = float(start_pos)
            except Exception:
                pass
        else:
            now["_playback_started_pos"] = 0.0

        target_session_state = (
            "paused"
            if (pause is True or (pause is None and _current_runtime_paused()))
            else "playing"
        )

        # Publishing must be one owned effect, not a check followed by mutations.
        # Stop/Close retire intents without MPV_LOCK, so either this complete
        # history/session publication wins first and the terminal transition
        # overwrites it, or retirement wins and none of it lands.
        def _publish_playback():
            global _PLAYBACK_PUBLISHED_INTENT
            _PLAYBACK_PUBLISHED_INTENT = intent
            if _accepts_kwarg(_add_history_entry, "persist"):
                _add_history_entry(now, persist=False)
            else:
                _add_history_entry(now)
            history_snapshot = state.reserve_history_snapshot()
            state.update_session(
                persist=False,
                now_playing=now,
                session_state=target_session_state,
                new_control=True,
                pause_reason=None,
                session_position=float(start_pos) if start_pos is not None else 0.0,
            )
            session_snapshot = state.reserve_session_snapshot()
            _PLAY_ITEM_LOCAL.published = True
            _arm_playback_start_watchdog(now)
            return history_snapshot, session_snapshot

        # Replacing an item is a stop for whatever was on screen. Auto-advance
        # reports that itself before it gets here, but a user picking something
        # else never did, so Plex kept showing the replaced item as playing long
        # after it was gone. A repeat report for an already-stopped item is
        # dropped downstream, so emitting here is safe from either caller.
        if _outgoing_now is not None and _outgoing_now is not now:
            close_postlive_relay_for_item(
                _outgoing_now,
                reason="playback replaced",
                exclude_token=_relay_token_from_url(stream) if relay_playback else "",
            )
            if not plex_playback:
                _emit_plex_timeline_from_now(_outgoing_now, "stopped")
            outgoing_jf_id = str(_outgoing_now.get("jellyfin_item_id") or "").strip()
            incoming_jf_id = str(now.get("jellyfin_item_id") or "").strip()
            outgoing_jf_psid = str(_outgoing_now.get("jellyfin_play_session_id") or "").strip()
            incoming_jf_psid = str(now.get("jellyfin_play_session_id") or "").strip()
            if outgoing_jf_id and (not outgoing_jf_psid or not incoming_jf_psid):
                try:
                    from .integrations import jellyfin_service as _jf_svc

                    if not outgoing_jf_psid:
                        outgoing_jf_psid = _jf_svc._extract_play_session_id_from_url(
                            str(_outgoing_now.get("url") or "")
                        )
                    if not incoming_jf_psid:
                        incoming_jf_psid = _jf_svc._extract_play_session_id_from_url(
                            str(now.get("url") or "")
                        )
                except Exception:
                    pass
            handled_replace_key = (
                item.get("_jellyfin_replaced_item_key") if isinstance(item, dict) else None
            )
            if isinstance(now, dict):
                now.pop("_jellyfin_replaced_item_key", None)
            outgoing_replace_key = (
                outgoing_jf_id,
                outgoing_jf_psid,
                str(_outgoing_now.get("browse_server_id") or "").strip(),
            )
            replacement_already_handled = (
                isinstance(handled_replace_key, tuple)
                and handled_replace_key == outgoing_replace_key
            )
            if (
                outgoing_jf_id
                and not replacement_already_handled
                and (
                    provider not in {"jellyfin", "emby"}
                    or outgoing_jf_id != incoming_jf_id
                    or (outgoing_jf_psid and outgoing_jf_psid != incoming_jf_psid)
                )
            ):
                _emit_jellyfin_stopped_from_now(_outgoing_now)
        history_snapshot, session_snapshot = _run_owned(
            "publish",
            _publish_playback,
            relay_stream=stream if relay_playback else "",
            plex_stream=stream if plex_playback else "",
        )
        state.persist_history(history_snapshot)
        if _accepts_kwarg(state.persist_session, "snapshot"):
            state.persist_session(snapshot=session_snapshot)
        else:
            state.persist_session()
    finally:
        _end_playback_load(intent)
    # The disk flush can outlast Stop, another Play, or an in-place
    # pause. Serialize only the asynchronous hint enqueue with both writers.
    with _INTENT_LOCK, state.SESSION_LOCK:
        if (
            intent == _PLAYBACK_INTENT
            and state.NOW_PLAYING is now
            and state.SESSION_STATE == target_session_state
        ):
            _emit_plex_timeline_from_now(now, target_session_state)

    if provider in ("jellyfin", "emby") and now.get("jellyfin_item_id"):
        from .integrations import jellyfin_service

        jellyfin_service.apply_startup_stream_tracks(
            audio_stream_index=now.get("jellyfin_audio_stream_index"),
            subtitle_stream_index=now.get("jellyfin_subtitle_stream_index"),
            expected_item_id=str(now["jellyfin_item_id"]),
            playback_intent=intent,
        )

    # Keep exactly one "up next" item primed in mpv so queue handoff avoids
    # stop/start transitions between plays.
    try:
        _prime_mpv_up_next_from_queue(force=True)
    except Exception:
        pass

    _require_owned("pre_metadata")
    if isinstance(item_or_text, dict):
        try:
            prefetch_now_playing_metadata(now)
        except Exception:
            pass

    debug_log(
        "player",
        f"play_item complete in {int((time.monotonic() - play_t0) * 1000)}ms title={title!r}",
    )

    return now


# --- playback failure reason -------------------------------------------------
#
# mpv runs with --no-terminal, so a stream that fails to open says nothing on
# stdout. The reason only exists in mpv's own log, which is why a 403 could
# present as a 200 from /play_now, a clean container log, and a TV that quietly
# went idle ten seconds in.

_LAST_PLAYBACK_ERROR: str | None = None
_PLAYBACK_STARTED_POS: float = 0.0
_PLAYBACK_LOG_OFFSET: int = 0
_PLAYBACK_ERROR_LOCK = threading.Lock()
_MPV_ERROR_LINE = re.compile(r"^\[[^\]]*\]\[[ef]\]\[(?P<src>[^\]]+)\]\s*(?P<msg>.+)$")


def last_playback_error() -> str | None:
    """Why the most recent attempt failed, if it did and nothing has superseded it.

    Reported until the next attempt demonstrably plays, so a failure is still
    visible while its successor is starting — which is the whole window in
    which a queue advance would otherwise hide it.
    """
    with _PLAYBACK_ERROR_LOCK:
        reason = _LAST_PLAYBACK_ERROR
    if not reason:
        return None
    try:
        now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
        position = float((now or {}).get("resume_pos") or 0.0)
    except Exception:
        return reason
    if (position - playback_started_pos()) >= 2.0:
        return None
    return reason


def set_last_playback_error(reason: str | None) -> None:
    global _LAST_PLAYBACK_ERROR
    with _PLAYBACK_ERROR_LOCK:
        _LAST_PLAYBACK_ERROR = (str(reason).strip() or None) if reason else None


def _mpv_log_size() -> int:
    try:
        return int(os.path.getsize(_mpv_log_path()))
    except Exception:
        return 0


def note_playback_started(start_pos: float | None) -> None:
    """Remember where this item began playing.

    Progress has to be measured from here, not from zero. ``resume_pos`` tracks
    the live position, so an item resumed at 5 minutes already reads as five
    minutes of progress — and a resumed stream that dies instantly would look
    like a completed play and report nothing.
    """
    global _PLAYBACK_STARTED_POS, _LAST_PLAYBACK_ERROR, _PLAYBACK_LOG_OFFSET
    try:
        value = max(0.0, float(start_pos or 0.0))
    except Exception:
        value = 0.0
    offset = _mpv_log_size()
    _note_playback_load_started_ts()
    _reset_playback_seek_state()
    _mpv_cache_clear_media_state()
    with _PLAYBACK_ERROR_LOCK:
        _PLAYBACK_STARTED_POS = value
        # The previous failure is deliberately *not* cleared here. When a queue
        # advances, the successor starts within milliseconds of the failure
        # being recorded, so clearing on start meant nothing ever observed it.
        # It is superseded instead: by this attempt playing (see
        # last_playback_error) or by how this attempt ends.
        #
        # Everything already in the log belongs to an earlier item, so the read
        # window starts here — a short clip that ends quietly must not inherit
        # the previous play's 403.
        _PLAYBACK_LOG_OFFSET = offset


def playback_started_pos() -> float:
    with _PLAYBACK_ERROR_LOCK:
        return float(_PLAYBACK_STARTED_POS)


# The env vars whose --log-file the launch builders honour instead of adding
# their own. The reader has to resolve the same override, or it reports nothing
# for a device whose operator pointed mpv's log somewhere else.
_MPV_ARG_ENV_VARS = (
    "RELAYTV_QT_SHELL_MPV_ARGS",
    "RELAYTV_QT_EXTERNAL_MPV_ARGS",
    "MPV_ARGS",
    "MPV_EXTRA_ARGS",
)


def _mpv_log_override() -> str:
    """An operator-supplied --log-file from the mpv argument overrides."""
    for name in _MPV_ARG_ENV_VARS:
        try:
            parts = shlex.split((os.getenv(name) or "").strip())
        except Exception:
            continue
        for index, token in enumerate(parts):
            if token.startswith("--log-file="):
                value = token.split("=", 1)[1].strip()
                if value:
                    return value
            elif token == "--log-file" and index + 1 < len(parts):
                value = parts[index + 1].strip()
                if value:
                    return value
    return ""


def _mpv_log_path() -> str:
    return (os.getenv("MPV_LOG_FILE") or "").strip() or _mpv_log_override() or "/tmp/mpv.log"


def read_mpv_failure_reason(*, tail_bytes: int = 65536) -> str:
    """The most recent error mpv logged *for the current item*, as one line.

    Reading starts where this play began, so an older failure cannot be
    attributed to a later item. URLs are dropped: a googlevideo link is a
    screenful of signed query string and can carry credentials for other
    providers.
    """
    path = _mpv_log_path()
    with _PLAYBACK_ERROR_LOCK:
        start = int(_PLAYBACK_LOG_OFFSET)
    return mpv_ipc.read_mpv_failure_reason(path, start_offset=start, tail_bytes=tail_bytes)


def note_playback_failure_if_no_progress(now: dict | None) -> str:
    """Record why a play produced nothing, when it produced nothing.

    Called where playback has ended: if the item never advanced, this was a
    failure rather than a finished video, and the operator deserves the reason
    in the ordinary log instead of having to enable debug and reproduce it.
    """
    if not isinstance(now, dict) or not now:
        # An idle Qt/mpv runtime can write harmless initialization errors before
        # any item exists. With no item there is no playback attempt to diagnose;
        # attributing that log tail produces a false status error on every idle
        # autoplay tick and floods the container log.
        return ""
    try:
        position = float(now.get("resume_pos") or 0.0)
    except Exception:
        position = 0.0
    if (position - playback_started_pos()) >= 2.0:
        set_last_playback_error(None)
        return ""
    reason = read_mpv_failure_reason()
    if not reason:
        # This attempt ended without a diagnosable failure, so whatever was
        # stored belongs to an older one and has had its chance to be seen.
        set_last_playback_error(None)
        return ""
    set_last_playback_error(reason)
    logger.info(
        "playback_failed title=%r reason=%s",
        str(now.get("title") or "")[:80],
        reason,
    )
    return reason


def _schedule_natural_idle_ensure(ensure: Callable[[], None]) -> None:
    """Coalesce idle recovery and let worker shutdown cancel the pending callback."""
    global _NATURAL_IDLE_ENSURE_TIMER
    try:
        delay_sec = float(os.getenv("RELAYTV_NATURAL_IDLE_ENSURE_DELAY_SEC", "1.0"))
    except Exception:
        delay_sec = 1.0
    delay_sec = max(0.2, min(5.0, delay_sec))

    def _ensure_idle_after_natural_end() -> None:
        global _NATURAL_IDLE_ENSURE_TIMER
        with _NATURAL_IDLE_TIMER_LOCK:
            if _NATURAL_IDLE_ENSURE_TIMER is not timer:
                return
        try:
            ensure()
        except Exception:
            logger.warning("natural_idle_ensure_failed")
        finally:
            with _NATURAL_IDLE_TIMER_LOCK:
                if _NATURAL_IDLE_ENSURE_TIMER is timer:
                    _NATURAL_IDLE_ENSURE_TIMER = None

    with _NATURAL_IDLE_TIMER_LOCK:
        _cancel_natural_idle_ensure_timer()
        timer = threading.Timer(delay_sec, _ensure_idle_after_natural_end)
        timer.daemon = True
        _NATURAL_IDLE_ENSURE_TIMER = timer
        timer.start()


def _restore_drm_splash(proc: subprocess.Popen, intent: int) -> None:
    """Recover only the ended child. A seamless load can reuse the same PID."""
    timer = threading.current_thread()

    def _current() -> bool:
        with _NATURAL_IDLE_TIMER_LOCK:
            if _NATURAL_IDLE_ENSURE_TIMER is not timer:
                return False
        return MPV_PROC is proc and playback_intent_current(intent)

    # Keep the one timer cancellable while another control owns the lock.
    # No later autoplay tick retries a session already marked idle.
    while not MPV_LOCK.acquire(timeout=0.1):
        if not _current():
            return
    try:
        if (
            not _current()
            or not _session_already_idle_without_queue()
            or playback_transitioning()
            or playback_any_intent_loading()
            or playback_any_intent_active()
            or _qt_shell_backend_enabled()
            or not splash_enabled()
            or not _idle_dashboard_enabled()
        ):
            return
        # A stopped player can stay alive. After the timer's grace period,
        # retire only that child with bounded waits, never a global stop.
        _terminate_mpv_process(proc, timeout=0.5)
        if proc.poll() is not None and _current():
            start_splash_screen()
    finally:
        MPV_LOCK.release()


def _handle_playback_idle_no_queue(*, drm_owner: tuple[object, int] | None = None) -> bool:
    """Transition app/UI state when playback has ended and queue is empty."""
    global _NATURAL_IDLE_RESET_UNTIL
    ended_proc = MPV_PROC
    ended_intent = drm_owner[1] if drm_owner else current_playback_intent()
    if drm_owner and (ended_proc is not drm_owner[0] or not playback_intent_current(ended_intent)):
        return False
    drm = drm_owner is not None or (
        ended_proc is not None and _drm_mode_for_process(ended_proc)
    )
    now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
    close_postlive_relay_for_item(now, reason="playback ended")
    note_playback_failure_if_no_progress(now)
    update_history_progress(now, completed=_natural_end_item_completed(now), force=True)
    _emit_jellyfin_stopped_from_now(now)
    _emit_plex_timeline_from_now(now, "stopped")
    # Keep a short hold so status/orphan repair treats the idle Qt runtime as
    # intentional while the overlay dashboard reclaims the screen.
    try:
        settle_sec = float(os.getenv("RELAYTV_NATURAL_IDLE_SETTLE_SEC", "10.0"))
    except Exception:
        settle_sec = 10.0
    settle_sec = max(1.0, min(30.0, settle_sec))
    if drm:
        from . import playback_service

        # History and integrations can block long enough for a successor to
        # publish. Commit under the original owner, then persist outside locks.
        with MPV_LOCK:
            if (
                MPV_PROC is not ended_proc
                or state.SESSION_STATE in ("closed", "paused")
                or not playback_service.commit_drm_idle(ended_intent)
            ):
                return False
            _NATURAL_IDLE_RESET_UNTIL = time.time() + settle_sec
            if ended_proc is not None and ended_proc.poll() is None:
                _schedule_natural_idle_ensure(lambda: _restore_drm_splash(ended_proc, ended_intent))
            else:
                start_splash_screen()
        state.persist_session()
        return True

    # Only clear now-playing when not in a user-closed resumable session.
    if getattr(state, "SESSION_STATE", "idle") != "closed":
        state.set_now_playing(None)
        state.set_session_state("idle")
        state.set_session_position(None)

    _NATURAL_IDLE_RESET_UNTIL = time.time() + settle_sec
    if _qt_shell_backend_enabled():
        if not _idle_qt_shell_enabled():
            try:
                stop_mpv(restart_splash=False)
            except Exception:
                pass
            try:
                reconcile_idle_surfaces(allow_stop_idle_shell=False)
            except Exception:
                pass
            return True
        # Leave the idle Qt player visible until its overlay paints.
        _schedule_natural_idle_ensure(ensure_qt_shell_idle)
    else:
        start_splash_screen()
    return True


def _session_already_idle_without_queue() -> bool:
    """Return True once the app has already settled into queue-empty idle."""
    return (
        getattr(state, "SESSION_STATE", "idle") == "idle"
        and getattr(state, "NOW_PLAYING", None) is None
    )


_LIVE_STREAM_END_STALL_SEC = 45.0
_LIVE_STREAM_STALL_LOCK = threading.Lock()
_LIVE_STREAM_STALL_STATE: dict[str, object] = {
    "identity": None,
    "time_pos": None,
    "since_monotonic": 0.0,
}


def _reset_live_stream_stall_state() -> None:
    with _LIVE_STREAM_STALL_LOCK:
        _LIVE_STREAM_STALL_STATE.update(
            {
                "identity": None,
                "time_pos": None,
                "since_monotonic": 0.0,
            }
        )


def _mpv_get_many_fresh(props: list[str]) -> dict[str, Any]:
    """Sample mpv properties bypassing cache projection while tolerating 1-arg test doubles."""
    try:
        return mpv_get_many(props, fresh=True)
    except TypeError:
        return mpv_get_many(props)


def _live_stream_end_stalled(
    now_item: dict | None,
    props: dict[str, Any] | None = None,
    *,
    expected_intent: int | None = None,
) -> bool:
    """Detect non-IPTV live streams stuck at core-idle on an unclosed manifest."""
    if not _item_is_completable_live_stream(now_item):
        _reset_live_stream_stall_state()
        return False
    assert isinstance(now_item, dict)
    captured_intent = (
        current_playback_intent() if expected_intent is None else int(expected_intent)
    )
    if props is None:
        try:
            props = _mpv_get_many_fresh(
                ["core-idle", "eof-reached", "pause", "path", "time-pos"]
            )
        except Exception:
            _reset_live_stream_stall_state()
            return False
    if not isinstance(props, dict):
        _reset_live_stream_stall_state()
        return False
    core_idle = props.get("core-idle")
    eof_reached = props.get("eof-reached")
    paused = props.get("pause")
    path = str(props.get("path") or "").strip()
    if core_idle is not True or paused is True or eof_reached is True or not path:
        _reset_live_stream_stall_state()
        return False
    try:
        raw_pos = props.get("time-pos")
        pos = float(raw_pos) if raw_pos is not None else None
    except Exception:
        pos = None
    if pos is not None and not math.isfinite(pos):
        pos = None
    try:
        raw_resume = now_item.get("resume_pos")
        resume_pos = float(raw_resume) if raw_resume is not None else None
    except Exception:
        resume_pos = None
    if resume_pos is not None and not math.isfinite(resume_pos):
        resume_pos = None
    pos_sample = pos if (pos is not None and pos >= 0.0) else resume_pos
    if pos_sample is None or pos_sample < 0.0:
        # Leave streams that never produced playback to _arm_playback_start_watchdog.
        _reset_live_stream_stall_state()
        return False

    now_mono = time.monotonic()
    identity = (
        str(now_item.get("history_id") or ""),
        now_item.get("started"),
        str(now_item.get("url") or ""),
        path,
    )
    with _LIVE_STREAM_STALL_LOCK:
        prev_identity = _LIVE_STREAM_STALL_STATE.get("identity")
        prev_pos_raw = _LIVE_STREAM_STALL_STATE.get("time_pos")
        try:
            prev_pos = float(prev_pos_raw) if prev_pos_raw is not None else None
        except Exception:
            prev_pos = None
        since_mono = float(_LIVE_STREAM_STALL_STATE.get("since_monotonic") or 0.0)
        if (
            prev_identity != identity
            or prev_pos is None
            or abs(pos_sample - prev_pos) >= _QT_SHELL_PLAYBACK_STALL_EPSILON_SEC
            or since_mono <= 0.0
        ):
            _LIVE_STREAM_STALL_STATE.update(
                {
                    "identity": identity,
                    "time_pos": pos_sample,
                    "since_monotonic": now_mono,
                }
            )
            return False
        stalled_for = now_mono - since_mono
        if stalled_for < _LIVE_STREAM_END_STALL_SEC:
            return False

    if not MPV_LOCK.acquire(blocking=False):
        return False
    try:
        current_now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
        current_identity = (
            (
                str(current_now.get("history_id") or ""),
                current_now.get("started"),
                str(current_now.get("url") or ""),
                path,
            )
            if isinstance(current_now, dict)
            else None
        )
        if (
            not playback_intent_current(captured_intent)
            or playback_transitioning()
            or auto_next_transitioning()
            or current_identity != identity
        ):
            _reset_live_stream_stall_state()
            return False
        _record_live_stream_completed_stall(current_now or now_item, pos_sample)
        _reset_live_stream_stall_state()
        logger.info(
            "live_stream_end_stall_detected stalled_sec=%.1f title=%r",
            stalled_for,
            str(now_item.get("title") or "")[:80],
        )
        try:
            mpv_command(["stop"])
        except Exception:
            pass
        _reset_mpv_up_next_state()
    finally:
        MPV_LOCK.release()
    return True


def _qt_end_sample() -> tuple[bool, bool]:
    snap = _qt_shell_runtime_snapshot(max_age_sec=3.0)
    check = native_qt_playback_explicitly_ended
    ended = check(snapshot=snap) if check is _DEFAULT_QT_END_CHECK else check()
    return ended, isinstance(snap, dict) and snap.get("mpv_runtime_eof_reached") is True


def _playback_runtime_idle_or_ended() -> bool:
    """Return True when playback should be treated as ended/idle for auto-next."""
    global _PLAYBACK_IDLE_CANDIDATE_SINCE

    def _clear_idle_candidate() -> None:
        global _PLAYBACK_IDLE_CANDIDATE_SINCE
        _PLAYBACK_IDLE_CANDIDATE_SINCE = 0.0

    captured_intent = current_playback_intent()
    sess = str(getattr(state, "SESSION_STATE", "idle") or "idle").strip().lower()
    has_now = isinstance(getattr(state, "NOW_PLAYING", None), dict)
    now_item = getattr(state, "NOW_PLAYING", None) if has_now else None
    live_stream = _item_looks_like_live_stream(now_item)
    if sess == "paused":
        _reset_live_stream_stall_state()
        _clear_idle_candidate()
        return False
    if playback_transitioning() or auto_next_transitioning():
        _reset_live_stream_stall_state()
        _clear_idle_candidate()
        return False
    if not _is_playing():
        if drm_qt_waiting_for_recovery():
            # A dead display owner is a recovery event, even for a live
            # stream with no duration. Do not consume the next queue entry.
            _clear_idle_candidate()
            return False
        if has_now and sess == "paused":
            _reset_live_stream_stall_state()
            _clear_idle_candidate()
            return False
        if has_now and sess != "closed":
            explicitly_ended, snap_eof = (
                _qt_end_sample() if _qt_shell_backend_enabled() else (False, False)
            )
            if (
                live_stream
                and _qt_shell_backend_enabled()
                and _qt_shell_running()
                and not explicitly_ended
            ):
                if _live_stream_end_stalled(
                    now_item, expected_intent=captured_intent
                ) and _runtime_gap_completion_plausible(now_item):
                    _clear_idle_candidate()
                    return True
                _clear_idle_candidate()
                return False
            _reset_live_stream_stall_state()
            now = getattr(state, "NOW_PLAYING", None)
            now_dict = now if isinstance(now, dict) else None
            _record_playback_eof_observation(
                now_dict, eof_reached=snap_eof, explicitly_ended=explicitly_ended
            )
            if not _runtime_gap_completion_plausible(
                now_dict, eof_reached=snap_eof, explicitly_ended=explicitly_ended
            ):
                _clear_idle_candidate()
                return False
            if explicitly_ended:
                _clear_idle_candidate()
                return True
            now_ts = time.time()
            if _PLAYBACK_IDLE_CANDIDATE_SINCE <= 0.0:
                _PLAYBACK_IDLE_CANDIDATE_SINCE = now_ts
                return False
            try:
                confirm = float(os.getenv("RELAYTV_PLAYBACK_RUNTIME_GAP_CONFIRM_SEC", "3.0"))
            except Exception:
                confirm = 3.0
            confirm = max(0.5, min(30.0, confirm))
            if (now_ts - _PLAYBACK_IDLE_CANDIDATE_SINCE) < confirm:
                return False
            _clear_idle_candidate()
            return True
        _reset_live_stream_stall_state()
        _clear_idle_candidate()
        return True
    if not _qt_shell_backend_enabled():
        if (
            live_stream
            and os.path.exists(IPC_PATH)
            and _live_stream_end_stalled(now_item, expected_intent=captured_intent)
            and _runtime_gap_completion_plausible(now_item)
        ):
            _clear_idle_candidate()
            return True
        _clear_idle_candidate()
        return False
    explicitly_ended, snap_eof = _qt_end_sample()
    if explicitly_ended:
        _reset_live_stream_stall_state()
        now = getattr(state, "NOW_PLAYING", None)
        if isinstance(now, dict):
            _record_playback_eof_observation(now, eof_reached=snap_eof, explicitly_ended=True)
            if not _runtime_gap_completion_plausible(
                now, eof_reached=snap_eof, explicitly_ended=True
            ):
                _clear_idle_candidate()
                return False
        _clear_idle_candidate()
        return True
    try:
        props = _mpv_get_many_fresh(
            ["core-idle", "eof-reached", "pause", "path", "time-pos", "duration"]
        )
    except Exception:
        _reset_live_stream_stall_state()
        _clear_idle_candidate()
        return False
    core_idle = props.get("core-idle")
    eof_reached = props.get("eof-reached")
    paused = props.get("pause")
    path = str(props.get("path") or "").strip()
    if core_idle is not True or paused is True:
        _reset_live_stream_stall_state()
        _clear_idle_candidate()
        return False

    near_end = False
    try:
        pos = float(props.get("time-pos"))
    except Exception:
        pos = -1.0
    try:
        dur = float(props.get("duration"))
    except Exception:
        dur = -1.0
    if dur > 0.0 and pos >= 0.0:
        try:
            margin = float(os.getenv("RELAYTV_PLAYBACK_END_MARGIN_SEC", "1.5"))
        except Exception:
            margin = 1.5
        margin = max(0.2, min(10.0, margin))
        near_end = pos >= max(0.0, dur - margin)

    live_stalled = (
        _live_stream_end_stalled(now_item, props, expected_intent=captured_intent)
        if live_stream
        else False
    )
    candidate = bool(
        eof_reached is True or not path or (near_end and not live_stream) or live_stalled
    )
    if not candidate:
        _clear_idle_candidate()
        return False
    now = getattr(state, "NOW_PLAYING", None)
    if isinstance(now, dict):
        if eof_reached is True:
            _record_playback_eof_observation(now, eof_reached=True)
        if not _runtime_gap_completion_plausible(
            now,
            eof_reached=(eof_reached is True),
            runtime_pos=(pos if pos >= 0.0 else None),
            runtime_duration=(dur if dur > 0.0 else None),
        ):
            _clear_idle_candidate()
            return False
    if live_stalled:
        _clear_idle_candidate()
        return True

    now_ts = time.time()
    if _PLAYBACK_IDLE_CANDIDATE_SINCE <= 0.0:
        _PLAYBACK_IDLE_CANDIDATE_SINCE = now_ts
        return False
    try:
        confirm = float(os.getenv("RELAYTV_PLAYBACK_IDLE_CONFIRM_SEC", "1.0"))
    except Exception:
        confirm = 1.0
    confirm = max(0.0, min(10.0, confirm))
    if (now_ts - _PLAYBACK_IDLE_CANDIDATE_SINCE) < confirm:
        return False
    _clear_idle_candidate()
    return True


_REAL_TIME_SLEEP = time.sleep


def _worker_wait(stop_event: threading.Event, interval: float) -> bool:
    """Wait up to ``interval`` seconds, waking early when ``stop_event`` is set.

    Preserves tests that monkeypatch ``player.time.sleep`` to step worker loops.
    """
    if stop_event.is_set():
        return True
    if time.sleep is not _REAL_TIME_SLEEP:
        time.sleep(interval)
        return stop_event.is_set()
    return stop_event.wait(interval)


def _autoplay_next_worker(stop_event: threading.Event | None = None):
    """
    Background thread: when mpv ends and queue has items, play next.
    """
    global _SESSION_RESTORE_ATTEMPTED
    ev = stop_event if stop_event is not None else threading.Event()
    restore_bound_intent: int | None = None
    while not ev.is_set():
        if _worker_wait(ev, 0.25):
            break
        if not _SESSION_RESTORE_ATTEMPTED:
            if restore_bound_intent is None:
                restore_bound_intent = _capture_startup_restore_baseline_intent()
                if restore_bound_intent is None and _SESSION_RESTORE_ATTEMPTED:
                    continue
            elif current_playback_intent() != restore_bound_intent:
                _SESSION_RESTORE_ATTEMPTED = True
                continue
            if (
                _startup_session_restore_waiting_for_qt_runtime()
                or _startup_session_restore_waiting_for_jellyfin_auth()
            ):
                continue
            if (
                restore_bound_intent is not None
                and current_playback_intent() != restore_bound_intent
            ):
                _SESSION_RESTORE_ATTEMPTED = True
                continue
            if restore_bound_intent is None:
                _SESSION_RESTORE_ATTEMPTED = True
                continue
            _SESSION_RESTORE_ATTEMPTED = True
            if _restore_session_on_startup_if_needed(expected_intent=restore_bound_intent):
                continue
        if time.time() < state.AUTO_NEXT_SUPPRESS_UNTIL:
            continue
        # If user intentionally closed the session, do not auto-advance.
        if getattr(state, "SESSION_STATE", "idle") == "closed":
            continue
        if _session_already_idle_without_queue() and not state.QUEUE:
            continue
        # EOF belongs to the playback we sample. A seamless load may reuse
        # the process before the transition checks below finish.
        observed_proc = MPV_PROC
        observed_intent = current_playback_intent()
        if not _playback_runtime_idle_or_ended():
            continue
        if playback_transitioning():
            continue
        # Ended without user intent: the transition decision (advance the
        # queue or go idle) is playback_service policy.
        from . import playback_service

        if _drm_mode_for_process(observed_proc):
            playback_service.natural_end(drm_owner=(observed_proc, observed_intent))
        else:
            playback_service.natural_end()


_AUTOPLAY_THREAD_STARTED = False
_AUTOPLAY_THREAD_LOCK = threading.Lock()
_AUTOPLAY_THREAD: threading.Thread | None = None
_AUTOPLAY_STOP_EVENT: threading.Event | None = None
_SESSION_TRACKER_THREAD_STARTED = False
_SESSION_TRACKER_THREAD_LOCK = threading.Lock()
_SESSION_TRACKER_THREAD: threading.Thread | None = None
_SESSION_TRACKER_STOP_EVENT: threading.Event | None = None
_QT_AUDIO_WATCHDOG_THREAD_STARTED = False
_QT_AUDIO_WATCHDOG_THREAD_LOCK = threading.Lock()
_QT_AUDIO_WATCHDOG_THREAD: threading.Thread | None = None
_QT_AUDIO_WATCHDOG_STOP_EVENT: threading.Event | None = None
_QT_AUDIO_RECOVERY_LAST_TS = 0.0
_QT_SHELL_SUPERVISOR_THREAD_STARTED = False
_QT_SHELL_SUPERVISOR_THREAD_LOCK = threading.Lock()
_QT_SHELL_SUPERVISOR_THREAD: threading.Thread | None = None
_QT_SHELL_SUPERVISOR_STOP_EVENT: threading.Event | None = None
_QT_SHELL_SUPERVISOR_LAST_RESTART_MONOTONIC = 0.0
_QT_SHELL_LAST_LAUNCH_MONOTONIC = 0.0
_QT_SHELL_IDLE_STARTUP_GRACE_SEC = 10.0
_QT_SHELL_DISPLAY_READY_MONOTONIC = 0.0
_QT_SHELL_DISPLAY_READY_WALL = 0.0
_QT_SHELL_PLAYBACK_STALL_SEC = 12.0
_QT_SHELL_PLAYBACK_STALL_EPSILON_SEC = 0.05
_QT_OVERLAY_REPAIR_GRACE_SEC = 12.0
_QT_OVERLAY_REPAIR_MIN_FAILURES = 4
_QT_SHELL_PLAYBACK_PROGRESS_STATE: dict[str, object] = {
    "identity": None,
    "time_pos": None,
    "changed_monotonic": 0.0,
}
_SESSION_RESTORE_ATTEMPTED = False
_AUTO_NEXT_TRANSITION_LOCK = threading.Lock()
_AUTO_NEXT_TRANSITION = False
_PLAYBACK_TRANSITION_LOCK = threading.Lock()
_PLAYBACK_TRANSITION_UNTIL = 0.0
_QT_RUNTIME_ACTIVE_LAST_TS = 0.0
_PLAYBACK_IDLE_CANDIDATE_SINCE = 0.0
_RECENT_JELLYFIN_STOP_LOCK = threading.Lock()
_RECENT_JELLYFIN_STOP: dict[str, object] = {
    "ts": 0.0,
    "item_id": "",
    "url_key": "",
    "media_source_id": "",
}


def _set_auto_next_transition(active: bool) -> None:
    global _AUTO_NEXT_TRANSITION
    with _AUTO_NEXT_TRANSITION_LOCK:
        _AUTO_NEXT_TRANSITION = bool(active)


def auto_next_transitioning() -> bool:
    with _AUTO_NEXT_TRANSITION_LOCK:
        return bool(_AUTO_NEXT_TRANSITION)


def _mark_playback_transition(window_sec: float | None = None) -> None:
    """Mark a short transition window so UI can avoid idle flashes during startup."""
    try:
        win = float(
            window_sec
            if window_sec is not None
            else os.getenv("RELAYTV_PLAYBACK_TRANSITION_SEC", "5.0")
        )
    except Exception:
        win = 5.0
    win = min(60.0, max(0.0, win))
    if win <= 0:
        return
    until = time.time() + win
    global _PLAYBACK_TRANSITION_UNTIL
    with _PLAYBACK_TRANSITION_LOCK:
        if until > float(_PLAYBACK_TRANSITION_UNTIL or 0.0):
            _PLAYBACK_TRANSITION_UNTIL = until


def _resolver_playback_transition_window_sec() -> float:
    """Resolver-backed starts need a longer idle-suppression window."""
    try:
        win = float(os.getenv("RELAYTV_RESOLVE_PLAYBACK_TRANSITION_SEC", "20.0"))
    except Exception:
        win = 20.0
    return min(60.0, max(5.0, win))


def playback_transitioning() -> bool:
    now_ts = time.time()
    with _PLAYBACK_TRANSITION_LOCK:
        return now_ts < float(_PLAYBACK_TRANSITION_UNTIL or 0.0)


def _jellyfin_complete_ratio() -> float:
    try:
        ratio = float(os.getenv("RELAYTV_JELLYFIN_COMPLETE_RATIO", "0.98"))
    except Exception:
        ratio = 0.98
    return min(0.999, max(0.0, ratio))


def _jellyfin_complete_remaining_sec() -> float:
    try:
        sec = float(os.getenv("RELAYTV_JELLYFIN_COMPLETE_REMAINING_SEC", "0"))
    except Exception:
        sec = 0.0
    return max(0.0, sec)


def _jellyfin_should_snap_complete(pos_ticks: int, run_ticks: int) -> bool:
    if run_ticks <= 0:
        return False
    pos = max(0, int(pos_ticks or 0))
    run = int(run_ticks)
    if pos >= run:
        return True
    if pos >= int(run * _jellyfin_complete_ratio()):
        return True
    remain_sec = _jellyfin_complete_remaining_sec()
    if remain_sec > 0.0:
        remain_ticks = int(remain_sec * 10_000_000)
        if (run - pos) <= max(0, remain_ticks):
            return True
    return False


def _jellyfin_played_percentage(pos_ticks: int, run_ticks: int | None = None) -> float | None:
    try:
        run = int(run_ticks) if run_ticks is not None else None
    except Exception:
        run = None
    if run is None or run <= 0:
        return None
    try:
        pct = (float(max(0, int(pos_ticks or 0))) / float(run)) * 100.0
    except Exception:
        return None
    if pct < 0.0:
        pct = 0.0
    if pct > 100.0:
        pct = 100.0
    return round(pct, 3)


def _canonical_jellyfin_item_id(raw: object) -> str:
    return str(raw or "").strip().lower().replace("-", "")


def _extract_jellyfin_media_source_id_from_url(raw_url: str | None) -> str:
    try:
        q = dict(parse_qsl(urlsplit(str(raw_url or "").strip()).query, keep_blank_values=True))
    except Exception:
        return ""
    return str(q.get("mediaSourceId") or q.get("MediaSourceId") or "").strip().lower()


def _canonical_jellyfin_url_key(raw_url: str | None) -> str:
    u = str(raw_url or "").strip()
    if not u:
        return ""
    try:
        parts = urlsplit(u)
        iid = (
            str(jellyfin_receiver.extract_item_id_from_url(u) or "")
            .strip()
            .lower()
            .replace("-", "")
        )
        if iid:
            media_source_id = _extract_jellyfin_media_source_id_from_url(u)
            return f"{iid}::{media_source_id}" if media_source_id else iid
        return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path, "", ""))
    except Exception:
        return u


def remember_recent_jellyfin_stop(now: dict | None) -> None:
    if not isinstance(now, dict):
        return
    url = str(now.get("url") or "").strip()
    item_id = _canonical_jellyfin_item_id(
        now.get("jellyfin_item_id") or jellyfin_receiver.extract_item_id_from_url(url)
    )
    url_key = _canonical_jellyfin_url_key(url)
    media_source_id = (
        str(
            now.get("jellyfin_media_source_id")
            or _extract_jellyfin_media_source_id_from_url(url)
            or ""
        )
        .strip()
        .lower()
    )
    if not item_id and not url_key:
        return
    with _RECENT_JELLYFIN_STOP_LOCK:
        _RECENT_JELLYFIN_STOP.update(
            {
                "ts": time.time(),
                "item_id": item_id,
                "url_key": url_key,
                "media_source_id": media_source_id,
            }
        )


def recent_jellyfin_stop_matches(
    *,
    item_id: str | None = None,
    source_url: str | None = None,
    media_source_id: str | None = None,
) -> bool:
    try:
        window_sec = max(0.0, float(os.getenv("RELAYTV_JELLYFIN_RECENT_STOP_SUPPRESS_SEC", "6.0")))
    except Exception:
        window_sec = 6.0
    if window_sec <= 0.0:
        return False
    with _RECENT_JELLYFIN_STOP_LOCK:
        last = dict(_RECENT_JELLYFIN_STOP)
    last_ts = float(last.get("ts") or 0.0)
    if last_ts <= 0.0 or (time.time() - last_ts) > window_sec:
        return False
    item_id_norm = _canonical_jellyfin_item_id(item_id)
    url_key = _canonical_jellyfin_url_key(source_url)
    media_source_norm = (
        str(media_source_id or _extract_jellyfin_media_source_id_from_url(source_url) or "")
        .strip()
        .lower()
    )
    last_item_id = _canonical_jellyfin_item_id(last.get("item_id"))
    last_url_key = str(last.get("url_key") or "").strip()
    last_media_source = str(last.get("media_source_id") or "").strip().lower()
    if item_id_norm and last_item_id and item_id_norm == last_item_id:
        if not media_source_norm or not last_media_source or media_source_norm == last_media_source:
            return True
    return bool(url_key and last_url_key and url_key == last_url_key)


def _jellyfin_stopped_payload_from_now(now: dict | None) -> dict | None:
    if not isinstance(now, dict):
        return None
    try:
        from .integrations import jellyfin_service

        if not (
            jellyfin_service._belongs_to_primary_jellyfin(now)
            or jellyfin_service._is_custom_jellyfin_item(now)
        ):
            return None
    except Exception:
        browse_sid = str(now.get("browse_server_id") or "").strip()
        if browse_sid and browse_sid != "jf_primary":
            return None
    item_id = str(now.get("jellyfin_item_id") or "").strip()
    if not item_id:
        return None
    pos = None
    try:
        rp = now.get("resume_pos")
        pos = float(rp) if rp is not None else None
    except Exception:
        pos = None
    if pos is None:
        try:
            pos = float(getattr(state, "SESSION_POSITION", 0.0) or 0.0)
        except Exception:
            pos = 0.0
    payload = {
        "ItemId": item_id,
        "IsPaused": False,
    }
    pos_ticks = max(0, int((pos or 0.0) * 10_000_000))
    play_session_id = str(now.get("jellyfin_play_session_id") or "").strip()
    if play_session_id:
        payload["PlaySessionId"] = play_session_id
    media_source_id = str(now.get("jellyfin_media_source_id") or "").strip()
    if not media_source_id:
        try:
            qs = parse_qs(urlparse(str(now.get("url") or "")).query or "")
            media_source_id = str(
                (qs.get("mediaSourceId") or qs.get("MediaSourceId") or [""])[0] or ""
            ).strip()
        except Exception:
            media_source_id = ""
    if media_source_id:
        payload["MediaSourceId"] = media_source_id
    try:
        d = now.get("duration_sec") if now.get("duration_sec") is not None else now.get("duration")
        if d is not None:
            dur = float(d)
            if dur >= 0:
                run_ticks = int(dur * 10_000_000)
                payload["RunTimeTicks"] = run_ticks
                if _jellyfin_should_snap_complete(pos_ticks, run_ticks):
                    pos_ticks = run_ticks
                played_pct = _jellyfin_played_percentage(pos_ticks, run_ticks)
                if played_pct is not None:
                    payload["PlayedPercentage"] = played_pct
    except Exception:
        pass
    payload["PositionTicks"] = pos_ticks
    return payload


def _emit_jellyfin_stopped_from_now(now: dict | None) -> None:
    if not isinstance(now, dict):
        return
    if bool(now.get("jellyfin_stopped_emitted")):
        return
    remember_recent_jellyfin_stop(now)
    payload = _jellyfin_stopped_payload_from_now(now)
    if not isinstance(payload, dict):
        return
    try:
        from . import playback_service

        playback_service.mark_jellyfin_stopped_emitted_if_current(now)
    except Exception:
        pass
    try:
        from .integrations import jellyfin_service as _jf_svc

        _jf_svc.emit_stopped_payload(payload, now=dict(now))
        return
    except Exception:
        pass
    stopped_generation = jellyfin_receiver.config_generation()

    def _run() -> None:
        try:
            jellyfin_receiver.send_progress_payload_once(payload)
        except Exception:
            pass
        try:
            stop_res = jellyfin_receiver.send_playback_stopped_once(payload)
        except Exception:
            stop_res = None
        psid = str(
            payload.get("PlaySessionId") or now.get("jellyfin_play_session_id") or ""
        ).strip()
        if psid:
            try:
                from .integrations import jellyfin_service as _jf_svc

                dev_id = str(
                    now.get("jellyfin_transcode_device_id")
                    or _jf_svc._extract_device_id_from_url(str(now.get("url") or ""))
                    or ""
                ).strip()
                jellyfin_receiver.delete_active_encodings(
                    psid,
                    device_id=dev_id,
                    expected_generation=stopped_generation,
                )
            except Exception:
                pass
        if not (isinstance(stop_res, dict) and stop_res.get("suppressed_duplicate_stopped")):
            try:
                from .integrations import jellyfin_service

                jellyfin_service.sync_user_watch_stopped(now, payload)
            except Exception:
                pass

    try:
        threading.Thread(target=_run, daemon=True, name="relaytv-jellyfin-stopped-player").start()
    except Exception:
        pass


def _emit_plex_timeline_from_now(
    now: dict | None,
    playback_state: str,
    *,
    position_sec: float | None = None,
    duration_sec: float | None = None,
    sync: bool = False,
) -> bool:
    if not isinstance(now, dict) or not now.get("plex_item_id"):
        return True
    from .integrations import plex_service

    try:
        kwargs: dict[str, Any] = {
            "playback_state": playback_state,
            "position_sec": position_sec,
            "duration_sec": duration_sec,
        }
        if sync and _accepts_kwarg(plex_service.emit_timeline_hint, "sync"):
            kwargs["sync"] = True
            if _accepts_kwarg(plex_service.emit_timeline_hint, "raise_on_drain_timeout"):
                kwargs["raise_on_drain_timeout"] = True
        sent_ok = plex_service.emit_timeline_hint(now, **kwargs)
        if playback_state == "stopped":
            plex_service.stop_transcode_for_now(now)
        if sync:
            return bool(sent_ok)
    except plex_service.PlexTimelineDrainTimeout:
        if sync:
            raise
        return False
    except Exception:
        pass
    return True


def _configured_primary_jellyfin_url() -> str:
    try:
        from .integrations import jellyfin_service

        return str(jellyfin_service._active_configured_server_url() or "").strip()
    except Exception:
        pass
    try:
        st = jellyfin_receiver.status()
        if isinstance(st, dict) and ("enabled" not in st or bool(st.get("enabled"))):
            return str(st.get("server_url") or "").strip()
    except Exception:
        pass
    return ""


def _looks_like_jellyfin_media_url(url: str, item: dict | None = None) -> bool:
    if media_identity.item_has_explicit_jellyfin_identity(item):
        parsed = url_boundary.parse_url(url)
        if parsed is None:
            return False
        if parsed.scheme and parsed.scheme not in media_identity.HTTP_MEDIA_URL_SCHEMES:
            return False
        return True
    if isinstance(item, dict):
        browse_sid = str(item.get("browse_server_id") or "").strip()
        if browse_sid and browse_sid != "jf_primary":
            return False
    if not media_identity.has_jellyfin_media_path(url):
        return False
    configured_url = _configured_primary_jellyfin_url()
    if not configured_url:
        return False
    return media_identity.same_http_origin(url, configured_url)


def _is_generic_runtime_title(title: object, url: object) -> bool:
    t = str(title or "").strip()
    if not t:
        return True
    low = t.lower()
    if low in {
        "stream",
        "download",
        "video",
        "playback",
        "master",
        "master.m3u8",
        "main",
        "main.m3u8",
    }:
        return True
    u = str(url or "").strip()
    return bool(u and t == u)


def _hydrate_jellyfin_resume_metadata(now: dict) -> dict:
    out = dict(now)
    src = str(out.get("url") or out.get("input") or "").strip()
    if not src:
        return out
    if not _looks_like_jellyfin_media_url(src, out):
        return out
    item_id = str(out.get("jellyfin_item_id") or "").strip()
    if not item_id:
        try:
            item_id = str(jellyfin_receiver.extract_item_id_from_url(src) or "").strip()
        except Exception:
            item_id = ""
    if not item_id:
        return out

    browse_sid = str(out.get("browse_server_id") or "").strip()
    browse_stype = str(out.get("browse_server_type") or "").strip().lower()
    if browse_sid and browse_sid != "jf_primary":
        if browse_stype in ("jellyfin", "emby"):
            out["provider"] = browse_stype
        if item_id:
            out["jellyfin_item_id"] = item_id
        return out

    belongs_to_primary = True
    try:
        from .integrations import jellyfin_service

        belongs_to_primary = jellyfin_service._belongs_to_primary_jellyfin(
            {"url": src, "browse_server_id": browse_sid}
        )
    except Exception:
        belongs_to_primary = False

    if str(out.get("provider") or "").strip().lower() not in ("jellyfin", "emby"):
        out["provider"] = "jellyfin"
    if item_id:
        out["jellyfin_item_id"] = item_id

    try:
        token = ""
        try:
            q = dict(parse_qsl(urlsplit(src).query, keep_blank_values=True))
            token = str(q.get("api_key") or q.get("ApiKey") or "").strip()
        except Exception:
            token = ""
        if not token and belongs_to_primary:
            token = str(
                jellyfin_receiver.session_token() or jellyfin_receiver.api_key() or ""
            ).strip()
        origin = ""
        try:
            p = urlsplit(src)
            if p.scheme and p.netloc:
                origin = f"{p.scheme}://{p.netloc}"
        except Exception:
            origin = ""
        if origin and not belongs_to_primary and not token:
            meta = {}
        else:
            meta = (
                jellyfin_receiver.get_item_metadata(
                    item_id,
                    token_override=token,
                    server_url_override=origin,
                    user_id_override=(
                        str(out.get("_jellyfin_metadata_user_id") or "").strip()
                        if belongs_to_primary
                        else ""
                    ),
                )
                if item_id
                else {}
            )
    except Exception:
        meta = {}

    if isinstance(meta, dict):
        title = str(meta.get("title") or "").strip()
        channel = str(meta.get("channel") or "").strip()
        thumb = str(meta.get("thumbnail") or "").strip()
        if title and _is_generic_runtime_title(out.get("title"), out.get("url")):
            out["title"] = title
        if channel and not out.get("channel"):
            out["channel"] = channel
        if thumb and not out.get("thumbnail"):
            out["thumbnail"] = thumb
        if out.get("resume_pos") is None:
            try:
                rp = meta.get("resume_pos")
                if rp is not None:
                    out["resume_pos"] = float(rp)
            except Exception:
                pass
    return out


def _restore_session_on_startup_if_needed(*, expected_intent: int | None = None) -> bool:
    """Best-effort: resume the persisted now-playing item before auto-next queue."""
    sess = getattr(state, "SESSION_STATE", "idle")
    now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
    if sess not in ("playing", "paused") or not now:
        return False
    # Reserve startup ownership before any blocking metadata or stream I/O so a
    # competing Play or Stop cleanly supersedes this restore at every step.
    if expected_intent is not None:
        restore_intent = _claim_playback_intent_if_current(expected_intent)
        if restore_intent is None:
            return False
    else:
        restore_intent = claim_playback_intent(_for_startup_restore=True)

    now_snapshot = dict(now)
    try:
        hydrated = _hydrate_jellyfin_resume_metadata(now_snapshot)
        if isinstance(hydrated, dict):
            now_snapshot = hydrated
            if not apply_playback_intent(
                restore_intent, lambda: state.set_now_playing(now_snapshot)
            ):
                return False
    except Exception:
        if not playback_intent_current(restore_intent):
            return False
    if not playback_intent_current(restore_intent):
        return False

    inp = (now_snapshot.get("input") or now_snapshot.get("url") or "").strip()
    if not inp:
        return False

    start_pos = getattr(state, "SESSION_POSITION", None)
    if start_pos is None:
        start_pos = now_snapshot.get("resume_pos")
    start_pos_f: float | None = None
    if start_pos is not None:
        try:
            candidate = float(start_pos)
            if math.isfinite(candidate):
                start_pos_f = candidate
        except (TypeError, ValueError, OverflowError):
            start_pos_f = None

    play_kwargs: dict[str, Any] = {
        "use_resolver": True,
        "cec": None,
        "clear_queue": False,
        "mode": "startup_resume",
        "start_pos": start_pos_f,
    }
    if _accepts_kwarg(play_item, "playback_intent"):
        play_kwargs["playback_intent"] = restore_intent
    if _accepts_kwarg(play_item, "raise_on_superseded"):
        play_kwargs["raise_on_superseded"] = True
    if _accepts_kwarg(play_item, "pause"):
        play_kwargs["pause"] = sess == "paused"

    try:
        resumed = play_item(now_snapshot, **play_kwargs)
    except _PlaybackSuperseded:
        return False
    except Exception as e:
        logger.warning("startup_session_restore_failed error=%s", e)
        return False

    def _finalize_restore() -> None:
        if sess == "paused":
            try:
                mpv_set("pause", True)
            except Exception:
                pass
            state.set_session_state("paused")
        else:
            state.set_session_state("playing")
            state.set_pause_reason(None)
        state.set_now_playing(resumed)

    return bool(apply_playback_intent(restore_intent, _finalize_restore))


def startup_session_restore_pending() -> bool:
    """Return whether a persisted playing/paused session still awaits restore."""
    if _SESSION_RESTORE_ATTEMPTED:
        return False
    sess = str(getattr(state, "SESSION_STATE", "idle") or "idle").strip().lower()
    now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
    return bool(sess in ("playing", "paused") and now)


_SESSION_RESTORE_JF_AUTH_WAIT_STARTED: float | None = None
_STARTUP_JELLYFIN_AUTH_WAIT_SEC = 12.0


def _startup_session_restore_waiting_for_jellyfin_auth() -> bool:
    """Keep persisted primary Jellyfin/Emby playback pending until initial auth finishes."""
    global _SESSION_RESTORE_JF_AUTH_WAIT_STARTED
    if not startup_session_restore_pending():
        _SESSION_RESTORE_JF_AUTH_WAIT_STARTED = None
        return False
    now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
    if not isinstance(now, dict):
        return False
    provider = str(now.get("provider") or "").strip().lower()
    if provider not in {"jellyfin", "emby"} or not str(now.get("jellyfin_item_id") or "").strip():
        return False
    browse_sid = str(now.get("browse_server_id") or "").strip()
    if browse_sid and browse_sid != "jf_primary":
        return False
    try:
        st = jellyfin_receiver.status() or {}
    except Exception:
        return False
    if (
        not bool(st.get("enabled"))
        or not bool(st.get("running"))
        or not str(st.get("server_url") or "").strip()
    ):
        return False
    if "catalog_ready" in st:
        if bool(st.get("catalog_ready")):
            _SESSION_RESTORE_JF_AUTH_WAIT_STARTED = None
            return False
    elif bool(st.get("authenticated")) or (
        bool(st.get("api_key_configured")) and not bool(st.get("auth_user_configured"))
    ):
        _SESSION_RESTORE_JF_AUTH_WAIT_STARTED = None
        return False
    if not bool(st.get("auth_user_configured")):
        return False
    now_mono = time.monotonic()
    if _SESSION_RESTORE_JF_AUTH_WAIT_STARTED is None:
        _SESSION_RESTORE_JF_AUTH_WAIT_STARTED = now_mono
    if (now_mono - _SESSION_RESTORE_JF_AUTH_WAIT_STARTED) >= _STARTUP_JELLYFIN_AUTH_WAIT_SEC:
        return False
    return True


def _startup_session_restore_waiting_for_qt_runtime() -> bool:
    """Keep persisted Qt playback pending until its idle runtime is controllable."""
    if not startup_session_restore_pending():
        return False
    if not _qt_shell_backend_enabled():
        return False
    if not _qt_shell_display_stable():
        return True
    if not _idle_qt_shell_enabled():
        return False
    if not _qt_shell_running():
        return True
    telemetry = qt_shell_runtime_telemetry(max_age_sec=3.0)
    if str(telemetry.get("freshness") or "").strip().lower() != "fresh":
        return True
    if telemetry.get("alive") is not True:
        return True
    if (
        telemetry.get("qt_overlay_enabled") is True
        and telemetry.get("qt_overlay_load_ok") is not True
    ):
        return True
    return not bool(str(telemetry.get("control_file") or "").strip())


def _repair_orphan_runtime_playback(props: dict[str, Any] | None = None) -> bool:
    """Stop runtime playback if media is active but RelayTV lost session state."""
    if playback_transitioning() or auto_next_transitioning() or playback_any_intent_loading():
        return False
    if natural_idle_reset_holding():
        return False
    if getattr(state, "SESSION_STATE", "idle") == "closed":
        return False
    try:
        explicit_stop_hold = float(getattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0) or 0.0) > (
            time.time() + 60.0
        )
    except Exception:
        explicit_stop_hold = False
    if explicit_stop_hold:
        return False
    if isinstance(getattr(state, "NOW_PLAYING", None), dict):
        return False

    if not isinstance(props, dict):
        try:
            props = mpv_get_many(["path", "core-idle", "eof-reached"])
        except Exception:
            return False

    path = str(props.get("path") or "").strip()
    core_idle = props.get("core-idle")
    eof_reached = props.get("eof-reached")
    if not path:
        return False
    if core_idle is True:
        return False
    if eof_reached is True:
        return False

    if not MPV_LOCK.acquire(blocking=False):
        return False
    try:
        if (
            playback_transitioning()
            or auto_next_transitioning()
            or playback_any_intent_loading()
            or natural_idle_reset_holding()
            or getattr(state, "SESSION_STATE", "idle") == "closed"
            or isinstance(getattr(state, "NOW_PLAYING", None), dict)
        ):
            return False
        try:
            if float(getattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0) or 0.0) > (
                time.time() + 60.0
            ):
                return False
        except Exception:
            pass
        logger.warning("orphan_runtime_playback_reset path=%s", path)
        try:
            stop_mpv(restart_splash=True)
        except Exception:
            return False
        try:
            state.set_session_state("idle")
        except Exception:
            pass
        try:
            state.set_session_position(None)
        except Exception:
            pass
        try:
            state.set_pause_reason(None)
        except Exception:
            pass
        return True
    finally:
        MPV_LOCK.release()


def natural_idle_reset_holding() -> bool:
    try:
        return float(_NATURAL_IDLE_RESET_UNTIL or 0.0) > time.time()
    except Exception:
        return False


def _session_tracker_tick() -> None:
    """Persist a playback sample, or refresh the remote address while idle."""
    if not _is_playing():
        refresh_drm_idle_qr(periodic=True)
        return
    if str(getattr(state, "SESSION_STATE", "idle") or "idle").strip().lower() == "closed":
        _reset_mpv_up_next_state()
        return
    intent = current_playback_intent()
    pause_revision = state.SESSION_PAUSE_REVISION
    sampled_now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
    sampled_identity = (
        (
            str(sampled_now.get("history_id") or ""),
            sampled_now.get("started"),
            str(sampled_now.get("url") or ""),
        )
        if sampled_now
        else None
    )
    props = mpv_get_many(
        [
            "time-pos",
            "duration",
            "pause",
            "playlist-pos",
            "playlist-count",
            "path",
            "core-idle",
            "eof-reached",
        ]
    )
    # Queue advance owns the decision between consuming a confirmed seamless
    # handoff and retiring it for dequeue/play_item fallback. Do not let this
    # telemetry path consume the queue between the advance path's final sample
    # and its stale-playlist cleanup.
    from . import playback_service

    persist_session = False
    with state.ADVANCE_LOCK:
        if playback_service.pending_playlist_next():
            if playback_intent_current(intent) and playback_service.session_identity(
                sampled_now
            ) == playback_service.session_identity(state.NOW_PLAYING):
                playback_service.reconcile_playlist_next(props)
            return
        consumed = _consume_mpv_queued_next_if_started(props)
        now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
        current_identity = (
            (
                str(now.get("history_id") or ""),
                now.get("started"),
                str(now.get("url") or ""),
            )
            if now
            else None
        )
        if not consumed and sampled_identity != current_identity:
            logger.info("session_tracker_sample_retired reason=playback_changed")
            return
        if not now:
            if _repair_orphan_runtime_playback(props):
                return
            _prime_mpv_up_next_from_queue()
            return
        runtime_path = props.get("path")
        if not isinstance(runtime_path, str) or not runtime_path.strip():
            # A pathless idle heartbeat may include a synthetic zero position.
            path_matches_now = props.get("core-idle") is not True
        else:
            if (
                _playlist_path == (now.get("url"), "")
                and props.get("playlist-pos") == now.get("playlist_pos")
            ):
                remember_playlist_path(now["url"], runtime_path)
            path_matches_now = consumed or _telemetry_matches_active_playback_path(runtime_path, now)
        pos = props.get("time-pos") if path_matches_now else None
        updated = None
        if pos is not None:
            pos_f = float(pos)
            updated = dict(now)
            updated["resume_pos"] = pos_f
            is_plex_conversion = (
                str(now.get("provider") or "").strip().lower() == "plex"
                and str(now.get("plex_stream_mode") or "").strip().lower()
                in {"remux", "transcode"}
            )
            has_known_duration = False
            has_conversion_offset = False
            try:
                has_known_duration = float(now.get("duration_sec") or 0.0) > 0.0
            except (TypeError, ValueError):
                has_known_duration = False
            try:
                has_conversion_offset = float(now.get("_playback_started_pos") or 0.0) > 0.0
            except (TypeError, ValueError):
                has_conversion_offset = False
            if not _is_progressive_postlive_item(now) and not (
                is_plex_conversion and (has_known_duration or has_conversion_offset)
            ):
                try:
                    duration_f = float(props.get("duration"))
                    if duration_f > 0:
                        updated["duration_sec"] = duration_f
                except Exception:
                    pass
        # A pause can land while the sample is in flight, or the tracker can
        # see its mpv effect just before the command records the pause reason.
        with state.SESSION_LOCK:
            if not consumed and (MPV_LOCK.locked() or state.SESSION_PAUSE_REVISION != pause_revision):
                return
            paused = props.get("pause")
            if paused is None:
                paused = state.SESSION_STATE == "paused"
            target_state = "paused" if paused else "playing"
            changed_reason = not paused and state.SESSION_PAUSE_REASON is not None
            if updated is not None:
                previous = state.SESSION_POSITION
                persist_session = (
                    consumed or changed_reason or state.SESSION_STATE != target_state
                    or previous is None or abs(pos_f - float(previous)) >= 0.05
                    or updated.get("duration_sec") != now.get("duration_sec")
                )
                if persist_session:
                    session_update = {
                        "now_playing": updated,
                        "session_position": pos_f,
                        "session_state": target_state,
                    }
                    if not paused:
                        session_update["pause_reason"] = None
                    state.update_session(**session_update, persist=False)
            elif (
                (changed_reason or state.SESSION_STATE != target_state)
                and props.get("core-idle") is not True
                and _telemetry_matches_active_playback_path(runtime_path, now, require_match=True)
            ):
                state.update_session(
                    session_state=target_state,
                    pause_reason=state.SESSION_PAUSE_REASON if paused else None,
                    persist=False,
                )
                persist_session = True
            # Our own sample may have changed both the session and pause revision.
            tracked_now = state.NOW_PLAYING
            pause_revision = state.SESSION_PAUSE_REVISION
    if persist_session or state.session_needs_retry():
        # Retry the current session, never the failed (possibly retired) payload.
        state.persist_session()
    if updated is not None:
        update_history_progress(updated)
        # Serialize only the async enqueue with Stop, Play and Pause.
        with _INTENT_LOCK, state.SESSION_LOCK:
            if (
                intent == _PLAYBACK_INTENT
                and state.NOW_PLAYING is tracked_now
                and state.SESSION_PAUSE_REVISION == pause_revision
            ):
                _emit_plex_timeline_from_now(
                    updated,
                    target_state,
                    position_sec=updated.get("resume_pos"),
                    duration_sec=updated.get("duration_sec"),
                )
    _prime_mpv_up_next_from_queue()


def _session_tracker_worker(stop_event: threading.Event | None = None) -> None:
    """Continuously persist playback position/state so reboots can resume accurately."""
    ev = stop_event if stop_event is not None else threading.Event()
    while not ev.is_set():
        if _worker_wait(ev, 2.0):
            break
        try:
            _session_tracker_tick()
        except Exception:
            continue


def _qt_shell_display_available() -> bool:
    if _drm_qt_enabled():
        from .drm_qt import connected

        try:
            return connected(state.get_settings())
        except (OSError, RuntimeError):
            return False
    qpa_platform = (os.getenv("QT_QPA_PLATFORM") or "").strip().lower()
    if qpa_platform in ("offscreen", "vnc", "minimal"):
        return True
    return bool(_has_x11_display() or _has_wayland_display())


def _qt_shell_boot_grace_remaining() -> float:
    try:
        grace = max(0.0, float(os.getenv("RELAYTV_QT_SHELL_BOOT_GRACE_SEC", "45.0")))
    except Exception:
        grace = 45.0
    if grace <= 0.0:
        return 0.0
    try:
        with open("/proc/uptime", encoding="utf-8") as fh:
            uptime = float((fh.read().strip().split() or ["0"])[0])
    except Exception:
        return 0.0
    return max(0.0, grace - uptime)


def _qt_shell_display_stable(now_mono: float | None = None) -> bool:
    global _QT_SHELL_DISPLAY_READY_MONOTONIC, _QT_SHELL_DISPLAY_READY_WALL
    now = time.monotonic() if now_mono is None else float(now_mono)
    available = _qt_shell_display_available()
    if not available:
        _QT_SHELL_DISPLAY_READY_MONOTONIC = 0.0
        _QT_SHELL_DISPLAY_READY_WALL = 0.0
        _qt_shell_supervisor_set(
            display_socket_available=False,
            display_ready=False,
            display_ready_since=0.0,
        )
        return False
    if _QT_SHELL_DISPLAY_READY_MONOTONIC <= 0.0:
        _QT_SHELL_DISPLAY_READY_MONOTONIC = now
        _QT_SHELL_DISPLAY_READY_WALL = time.time()
    try:
        settle_sec = max(0.0, float(os.getenv("RELAYTV_QT_SHELL_DISPLAY_SETTLE_SEC", "5.0")))
    except Exception:
        settle_sec = 5.0
    if _drm_qt_enabled():
        settle_sec = boot_remaining = 0.0
    else:
        boot_remaining = _qt_shell_boot_grace_remaining()
    stable = (
        boot_remaining <= 0.0
        and (now - float(_QT_SHELL_DISPLAY_READY_MONOTONIC or 0.0)) >= settle_sec
    )
    _qt_shell_supervisor_set(
        display_socket_available=True,
        display_ready=stable,
        display_ready_since=float(_QT_SHELL_DISPLAY_READY_WALL or 0.0),
        display_boot_grace_remaining_sec=float(boot_remaining),
    )
    return stable


def _qt_shell_supervisor_restart_allowed(now_mono: float, reason: str) -> bool:
    cooldown = 20.0
    try:
        cooldown = max(0.0, float(os.getenv("RELAYTV_QT_SHELL_SUPERVISOR_COOLDOWN_SEC", "20.0")))
    except Exception:
        pass
    if _drm_qt_enabled():
        if not _QT_SHELL_SUPERVISOR_LAST_RESTART_MONOTONIC:
            return True
        cooldown = max(5.0, cooldown)
    if (now_mono - float(_QT_SHELL_SUPERVISOR_LAST_RESTART_MONOTONIC or 0.0)) < cooldown:
        _qt_shell_supervisor_set(last_action="cooldown", last_reason=reason)
        return False
    return True


def _qt_shell_supervisor_record_restart(reason: str, action: str) -> None:
    global _QT_SHELL_SUPERVISOR_LAST_RESTART_MONOTONIC
    _QT_SHELL_SUPERVISOR_LAST_RESTART_MONOTONIC = time.monotonic()
    with _QT_SHELL_SUPERVISOR_LOCK:
        count = int(_QT_SHELL_SUPERVISOR_STATE.get("restart_count") or 0) + 1
        _QT_SHELL_SUPERVISOR_STATE.update(
            {
                "last_action": action,
                "last_reason": reason,
                "last_restart_ts": time.time(),
                "restart_count": count,
            }
        )


def _qt_shell_idle_needs_repair(
    telemetry: dict[str, Any], *, now_mono: float | None = None
) -> tuple[bool, str]:
    if not _idle_qt_shell_enabled():
        return False, "idle_visual_surface_disabled"
    if not _qt_shell_running():
        return True, "idle_shell_not_running"
    freshness = str(telemetry.get("freshness") or "missing").strip().lower()
    if freshness != "fresh":
        now = time.monotonic() if now_mono is None else float(now_mono)
        launched = float(_QT_SHELL_LAST_LAUNCH_MONOTONIC or 0.0)
        proc = QT_SHELL_PROC
        proc_pid = getattr(proc, "pid", None) if proc is not None else None
        telemetry_pid = telemetry.get("qt_shell_pid")
        awaiting_first_heartbeat = freshness == "missing" or (
            proc_pid is not None and telemetry_pid != proc_pid
        )
        if (
            awaiting_first_heartbeat
            and launched > 0.0
            and 0.0 <= (now - launched) < _QT_SHELL_IDLE_STARTUP_GRACE_SEC
        ):
            return False, ""
        return True, f"idle_telemetry_{freshness or 'missing'}"
    if telemetry.get("alive") is False:
        return True, "idle_runtime_not_alive"
    if _drm_qt_enabled() and not telemetry.get("mpv_runtime_initialized"):
        return True, "idle_engine_not_initialized"
    if telemetry.get("qt_overlay_enabled") is True and telemetry.get("qt_overlay_load_ok") is False:
        now_ts = time.time()
        try:
            last_recycle_ts = float(telemetry.get("qt_overlay_last_recycle_ts") or 0.0)
        except Exception:
            last_recycle_ts = 0.0
        try:
            last_error_ts = float(telemetry.get("qt_overlay_last_error_ts") or 0.0)
        except Exception:
            last_error_ts = 0.0
        load_failures = telemetry.get("qt_overlay_load_failures")
        if last_recycle_ts > 0.0 and 0.0 <= (now_ts - last_recycle_ts) < _QT_OVERLAY_REPAIR_GRACE_SEC:
            return False, ""
        if (
            isinstance(load_failures, int)
            and not isinstance(load_failures, bool)
            and 0 < load_failures < _QT_OVERLAY_REPAIR_MIN_FAILURES
            and (
                last_error_ts <= 0.0
                or 0.0 <= (now_ts - last_error_ts) < _QT_OVERLAY_REPAIR_GRACE_SEC
            )
        ):
            return False, ""
        return True, "idle_overlay_load_failed"
    return False, ""


def _reset_qt_shell_playback_progress_state() -> None:
    with _QT_SHELL_SUPERVISOR_LOCK:
        _QT_SHELL_PLAYBACK_PROGRESS_STATE.update(
            {
                "identity": None,
                "time_pos": None,
                "changed_monotonic": 0.0,
            }
        )


def _drm_qt_recovery_pending() -> bool:
    """Reserve a lost EGLFS display for the current session's supervisor."""
    return (
        _drm_qt_enabled()
        and _qt_shell_supervisor_enabled()
        and not startup_session_restore_pending()
        and state.SESSION_STATE in ("playing", "paused")
        and isinstance(state.NOW_PLAYING, dict)
    )


def drm_qt_waiting_for_recovery() -> bool:
    """Lost display ownership is not evidence that the current media ended."""
    return _drm_qt_recovery_pending() and not _qt_shell_runtime_startup_ready(max_age_sec=3.0)


def _qt_audio_only(tracks: object) -> bool:
    # mpv deselects a video track when its output fails to initialize. Its
    # presence still calls for repair, unlike cover art on an audio track.
    if not isinstance(tracks, list):
        return False
    audio = False
    for track in tracks:
        if not isinstance(track, dict):
            continue
        if track.get("type") == "video" and not track.get("albumart"):
            return False
        if track.get("type") == "audio" and track.get("selected") is not False:
            audio = True
    return audio


def _qt_shell_active_video_repair_reason(
    telemetry: dict[str, Any], *, now_mono: float | None = None
) -> str:
    if not isinstance(getattr(state, "NOW_PLAYING", None), dict):
        _reset_qt_shell_playback_progress_state()
        return ""
    sess = str(getattr(state, "SESSION_STATE", "idle") or "idle").strip().lower()
    if sess not in ("playing", "paused"):
        _reset_qt_shell_playback_progress_state()
        return ""
    if _drm_qt_recovery_pending():
        if not _qt_shell_running():
            _reset_qt_shell_playback_progress_state()
            return "active_shell_not_running"
        if not _qt_shell_runtime_startup_ready(max_age_sec=3.0):
            _reset_qt_shell_playback_progress_state()
            return "active_telemetry_unavailable"
    if not _is_playing():
        _reset_qt_shell_playback_progress_state()
        return ""
    now = state.NOW_PLAYING
    try:
        grace = max(0.0, float(os.getenv("RELAYTV_QT_SHELL_VIDEO_GRACE_SEC", "8.0")))
    except Exception:
        grace = 8.0
    try:
        started_at = float(now.get("started") or 0.0)
    except Exception:
        started_at = 0.0
    if started_at > 0.0 and (time.time() - started_at) < grace:
        _reset_qt_shell_playback_progress_state()
        return ""
    if not _qt_shell_running():
        _reset_qt_shell_playback_progress_state()
        return "active_shell_not_running"

    freshness = str(telemetry.get("freshness") or "missing").strip().lower()
    if freshness != "fresh":
        _reset_qt_shell_playback_progress_state()
        return f"active_telemetry_{freshness or 'missing'}"

    native_state = _qt_shell_runtime_output_state(max_age_sec=2.0)
    if not isinstance(native_state, dict):
        _reset_qt_shell_playback_progress_state()
        return ""
    if native_state.get("sample_detail") == "subprocess_runtime_ipc_hung":
        # The Qt shell killed its wedged mpv and stayed up; resume this item
        # in place rather than letting the gap read as a natural end.
        _reset_qt_shell_playback_progress_state()
        return "active_mpv_ipc_hung"
    has_video = bool(native_state.get("current_vo"))
    playback_active = bool(native_state.get("playback_active"))
    if native_state.get("sample_detail") == "property_read_degraded" and playback_active:
        has_video = True
    has_audio = bool(native_state.get("current_ao")) or isinstance(native_state.get("aid"), int)
    media_loaded = bool(
        playback_active
        or native_state.get("stream_loaded")
        or native_state.get("playback_started")
        or native_state.get("path")
    )
    if (
        media_loaded
        and has_audio
        and not has_video
        and not _qt_audio_only(native_state.get("track_list"))
    ):
        _reset_qt_shell_playback_progress_state()
        return "active_audio_without_video"

    paused = native_state.get("paused")
    live_status = str(now.get("live_status") or "").strip().lower()
    is_live = bool(now.get("is_live")) or live_status in ("is_live", "live")
    if (
        sess != "playing"
        or paused is not False
        or not playback_active
        or native_state.get("core_idle") is True
        or native_state.get("eof_reached") is True
        or is_live
    ):
        _reset_qt_shell_playback_progress_state()
        return ""

    raw_time_pos = native_state.get("time_pos")
    try:
        time_pos = float(raw_time_pos) if raw_time_pos is not None else None
    except Exception:
        time_pos = None
    if time_pos is None or time_pos < 0.0:
        _reset_qt_shell_playback_progress_state()
        return ""

    raw_duration = native_state.get("duration")
    try:
        duration = float(raw_duration) if raw_duration is not None else None
    except Exception:
        duration = None
    if duration is not None and duration > 0.0 and time_pos >= duration:
        _reset_qt_shell_playback_progress_state()
        return ""

    mono = time.monotonic() if now_mono is None else float(now_mono)
    identity = (
        str(now.get("history_id") or ""),
        now.get("started"),
        str(now.get("url") or ""),
        str(native_state.get("path") or ""),
    )
    with _QT_SHELL_SUPERVISOR_LOCK:
        prev_identity = _QT_SHELL_PLAYBACK_PROGRESS_STATE.get("identity")
        prev_pos_raw = _QT_SHELL_PLAYBACK_PROGRESS_STATE.get("time_pos")
        try:
            prev_pos = float(prev_pos_raw) if prev_pos_raw is not None else None
        except Exception:
            prev_pos = None
        changed_mono = float(_QT_SHELL_PLAYBACK_PROGRESS_STATE.get("changed_monotonic") or 0.0)
        if (
            prev_identity != identity
            or prev_pos is None
            or abs(time_pos - prev_pos) >= _QT_SHELL_PLAYBACK_STALL_EPSILON_SEC
            or changed_mono <= 0.0
        ):
            _QT_SHELL_PLAYBACK_PROGRESS_STATE.update(
                {
                    "identity": identity,
                    "time_pos": time_pos,
                    "changed_monotonic": mono,
                }
            )
            return ""
        if (mono - changed_mono) >= _QT_SHELL_PLAYBACK_STALL_SEC:
            return "active_playback_stalled"
    return ""


def _current_runtime_position() -> float | None:
    for getter in (
        lambda: mpv_get("time-pos"),
        lambda: getattr(state, "SESSION_POSITION", None),
        lambda: (
            (state.NOW_PLAYING or {}).get("resume_pos")
            if isinstance(state.NOW_PLAYING, dict)
            else None
        ),
    ):
        try:
            value = getter()
        except Exception:
            value = None
        try:
            pos = float(value) if value is not None else None
        except Exception:
            pos = None
        if pos is not None and pos >= 0.0:
            return pos
    return None


def _current_runtime_paused() -> bool:
    try:
        paused = mpv_get("pause")
    except Exception:
        paused = None
    if paused is None:
        return str(getattr(state, "SESSION_STATE", "") or "").strip().lower() == "paused"
    return bool(paused)


def _restart_active_qt_shell_playback(reason: str, *, playback_intent: int | None = None) -> bool:
    _reset_qt_shell_playback_progress_state()
    intent = current_playback_intent() if playback_intent is None else playback_intent
    current = state.NOW_PLAYING
    now = dict(current) if isinstance(current, dict) else None
    if not now:
        return False
    identity = tuple(now.get(key) for key in ("history_id", "started", "url"))

    def still_current() -> bool:
        current = state.NOW_PLAYING
        return (
            playback_intent_current(intent)
            and state.SESSION_STATE in ("playing", "paused")
            and isinstance(current, dict)
            and tuple(current.get(key) for key in ("history_id", "started", "url")) == identity
        )

    plex_restart = str(now.get("provider") or "").lower() == "plex" and bool(
        now.get("plex_item_id")
    )
    lifecycle = nullcontext()
    if plex_restart:
        from .integrations import plex_auth, plex_service

        lifecycle = plex_auth.PLEX_LIFECYCLE_LOCK
    prepared_stream = ""
    prepared_relay_stream = ""
    ytdl_restart_kwargs: dict[str, str] = {}
    recovered = False
    try:
        # Match play_item's Plex lifecycle -> MPV -> intent lock order. Keep
        # network resolution outside MPV_LOCK so Stop and newer Play can win.
        with lifecycle:
            if not still_current():
                return False
            pos = _current_runtime_position()
            start_pos = _normalize_start_pos(pos)
            updated = dict(now)
            if plex_restart:
                # Conversion URLs die when their old response closes. Mint a
                # new reference before teardown, at absolute library time.
                updated = plex_service.catalog_service.resolve_playback_item(now, start_pos=pos)
                prepared_stream = str(updated["url"])
                for key in (
                    "_resolved_stream",
                    "_resolved_audio",
                    "_resolved_source_url",
                    "_resolved_at",
                ):
                    updated.pop(key, None)
                stream = prepared_stream
                audio = None
                if updated.get("plex_stream_mode") in ("remux", "transcode"):
                    start_pos = None  # PMS applied the offset; mpv starts at zero.
            else:
                stream = str(
                    now.get("_resolved_stream") or now.get("stream") or now.get("url") or ""
                ).strip()
                audio = str(now.get("_resolved_audio") or now.get("audio") or "").strip() or None
                relay_tok = _relay_token_from_url(stream)
                missing_local_spool = bool(
                    stream.startswith("/") and not os.path.exists(stream)
                )
                if relay_tok or missing_local_spool:
                    upgraded_spool = _upgraded_postlive_spool_path(relay_tok, now)
                    if upgraded_spool:
                        stream = upgraded_spool
                        audio = None
                        updated["_postlive_spool_path"] = upgraded_spool
                        for key in (
                            "_resolved_stream",
                            "_resolved_audio",
                            "_resolved_source_url",
                            "_resolved_at",
                        ):
                            updated.pop(key, None)
                    else:
                        raw_url = str(now.get("url") or "").strip()
                        if not raw_url or bool(_relay_token_from_url(raw_url)):
                            return False
                        for key in (
                            "_resolved_stream",
                            "_resolved_audio",
                            "_resolved_source_url",
                            "_resolved_at",
                        ):
                            updated.pop(key, None)
                        updated.pop("_postlive_spool_path", None)
                        result = resolve_streams(raw_url)
                        if (
                            str(getattr(result, "live_status", "") or "").strip().lower()
                            == "post_live"
                        ):
                            relay_stream = _post_live_relay_source(updated, result)
                            if relay_stream is None:
                                return False
                            prepared_relay_stream = relay_stream
                            stream = relay_stream
                            audio = None
                            pos = None
                            start_pos = None
                        else:
                            stream, audio, ytdl_fmt, ytdl_raw = _resolved_playback_source(
                                updated, raw_url, result
                            )
                            if ytdl_fmt is not None or ytdl_raw is not None:
                                ytdl_restart_kwargs = {
                                    "ytdl_format_override": ytdl_fmt or "",
                                    "ytdl_raw_options_override": ytdl_raw or "",
                                }
            if not stream:
                return False
            with MPV_LOCK:
                if not still_current():
                    return False
                # Pause/resume commands share MPV_LOCK. Sample after slow
                # resolution and preserve that state through the restart.
                paused = _current_runtime_paused()
                _mark_playback_transition(window_sec=8.0)
                headers = _item_http_headers(updated)
                # The watchdog already reaped the child. Keep the responsive
                # Qt shell so recovery does not race a second display startup.
                load_kwargs = dict(ytdl_restart_kwargs)
                if headers:
                    load_kwargs["http_headers"] = headers
                reused_shell = reason == "active_mpv_ipc_hung" and _load_stream_in_existing_mpv(
                    stream, audio_url=audio, start_pos=start_pos, pause=paused, **load_kwargs
                )
                if reused_shell:
                    _set_mpv_process_start_option_active(_normalize_start_pos(start_pos) is not None)
                else:
                    if not still_current():
                        return False
                    if _drm_qt_enabled():
                        if reason.startswith("active_telemetry_"):
                            if _qt_shell_runtime_startup_ready(max_age_sec=3.0):
                                return False
                            _stop_qt_shell()
                        load_kwargs["pause"] = paused
                    start_mpv(stream, audio_url=audio, start_pos=start_pos, **load_kwargs)
                # Stop retires intents before waiting for MPV_LOCK. Never
                # publish the captured item over that terminal transition.
                if not playback_intent_current(intent):
                    return False
                if paused and not reused_shell and not _drm_qt_enabled():
                    try:
                        mpv_set("pause", True)
                    except Exception:
                        pass
                with _INTENT_LOCK:
                    if intent != _PLAYBACK_INTENT:
                        return False
                    updated["stream"] = stream
                    updated["audio"] = audio
                    updated["mode"] = "supervisor_recover"
                    updated["started"] = int(time.time())
                    if pos is not None:
                        updated["resume_pos"] = float(pos)
                        updated["_playback_started_pos"] = float(pos)
                    session_kwargs: dict[str, Any] = {
                        "now_playing": updated,
                        "session_state": "paused" if paused else "playing",
                        "new_control": True,
                        "persist": False,
                    }
                    if pos is not None:
                        session_kwargs["session_position"] = float(pos)
                    state.update_session(**session_kwargs)
                    recovered = True
        if recovered:
            state.persist_session()
        if prepared_relay_stream and recovered:
            _arm_post_live_relay_upgrade(prepared_relay_stream)
        logger.warning("qt_shell_supervisor_restarted_active_playback reason=%s", reason)
        return True
    except Exception as exc:
        logger.warning("qt_shell_supervisor_active_repair_failed reason=%s error=%s", reason, exc)
        _qt_shell_supervisor_set(last_action="repair_failed", last_reason=reason)
        return False
    finally:
        if prepared_stream and not recovered:
            plex_service.stop_transcode_stream(prepared_stream)
        if prepared_relay_stream and not recovered:
            tok = _relay_token_from_url(prepared_relay_stream)
            if tok:
                try:
                    postlive_relay.close_session(tok, reason="supervisor restart aborted")
                except Exception:
                    pass


def _repair_idle_qt_shell(reason: str) -> bool:
    global _QT_SHELL_SUPERVISOR_LAST_RESTART_MONOTONIC
    if not MPV_LOCK.acquire(blocking=False):
        return False
    try:
        if (
            playback_transitioning()
            or auto_next_transitioning()
            or playback_any_intent_loading()
            or _is_playing()
            or not _idle_qt_shell_enabled()
        ):
            return False
        if _drm_qt_enabled():
            # The worker sampled telemetry before acquiring MPV_LOCK. An
            # idle request may have started a healthy owner in the meantime.
            if _drm_qt_recovery_pending() or not _qt_shell_supervisor_restart_allowed(
                time.monotonic(), reason
            ):
                return False
        if _qt_shell_running():
            _stop_qt_shell()
        ensure_qt_shell_idle(force=True)
        if _drm_qt_enabled() and not _qt_shell_running():
            return False
        logger.warning("qt_shell_supervisor_restarted_idle_shell reason=%s", reason)
        return True
    except Exception as exc:
        if _drm_qt_enabled():
            _QT_SHELL_SUPERVISOR_LAST_RESTART_MONOTONIC = time.monotonic()
        logger.warning("qt_shell_supervisor_idle_repair_failed reason=%s error=%s", reason, exc)
        _qt_shell_supervisor_set(last_action="repair_failed", last_reason=reason)
        return False
    finally:
        MPV_LOCK.release()


def _qt_shell_supervisor_tick(now_mono: float | None = None) -> bool:
    global _QT_SHELL_SUPERVISOR_LAST_RESTART_MONOTONIC
    # Retire a dead child's credentials even when repair is deferred or disabled.
    _qt_shell_running()
    if not _qt_shell_supervisor_enabled():
        _qt_shell_supervisor_set(
            enabled=False,
            running=bool(_QT_SHELL_SUPERVISOR_THREAD_STARTED),
            last_action="disabled",
        )
        return False
    _qt_shell_supervisor_set(
        enabled=True,
        running=bool(_QT_SHELL_SUPERVISOR_THREAD_STARTED),
        last_check_ts=time.time(),
    )
    if not _qt_shell_backend_enabled() or _qt_runtime_uses_external_mpv():
        _qt_shell_supervisor_set(last_action="skipped", last_reason="qt_backend_inactive")
        return False
    now = time.monotonic() if now_mono is None else float(now_mono)
    if not _qt_shell_display_stable(now):
        _qt_shell_supervisor_set(last_action="waiting", last_reason="display_not_stable")
        return False
    if playback_transitioning() or auto_next_transitioning() or playback_any_intent_loading():
        _reset_qt_shell_playback_progress_state()
        _qt_shell_supervisor_set(last_action="skipped", last_reason="playback_transition")
        return False

    intent = current_playback_intent()
    telemetry = qt_shell_runtime_telemetry(max_age_sec=3.0)
    active_reason = _qt_shell_active_video_repair_reason(telemetry, now_mono=now)
    if active_reason:
        if not _qt_shell_supervisor_restart_allowed(now, active_reason):
            return False
        if _restart_active_qt_shell_playback(active_reason, playback_intent=intent):
            _qt_shell_supervisor_record_restart(active_reason, "restarted_active_playback")
            return True
        if _drm_qt_enabled():
            _QT_SHELL_SUPERVISOR_LAST_RESTART_MONOTONIC = time.monotonic()
        return False

    if not _is_playing():
        idle_needs_repair, idle_reason = _qt_shell_idle_needs_repair(telemetry, now_mono=now)
        if idle_needs_repair:
            if not _qt_shell_supervisor_restart_allowed(now, idle_reason):
                return False
            if _repair_idle_qt_shell(idle_reason):
                _qt_shell_supervisor_record_restart(idle_reason, "restarted_idle_shell")
                return True
            return False

    _qt_shell_supervisor_set(last_action="ok", last_reason="")
    return False


def _qt_shell_supervisor_worker(stop_event: threading.Event | None = None) -> None:
    ev = stop_event if stop_event is not None else threading.Event()
    while not ev.is_set():
        try:
            interval = max(0.5, float(os.getenv("RELAYTV_QT_SHELL_SUPERVISOR_INTERVAL", "3.0")))
        except Exception:
            interval = 3.0
        if _worker_wait(ev, interval):
            break
        try:
            _qt_shell_supervisor_tick()
        except Exception as exc:
            logger.warning("qt_shell_supervisor_tick_failed error=%s", exc)


def _qt_audio_watchdog_tick(now_ts: float | None = None) -> bool:
    """Best-effort periodic audio recovery for Qt runtime playback."""
    global _QT_AUDIO_RECOVERY_LAST_TS
    if not _qt_shell_backend_enabled():
        return False
    if playback_transitioning() or auto_next_transitioning():
        return False
    if not _is_playing():
        return False
    settings = getattr(state, "get_settings", lambda: {})()
    if _audio_device_explicitly_configured(settings):
        return False
    if _audio_output_ready():
        return False

    now = float(now_ts) if now_ts is not None else time.monotonic()
    try:
        cooldown = max(0.0, float(os.getenv("RELAYTV_QT_AUDIO_RECOVERY_COOLDOWN", "8")))
    except Exception:
        cooldown = 8.0
    if (now - float(_QT_AUDIO_RECOVERY_LAST_TS)) < cooldown:
        return False

    _recover_audio_output_if_needed(settings)
    _QT_AUDIO_RECOVERY_LAST_TS = now
    return True


def _qt_audio_watchdog_worker(stop_event: threading.Event | None = None) -> None:
    ev = stop_event if stop_event is not None else threading.Event()
    while not ev.is_set():
        try:
            interval = max(0.25, float(os.getenv("RELAYTV_QT_AUDIO_WATCHDOG_INTERVAL", "2.0")))
        except Exception:
            interval = 2.0
        if _worker_wait(ev, interval):
            break
        try:
            _qt_audio_watchdog_tick()
        except Exception:
            continue


def start_qt_audio_watchdog_worker() -> None:
    global _QT_AUDIO_WATCHDOG_THREAD_STARTED, _QT_AUDIO_WATCHDOG_THREAD, _QT_AUDIO_WATCHDOG_STOP_EVENT
    with _QT_AUDIO_WATCHDOG_THREAD_LOCK:
        if _QT_AUDIO_WATCHDOG_THREAD_STARTED:
            return
        stop_ev = threading.Event()
        thread = threading.Thread(
            target=_qt_audio_watchdog_worker,
            args=(stop_ev,),
            name="relaytv-qt-audio-watchdog",
            daemon=True,
        )
        _QT_AUDIO_WATCHDOG_STOP_EVENT = stop_ev
        _QT_AUDIO_WATCHDOG_THREAD = thread
        _QT_AUDIO_WATCHDOG_THREAD_STARTED = True
        thread.start()


def start_qt_shell_supervisor_worker() -> None:
    global _QT_SHELL_SUPERVISOR_THREAD_STARTED, _QT_SHELL_SUPERVISOR_THREAD, _QT_SHELL_SUPERVISOR_STOP_EVENT
    with _QT_SHELL_SUPERVISOR_THREAD_LOCK:
        if _QT_SHELL_SUPERVISOR_THREAD_STARTED:
            return
        stop_ev = threading.Event()
        thread = threading.Thread(
            target=_qt_shell_supervisor_worker,
            args=(stop_ev,),
            name="relaytv-qt-shell-supervisor",
            daemon=True,
        )
        _QT_SHELL_SUPERVISOR_STOP_EVENT = stop_ev
        _QT_SHELL_SUPERVISOR_THREAD = thread
        _QT_SHELL_SUPERVISOR_THREAD_STARTED = True
        _qt_shell_supervisor_set(running=True)
        thread.start()


def start_autoplay_worker() -> None:
    global _AUTOPLAY_THREAD_STARTED, _AUTOPLAY_THREAD, _AUTOPLAY_STOP_EVENT
    with _AUTOPLAY_THREAD_LOCK:
        if _AUTOPLAY_THREAD_STARTED:
            return
        stop_ev = threading.Event()
        thread = threading.Thread(
            target=_autoplay_next_worker,
            args=(stop_ev,),
            name="relaytv-autoplay",
            daemon=True,
        )
        _AUTOPLAY_STOP_EVENT = stop_ev
        _AUTOPLAY_THREAD = thread
        _AUTOPLAY_THREAD_STARTED = True
        thread.start()


def start_session_tracker_worker() -> None:
    global _SESSION_TRACKER_THREAD_STARTED, _SESSION_TRACKER_THREAD, _SESSION_TRACKER_STOP_EVENT
    with _SESSION_TRACKER_THREAD_LOCK:
        if _SESSION_TRACKER_THREAD_STARTED:
            return
        stop_ev = threading.Event()
        thread = threading.Thread(
            target=_session_tracker_worker,
            args=(stop_ev,),
            name="relaytv-session-tracker",
            daemon=True,
        )
        _SESSION_TRACKER_STOP_EVENT = stop_ev
        _SESSION_TRACKER_THREAD = thread
        _SESSION_TRACKER_THREAD_STARTED = True
        thread.start()


def stop_background_workers(timeout: float = 2.0) -> None:
    """Signal all background player workers to exit and join them.

    Each worker keeps a private reference to its generation's stop Event so
    restarting workers after a stop never un-signals a still-draining thread.
    """
    global _AUTOPLAY_THREAD_STARTED, _AUTOPLAY_THREAD, _AUTOPLAY_STOP_EVENT
    global _SESSION_TRACKER_THREAD_STARTED, _SESSION_TRACKER_THREAD, _SESSION_TRACKER_STOP_EVENT
    global _QT_AUDIO_WATCHDOG_THREAD_STARTED, _QT_AUDIO_WATCHDOG_THREAD, _QT_AUDIO_WATCHDOG_STOP_EVENT
    global _QT_SHELL_SUPERVISOR_THREAD_STARTED, _QT_SHELL_SUPERVISOR_THREAD, _QT_SHELL_SUPERVISOR_STOP_EVENT

    threads: list[threading.Thread] = []
    _cancel_natural_idle_ensure_timer()

    with _AUTOPLAY_THREAD_LOCK:
        if _AUTOPLAY_STOP_EVENT is not None:
            _AUTOPLAY_STOP_EVENT.set()
        if _AUTOPLAY_THREAD is not None:
            threads.append(_AUTOPLAY_THREAD)
        _AUTOPLAY_STOP_EVENT = None
        _AUTOPLAY_THREAD = None
        _AUTOPLAY_THREAD_STARTED = False

    with _SESSION_TRACKER_THREAD_LOCK:
        if _SESSION_TRACKER_STOP_EVENT is not None:
            _SESSION_TRACKER_STOP_EVENT.set()
        if _SESSION_TRACKER_THREAD is not None:
            threads.append(_SESSION_TRACKER_THREAD)
        _SESSION_TRACKER_STOP_EVENT = None
        _SESSION_TRACKER_THREAD = None
        _SESSION_TRACKER_THREAD_STARTED = False

    with _QT_AUDIO_WATCHDOG_THREAD_LOCK:
        if _QT_AUDIO_WATCHDOG_STOP_EVENT is not None:
            _QT_AUDIO_WATCHDOG_STOP_EVENT.set()
        if _QT_AUDIO_WATCHDOG_THREAD is not None:
            threads.append(_QT_AUDIO_WATCHDOG_THREAD)
        _QT_AUDIO_WATCHDOG_STOP_EVENT = None
        _QT_AUDIO_WATCHDOG_THREAD = None
        _QT_AUDIO_WATCHDOG_THREAD_STARTED = False

    with _QT_SHELL_SUPERVISOR_THREAD_LOCK:
        if _QT_SHELL_SUPERVISOR_STOP_EVENT is not None:
            _QT_SHELL_SUPERVISOR_STOP_EVENT.set()
        if _QT_SHELL_SUPERVISOR_THREAD is not None:
            threads.append(_QT_SHELL_SUPERVISOR_THREAD)
        _QT_SHELL_SUPERVISOR_STOP_EVENT = None
        _QT_SHELL_SUPERVISOR_THREAD = None
        _QT_SHELL_SUPERVISOR_THREAD_STARTED = False
        _qt_shell_supervisor_set(running=False)

    deadline = time.monotonic() + max(0.0, float(timeout))
    current_thread = threading.current_thread()
    for thread in threads:
        if thread is current_thread or not thread.is_alive():
            continue
        remaining = max(0.0, deadline - time.monotonic())
        thread.join(timeout=remaining)
    _cancel_natural_idle_ensure_timer()


def restart_current(apply_mode: str | None = None) -> dict | None:
    """Restart current playback to apply settings. Best-effort."""
    global _PLAYBACK_INTENT
    prepared_relay_stream = ""
    relay_handed_off = False
    handoff_intent: int | None = None
    try:
        with _INTENT_LOCK:
            expected_intent = _PLAYBACK_INTENT
            sess = str(getattr(state, "SESSION_STATE", "idle") or "idle").strip().lower()
            raw_now = state.NOW_PLAYING
            current = dict(raw_now) if isinstance(raw_now, dict) else None
        if sess not in ("playing", "paused") or not current:
            return None
        identity = tuple(current.get(k) for k in ("history_id", "started", "url"))
        inp = (current.get("input") or current.get("url") or "").strip()
        provider = str(current.get("provider") or "").strip().lower()
        plex_restart = provider == "plex" and bool(str(current.get("plex_item_id") or "").strip())
        iptv_sid = str(current.get("iptv_source_id") or "").strip()
        iptv_cid = str(current.get("iptv_channel_id") or "").strip()
        iptv_restart = provider == "iptv" or bool(iptv_sid and iptv_cid)
        if not inp and not plex_restart and not (iptv_sid and iptv_cid):
            return None
        target: object = inp
        if plex_restart:
            # Plex's loopback stream URL belongs to the current direct relay or
            # transcode session. Replaying it after stop_mpv either loses the
            # Plex identity or races the old response's cleanup and returns a
            # 404. Keep the durable encrypted catalog references and let
            # play_item resolve a fresh stream before replacing the old one.
            target = dict(current)
            plex_sentinel = media_identity.build_plex_sentinel_url()
            target["input"] = plex_sentinel
            target["url"] = plex_sentinel
            for key in (
                "stream",
                "audio",
                "http_headers",
                "_resolved_source_url",
                "_resolved_stream",
                "_resolved_audio",
                "_resolved_at",
            ):
                target.pop(key, None)
        elif iptv_restart:
            target = dict(current)
            target["provider"] = "iptv"
            if iptv_sid and iptv_cid:
                target["iptv_source_id"] = iptv_sid
                target["iptv_channel_id"] = iptv_cid
                if not str(target.get("url") or "").strip():
                    target["url"] = media_identity.build_iptv_sentinel_url(iptv_sid, iptv_cid)
            else:
                target["url"] = inp
            target["title"] = str(current.get("title") or inp or "IPTV channel")
            for key in (
                "stream",
                "audio",
                "_resolved_source_url",
                "_resolved_stream",
                "_resolved_audio",
                "_resolved_at",
            ):
                target.pop(key, None)
        if not iptv_restart and is_youtube_url(inp):
            # Resolve before stopping anything: a failed resolve (e.g. a
            # YouTube bot check right after cookies were removed) must leave
            # current playback running instead of tearing it down to idle.
            item: dict[str, Any] = {"url": inp}
            for key in ("title", "thumbnail"):
                val = current.get(key)
                if val:
                    item[key] = val
            try:
                with resolve_cancel_scope(lambda: not playback_intent_current(expected_intent)):
                    result = resolve_streams(inp)
            except ResolverCancelledError:
                logger.info("restart_current_cancelled_superseded")
                return None
            except Exception as resolve_exc:
                if not playback_intent_current(expected_intent):
                    return None
                if isinstance(resolve_exc, YouTubePostLiveProcessingError):
                    _notify_post_live_processing(item)
                    logger.info(
                        "restart_current_skipped_post_live_processing title=%s",
                        str(item.get("title") or inp)[:120],
                    )
                    return None
                if isinstance(resolve_exc, YouTubeUpcomingError):
                    label = str(item.get("title") or inp)
                    reason = getattr(resolve_exc, "reason", "") or _player_tv_t(
                        "tv.toast.reason_upcoming"
                    )
                    _notify_warn_toast(
                        _player_tv_t(
                            "tv.toast.settings_not_applied_reason",
                            reason=reason,
                            title=label,
                        )
                    )
                    return None
                if isinstance(resolve_exc, YouTubeBotCheckError):
                    label = str(item.get("title") or inp)
                    _notify_bot_check_toast(
                        _player_tv_t("tv.toast.settings_not_applied_bot_check", title=label)
                    )
                logger.warning("restart_current_resolve_failed error=%s", resolve_exc)
                return None
            if not playback_intent_current(expected_intent):
                return None
            if str(getattr(result, "live_status", "") or "").strip().lower() == "post_live":
                # Spawn the relay session BEFORE stopping playback, same
                # principle as resolving first: if the relay is disabled or
                # its pipeline cannot start, keep whatever is currently
                # playing instead of tearing it down for nothing. play_item
                # consumes the prepared session without re-resolving. The
                # relayed replay starts from the beginning, not the
                # captured position.
                relay_stream = _post_live_relay_source(item, result)
                if relay_stream is None:
                    if not playback_intent_current(expected_intent):
                        return None
                    _notify_post_live_processing(item)
                    logger.info(
                        "restart_current_skipped_post_live_processing title=%s",
                        str(item.get("title") or inp)[:120],
                    )
                    return None
                prepared_relay_stream = relay_stream
                item["_prepared_post_live_relay"] = {"stream": relay_stream}
            else:
                _stream, _audio, ytdl_format, ytdl_raw = _resolved_playback_source(
                    item, inp, result
                )
                if ytdl_format is not None or ytdl_raw is not None:
                    item["_transient_mpv_ytdl_handoff"] = {
                        "format": ytdl_format or "",
                        "raw_options": ytdl_raw or "",
                    }
            target = item

        # Fence teardown, video-mode mutation, and handoff claim against any
        # concurrent Stop/Close or newer Play that arrived during resolution.
        pos = None
        was_paused = False
        saved_pause_reason: str | None = None
        normalized_apply_mode = (
            normalize_video_mode(apply_mode, strict=False)
            if apply_mode is not None and str(apply_mode).strip()
            else None
        )
        from . import playback_service

        with MPV_LOCK:
            with _INTENT_LOCK:
                cur_now = state.NOW_PLAYING
                cur_sess = str(getattr(state, "SESSION_STATE", "idle") or "idle").strip().lower()
                still_owned = (
                    expected_intent == _PLAYBACK_INTENT
                    and cur_sess in ("playing", "paused")
                    and isinstance(cur_now, dict)
                    and tuple(cur_now.get(k) for k in ("history_id", "started", "url")) == identity
                )
                if not still_owned:
                    return None
                _PLAYBACK_INTENT += 1
                handoff_intent = _PLAYBACK_INTENT
            runtime_playing = is_playing()
            runtime_paused = False
            if runtime_playing:
                try:
                    runtime_paused = mpv_get("pause") is True
                except Exception:
                    runtime_paused = False
            was_paused = (cur_sess == "paused") or runtime_paused
            if was_paused:
                saved_pause_reason = state.get_pause_reason()
            # capture position if possible (skip live RTSP feeds so restart joins live edge)
            if media_identity.provider_allows_start_pos(
                provider
            ) and media_identity.provider_allows_start_pos(provider_from_url(inp)):
                try:
                    if runtime_playing:
                        pos = mpv_get("time-pos")
                except Exception:
                    pos = None
            _mark_playback_transition(window_sec=15.0)
            playback_service.suppress_auto_next(15.0, extend_only=True)
            if not plex_restart and not _drm_qt_enabled():
                stop_mpv(restart_splash=False)
            # Use settings-driven video mode by default; apply_mode can force x11/drm.
            if normalized_apply_mode:
                if not playback_intent_current(handoff_intent):
                    return None
                runtime_config.set_value("RELAYTV_VIDEO_MODE", normalized_apply_mode)

        if not playback_intent_current(handoff_intent):
            return None
        play_kwargs: dict[str, Any] = {
            "use_resolver": not iptv_restart,
            "cec": None,
            "clear_queue": False,
            "mode": "resume",
            "start_pos": (float(pos) if pos is not None else None),
            "playback_intent": handoff_intent,
            "raise_on_superseded": True,
        }
        if normalized_apply_mode:
            play_kwargs["video_mode"] = normalized_apply_mode
        if was_paused and _drm_qt_enabled():
            play_kwargs["pause"] = True
        try:
            now = play_item(target, **play_kwargs)
        except _PlaybackSuperseded:
            logger.info("restart_current_superseded_on_handoff intent=%d", handoff_intent)
            return None
        relay_handed_off = True
        if was_paused and handoff_intent is not None:
            paused_restored = False

            def _restore_restart_pause() -> None:
                nonlocal paused_restored
                try:
                    mpv_set("pause", True)
                except Exception:
                    return
                playback_service._record_paused(
                    True,
                    reason=saved_pause_reason,
                    persist=False,
                )
                paused_restored = True

            apply_playback_intent(handoff_intent, _restore_restart_pause)
            if paused_restored:
                state.persist_session()
                _emit_plex_timeline_from_now(
                    now if isinstance(now, dict) else state.NOW_PLAYING,
                    "paused",
                )
        return now
    except Exception as e:
        logger.warning("restart_current_failed error=%s", e)
        return None
    finally:
        if prepared_relay_stream and not relay_handed_off:
            with _INTENT_LOCK:
                published_this_handoff = (
                    handoff_intent is not None
                    and _PLAYBACK_PUBLISHED_INTENT == handoff_intent
                )
            if not published_this_handoff:
                tok = _relay_token_from_url(prepared_relay_stream)
                if tok:
                    try:
                        postlive_relay.close_session(tok, reason="restart_current superseded")
                    except Exception:
                        pass
