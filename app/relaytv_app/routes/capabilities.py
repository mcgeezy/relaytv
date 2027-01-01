# SPDX-License-Identifier: GPL-3.0-only
"""Runtime and notification capabilities endpoints and mode inspection helpers."""

from __future__ import annotations

from functools import cached_property
import os
import re

from fastapi import APIRouter

from .. import drm_qt, player, public_media, resolver, state, video_profile
from ..config import runtime_config
from ..realtime import OVERLAY_CHANNEL, realtime_hub
from ._shared import _env_choice, _routes_seam

router = APIRouter()
_default_idle_notifications = player.idle_notifications_enabled
_default_profile = video_profile.get_profile


def _qt_shell_runtime_running() -> bool:
    try:
        return bool(getattr(player, "_qt_shell_running", lambda: False)())
    except Exception:
        return False


class _CapabilitySample:
    """One request's probes, shared by runtime and notification policy."""

    def __init__(self, settings=None):
        self.settings = state.get_settings() if settings is None else settings

    @cached_property
    def qt_running(self):
        return _routes_seam("_qt_shell_runtime_running", _qt_shell_runtime_running)()

    @cached_property
    def displays(self):
        return _probe_displays()

    @cached_property
    def display_available(self):
        fn = _routes_seam("_display_session_available", _display_session_available)
        return fn(self) if fn is _display_session_available else fn()

    @cached_property
    def x11_mode(self):
        fn = _routes_seam("_x11_mode_notifications", _x11_mode_notifications)
        return fn(self) if fn is _x11_mode_notifications else fn()

    @cached_property
    def profile(self):
        try:
            fn = video_profile.get_profile
            if fn is _default_profile:
                return fn(settings_snapshot=self.settings)
            return dict(fn() or {})
        except Exception:
            return {}

    @cached_property
    def idle_notifications(self):
        fn = _routes_seam("_idle_notifications_enabled_for_player", _idle_notifications_enabled_for_player)
        return fn(self.settings) if fn is _idle_notifications_enabled_for_player else fn()


def _overlay_prefers_native_qt_toast(image_url: str | None = None, *, sample=None) -> bool:
    sample = sample or _CapabilitySample()
    if not sample.qt_running:
        return False
    override = _env_choice("RELAYTV_QT_NATIVE_TOASTS")
    if override is not None:
        return bool(override)
    overlay_enabled = _env_choice("RELAYTV_QT_OVERLAY_ENABLED")
    if overlay_enabled is None:
        overlay_enabled = True
    if overlay_enabled:
        return False
    try:
        profile = sample.profile
        return str(profile.get("decode_profile") or "").strip().lower() == "arm_safe"
    except Exception:
        return False


def _x11_mode_notifications(sample=None) -> bool:
    if (os.getenv("RELAYTV_X11_OVERLAY") or "0").strip().lower() in ("1", "true", "yes", "on"):
        return True

    env_mode = (
        (
            runtime_config.snapshot().raw("RELAYTV_VIDEO_MODE", "")
            or os.getenv("RELAYTV_MODE", "")
            or ""
        )
        .strip()
        .lower()
    )
    sample = sample or _CapabilitySample()
    mode = env_mode or str(sample.settings.get("video_mode") or "").strip().lower()
    if mode == "x11":
        return True
    if mode == "drm":
        return False

    # auto/unknown: rely on DISPLAY first; XDG_SESSION_TYPE can be blank in containers.
    xdg = os.getenv("XDG_SESSION_TYPE", "").strip().lower()
    if xdg == "wayland":
        return False
    return sample.displays[0]


def _host_session_type() -> str:
    return (
        (os.getenv("RELAYTV_HOST_SESSION_TYPE") or os.getenv("XDG_SESSION_TYPE") or "")
        .strip()
        .lower()
    )


def _probe_displays() -> tuple[bool, bool]:
    try:
        has_x11 = bool(
            getattr(
                player, "_has_x11_display", lambda: bool((os.getenv("DISPLAY") or "").strip())
            )()
        )
    except Exception:
        has_x11 = bool((os.getenv("DISPLAY") or "").strip())
    try:
        has_wayland = bool(
            getattr(
                player,
                "_has_wayland_display",
                lambda: bool((os.getenv("WAYLAND_DISPLAY") or "").strip()),
            )()
        )
    except Exception:
        has_wayland = bool((os.getenv("WAYLAND_DISPLAY") or "").strip())
    return has_x11, has_wayland


def _display_session_available(sample=None) -> bool:
    has_x11, has_wayland = sample.displays if sample else _probe_displays()
    if has_x11 or has_wayland:
        return True
    # Permissive fallback for CI/tests/containerized sessions where socket
    # probes can be unavailable but session env signals are authoritative.
    if (os.getenv("DISPLAY") or "").strip():
        return True
    if (os.getenv("WAYLAND_DISPLAY") or "").strip():
        return True
    return _host_session_type() in ("x11", "wayland")


def _overlay_only_notifications_mode() -> bool:
    return _routes_seam("_x11_mode_notifications", _x11_mode_notifications)() or _routes_seam(
        "_qt_shell_runtime_running", _qt_shell_runtime_running
    )()


def _headless_runtime() -> bool:
    return _visual_runtime_mode() == "headless"


def _visual_runtime_mode(sample=None) -> str:
    """Runtime visual mode: drm | qt_shell | x11_display | wayland_display | headless."""
    if player.drm_notification_mode():
        return "drm"
    sample = sample or _CapabilitySample()
    if drm_qt.enabled() or sample.qt_running:
        return "qt_shell"
    has_x11, has_wayland = sample.displays
    if has_wayland and not has_x11:
        return "wayland_display"
    if has_x11:
        return "x11_display"
    if _host_session_type() == "wayland":
        return "wayland_display"
    if sample.display_available:
        return "x11_display"
    return "headless"


def _idle_dashboard_enabled_for_player() -> bool:
    try:
        return bool(getattr(player, "_idle_dashboard_enabled", lambda: True)())
    except Exception:
        return True


def _idle_notifications_enabled_for_player(settings=None) -> bool:
    try:
        fn = player.idle_notifications_enabled
        if settings is not None and fn is _default_idle_notifications:
            return bool(fn(settings))
        return bool(fn())
    except Exception:
        return True


def _idle_visual_surface_enabled_for_player() -> bool:
    try:
        return bool(getattr(player, "idle_visual_surface_enabled", lambda: True)())
    except Exception:
        return _routes_seam(
            "_idle_dashboard_enabled_for_player", _idle_dashboard_enabled_for_player
        )() or _routes_seam(
            "_idle_notifications_enabled_for_player", _idle_notifications_enabled_for_player
        )()


def _native_qt_notification_runtime_enabled(sample=None) -> bool:
    try:
        fn = _routes_seam("_overlay_prefers_native_qt_toast", _overlay_prefers_native_qt_toast)
        return fn(None, sample=sample) if fn is _overlay_prefers_native_qt_toast else fn(None)
    except Exception:
        return False


def _notification_strategy(visual_mode: str | None = None, *, sample=None) -> str:
    visual_mode = visual_mode or _visual_runtime_mode(sample)
    if visual_mode == "drm":
        return "mpv_osd"
    if visual_mode == "headless":
        return "headless"
    if _native_qt_notification_runtime_enabled(sample):
        return "native_qt"
    return "overlay"


def _drm_qt_overlay_unavailable(sample=None) -> str | None:
    if not drm_qt.enabled():
        return None
    sample = sample or _CapabilitySample()
    if not sample.qt_running:
        return "qt_shell_unavailable"
    if state.SESSION_STATE not in (
        "playing", "paused"
    ) and not sample.idle_notifications:
        return "idle_notifications_disabled"
    return None


def _notifications_available(strategy: str | None = None, *, sample=None) -> tuple[bool, str]:
    strategy = strategy or _notification_strategy()
    if strategy == "headless":
        return False, "headless_runtime"
    if strategy == "mpv_osd" and not player.drm_notification_ready():
        return False, "mpv_osd_unavailable"
    if strategy == "overlay" and (reason := _drm_qt_overlay_unavailable(sample)):
        return False, reason
    return True, strategy


def _native_qt_overlay_compat_metadata() -> dict[str, object]:
    native_idle_override = _env_choice("RELAYTV_QT_NATIVE_IDLE")
    native_toasts_override = _env_choice("RELAYTV_QT_NATIVE_TOASTS")
    return {
        "native_qt_idle_deprecated": True,
        "native_qt_idle_status": "override_only",
        "native_qt_idle_override_enabled": bool(native_idle_override),
        "native_qt_toasts_deprecated": True,
        "native_qt_toasts_status": "override_only",
        "native_qt_toasts_override_enabled": bool(native_toasts_override),
    }


def _notification_capabilities(sample=None) -> dict:
    sample = sample or _CapabilitySample()
    visual_runtime_mode = _visual_runtime_mode(sample)
    strategy = _notification_strategy(visual_runtime_mode, sample=sample)
    available, reason = _notifications_available(strategy, sample=sample)
    subscribers = realtime_hub.subscriber_count(OVERLAY_CHANNEL)
    overlay_info = (
        state.get_overlay_delivery_state_info()
        if hasattr(state, "get_overlay_delivery_state_info")
        else {}
    )
    if hasattr(state, "update_overlay_delivery_state"):
        overlay_state = str(overlay_info.get("overlay_delivery_state") or "")
        overlay_age = overlay_info.get("overlay_delivery_last_client_event_age_sec")
        if strategy == "mpv_osd":
            overlay_info = state.update_overlay_delivery_state(
                "connected" if available else "disconnected",
                reason,
                client_event="server",
                client_reason=reason,
            )
        elif not available:
            overlay_info = state.update_overlay_delivery_state(
                "headless" if strategy == "headless" else "disconnected",
                reason,
                client_event="server",
                client_reason=reason
            )
        elif strategy == "native_qt":
            overlay_info = state.update_overlay_delivery_state(
                "connected",
                "native_qt_ready",
                client_event="server",
                client_reason="native_qt_ready",
            )
        elif subscribers <= 0:
            overlay_info = state.update_overlay_delivery_state(
                "disconnected",
                "no_subscribers",
                client_event="server",
                client_reason="no_subscribers",
            )
        elif (
            isinstance(overlay_age, (int, float))
            and overlay_age > 35.0
            and overlay_state in ("connected", "displaying", "draining")
        ):
            overlay_info = state.update_overlay_delivery_state(
                "stale",
                "client_heartbeat_missing",
                client_event="server",
                client_reason="client_heartbeat_missing",
            )
        elif overlay_state in ("", "disconnected", "headless"):
            overlay_info = state.update_overlay_delivery_state(
                "connected",
                "subscriber_connected",
                client_event="server",
                client_reason="subscriber_connected",
            )
    return {
        "visual_runtime_mode": visual_runtime_mode,
        "notification_strategy": strategy,
        "idle_notifications_enabled": sample.idle_notifications,
        "notifications_available": available,
        "notifications_reason": reason,
        "overlay_subscribers": max(0, int(subscribers)),
        "notifications_deliverable": available and (strategy != "overlay" or subscribers > 0),
        "headless_runtime": strategy == "headless",
        "overlay_only_notifications": strategy != "mpv_osd" and (sample.x11_mode or sample.qt_running),
        **_native_qt_overlay_compat_metadata(),
        **overlay_info,
    }


def _runtime_capabilities(*, playing: bool | None = None, settings_snapshot=None) -> dict:
    sample = _CapabilitySample(settings_snapshot)
    qt_running = sample.qt_running
    try:
        qt_backend = bool(getattr(player, "_qt_shell_backend_enabled", lambda: False)())
    except Exception:
        qt_backend = False

    qt_mode_configured = str(
        getattr(player, "qt_runtime_mode_configured", lambda: "auto")() or "auto"
    )
    qt_mode_effective = str(
        getattr(player, "qt_runtime_mode_effective", lambda: "embed")() or "embed"
    )

    qt_shell_pid = None
    mpv_pid = None
    try:
        qproc = getattr(player, "QT_SHELL_PROC", None)
        if qproc is not None and getattr(qproc, "poll", lambda: 1)() is None:
            qt_shell_pid = int(getattr(qproc, "pid", 0) or 0) or None
    except Exception:
        qt_shell_pid = None
    try:
        mproc = getattr(player, "MPV_PROC", None)
        if mproc is not None and getattr(mproc, "poll", lambda: 1)() is None:
            mpv_pid = int(getattr(mproc, "pid", 0) or 0) or None
    except Exception:
        mpv_pid = None

    if playing is None:
        playing = bool(player.is_playing())
    display_session_available = sample.display_available
    mpv_ipc_path = str(
        getattr(player, "IPC_PATH", os.getenv("MPV_IPC_PATH", "/tmp/mpv.sock")) or "/tmp/mpv.sock"
    )
    ipc_socket_exists = os.path.exists(mpv_ipc_path)
    qt_overlay_url = (
        os.getenv("RELAYTV_QT_OVERLAY_URL") or "http://127.0.0.1:8787/x11/overlay"
    ).strip()
    qt_shell_module = (os.getenv("RELAYTV_QT_SHELL_MODULE") or "relaytv_app.qt_shell_app").strip()
    native_qt_ready = False
    if qt_backend and qt_mode_effective != "external_mpv":
        try:
            native_qt_ready = bool(
                getattr(player, "_qt_runtime_active", lambda **_: False)(
                    require_active_session=False
                )
            )
        except Exception:
            native_qt_ready = False
    if qt_backend and qt_mode_effective == "external_mpv":
        backend_ready = mpv_pid is not None and ipc_socket_exists
    else:
        backend_ready = (
            (qt_running and (ipc_socket_exists or native_qt_ready))
            if qt_backend
            else (bool(playing) and ipc_socket_exists)
        )
    if qt_backend and qt_mode_effective == "external_mpv" and mpv_pid is not None:
        player_runtime_engine = "qt_external_mpv"
    elif qt_running:
        player_runtime_engine = "qt_shell"
    elif mpv_pid is not None:
        player_runtime_engine = "mpv_process"
    else:
        player_runtime_engine = "none"
    configured_player_backend = "qt" if qt_backend else "mpv"
    if qt_backend:
        if qt_mode_effective == "external_mpv":
            backend_runtime_mismatch = player_runtime_engine not in (
                "qt_external_mpv",
                "qt_shell",
                "none",
            )
        else:
            backend_runtime_mismatch = player_runtime_engine in ("mpv_process", "qt_external_mpv")
    else:
        backend_runtime_mismatch = player_runtime_engine in ("qt_shell", "qt_external_mpv")

    notifications = _routes_seam("_notification_capabilities", _notification_capabilities)
    caps = notifications(sample) if notifications is _notification_capabilities else notifications()
    profile = sample.profile
    qt_external_runtime = {}
    try:
        qt_external_runtime = dict(getattr(player, "qt_external_runtime_state", lambda: {})() or {})
    except Exception:
        qt_external_runtime = {}
    qt_runtime_telemetry = {}
    try:
        qt_runtime_telemetry = dict(
            getattr(player, "qt_shell_runtime_telemetry", lambda **_: {})() or {}
        )
    except Exception:
        qt_runtime_telemetry = {}
    try:
        qt_shell_supervisor = dict(getattr(player, "qt_shell_supervisor_state", lambda: {})() or {})
    except Exception:
        qt_shell_supervisor = {}
    native_qt_selected = bool(qt_runtime_telemetry.get("selected"))
    native_qt_available = bool(qt_runtime_telemetry.get("available"))
    native_qt_freshness = str(qt_runtime_telemetry.get("freshness") or "")
    if drm_qt.enabled():
        # The Linux framebuffer may still report the desktop's mode after
        # EGLFS takes over. Only the current live shell knows its screen size.
        mode = str(qt_runtime_telemetry.get("qt_screen_mode") or "")
        profile["display_active_mode"] = (
            mode
            if native_qt_available
            and qt_runtime_telemetry.get("alive")
            and re.fullmatch(r"[1-9][0-9]{1,4}x[1-9][0-9]{1,4}", mode)
            else ""
        )
    native_qt_playback_ready = any(
        qt_runtime_telemetry.get(key) is True
        for key in (
            "mpv_runtime_playback_active",
            "mpv_runtime_stream_loaded",
            "mpv_runtime_playback_started",
        )
    )
    if qt_backend and qt_mode_effective != "external_mpv":
        backend_ready = qt_running and (
            native_qt_ready or native_qt_available or native_qt_playback_ready
        )
    native_qt_telemetry_source = "none"
    if qt_backend and qt_mode_effective != "external_mpv":
        if native_qt_selected and native_qt_available:
            native_qt_telemetry_source = "qt_runtime"
        elif native_qt_selected and native_qt_freshness == "stale":
            native_qt_telemetry_source = "qt_runtime_stale"
    playback_runtime_info = (
        state.get_playback_runtime_state_info()
        if hasattr(state, "get_playback_runtime_state_info")
        else {}
    )
    resolver_runtime_info: dict[str, object] = {}
    try:
        resolver_runtime_info = dict(
            getattr(resolver, "get_resolver_runtime_state", lambda: {})() or {}
        )
    except Exception:
        resolver_runtime_info = {}
    return {
        "player_backend": ("qt" if qt_backend else "mpv"),
        "configured_player_backend": configured_player_backend,
        "qt_runtime_mode_configured": qt_mode_configured,
        "qt_runtime_mode_effective": qt_mode_effective,
        "player_runtime_engine": player_runtime_engine,
        # Why the last play produced nothing, when it produced nothing. mpv is
        # launched with --no-terminal, so this is the only place its reason
        # surfaces without turning on debug and reproducing the failure.
        "last_playback_error": (getattr(player, "last_playback_error", lambda: None)() or None),
        "backend_runtime_mismatch": backend_runtime_mismatch,
        "drm_qt": drm_qt.enabled(),
        "qt_shell_running": qt_running,
        "qt_shell_pid": qt_shell_pid,
        "mpv_pid": mpv_pid,
        "display_session_available": display_session_available,
        "x11_overlay_mode": (
            caps.get("notification_strategy") != "mpv_osd"
            and sample.x11_mode
        ),
        "overlay_only_notifications": bool(caps.get("overlay_only_notifications")),
        "headless_runtime": bool(caps.get("headless_runtime")),
        "visual_runtime_mode": str(caps.get("visual_runtime_mode") or _visual_runtime_mode(sample)),
        "notification_strategy": str(caps.get("notification_strategy") or _notification_strategy(sample=sample)),
        "notifications_available": bool(caps.get("notifications_available")),
        "notifications_reason": str(caps.get("notifications_reason") or ""),
        "overlay_subscribers": int(caps.get("overlay_subscribers") or 0),
        "native_qt_idle_deprecated": bool(caps.get("native_qt_idle_deprecated")),
        "native_qt_idle_status": str(caps.get("native_qt_idle_status") or ""),
        "native_qt_idle_override_enabled": bool(caps.get("native_qt_idle_override_enabled")),
        "native_qt_toasts_deprecated": bool(caps.get("native_qt_toasts_deprecated")),
        "native_qt_toasts_status": str(caps.get("native_qt_toasts_status") or ""),
        "native_qt_toasts_override_enabled": bool(caps.get("native_qt_toasts_override_enabled")),
        **playback_runtime_info,
        "notifications_deliverable": bool(caps.get("notifications_deliverable")),
        "mpv_ipc_path": mpv_ipc_path,
        "ipc_socket_exists": ipc_socket_exists,
        "qt_overlay_url": qt_overlay_url,
        "qt_shell_module": qt_shell_module,
        "backend_ready": backend_ready,
        "host_session_type": _host_session_type(),
        "qt_external_last_launch_ts": float(qt_external_runtime.get("last_launch_ts") or 0.0),
        "qt_external_last_fallback_to_x11": bool(qt_external_runtime.get("fallback_to_x11")),
        "qt_external_fallback_reason": str(qt_external_runtime.get("fallback_reason") or ""),
        "qt_external_last_mode_args": list(qt_external_runtime.get("mode_args") or []),
        "qt_external_video_health_last_ok": qt_external_runtime.get("video_health_last_ok"),
        "qt_external_video_health_last_ts": float(
            qt_external_runtime.get("video_health_last_ts") or 0.0
        ),
        "qt_external_video_health_fail_count": int(
            qt_external_runtime.get("video_health_fail_count") or 0
        ),
        "qt_shell_supervisor_enabled": bool(qt_shell_supervisor.get("enabled", True)),
        "qt_shell_supervisor_running": bool(qt_shell_supervisor.get("running")),
        "qt_shell_display_socket_available": bool(
            qt_shell_supervisor.get("display_socket_available")
        ),
        "qt_shell_display_ready": bool(qt_shell_supervisor.get("display_ready")),
        "qt_shell_display_ready_since": float(
            qt_shell_supervisor.get("display_ready_since") or 0.0
        ),
        "qt_shell_display_boot_grace_remaining_sec": float(
            qt_shell_supervisor.get("display_boot_grace_remaining_sec") or 0.0
        ),
        "qt_shell_supervisor_last_check_ts": float(qt_shell_supervisor.get("last_check_ts") or 0.0),
        "qt_shell_supervisor_last_action": str(qt_shell_supervisor.get("last_action") or ""),
        "qt_shell_supervisor_last_reason": str(qt_shell_supervisor.get("last_reason") or ""),
        "qt_shell_supervisor_last_restart_ts": float(
            qt_shell_supervisor.get("last_restart_ts") or 0.0
        ),
        "qt_shell_supervisor_restart_count": int(qt_shell_supervisor.get("restart_count") or 0),
        "native_qt_telemetry_contract_version": str(
            qt_runtime_telemetry.get("contract_version") or "v1"
        ),
        "native_qt_telemetry_source": native_qt_telemetry_source,
        "native_qt_telemetry_selected": bool(qt_runtime_telemetry.get("selected")),
        "native_qt_telemetry_available": bool(qt_runtime_telemetry.get("available")),
        "native_qt_telemetry_freshness": str(qt_runtime_telemetry.get("freshness") or "missing"),
        "native_qt_telemetry_age_sec": qt_runtime_telemetry.get("age_sec"),
        "native_qt_telemetry_path": str(qt_runtime_telemetry.get("path") or ""),
        "native_qt_telemetry_runtime": str(qt_runtime_telemetry.get("runtime") or ""),
        "native_qt_telemetry_alive": bool(qt_runtime_telemetry.get("alive")),
        "native_qt_telemetry_control_file": str(qt_runtime_telemetry.get("control_file") or ""),
        "native_qt_telemetry_last_control_action": str(
            qt_runtime_telemetry.get("last_control_action") or ""
        ),
        "native_qt_telemetry_last_control_request_id": str(
            qt_runtime_telemetry.get("last_control_request_id") or ""
        ),
        "native_qt_telemetry_last_control_handled": qt_runtime_telemetry.get(
            "last_control_handled"
        ),
        "native_qt_telemetry_last_control_ok": qt_runtime_telemetry.get("last_control_ok"),
        "native_qt_telemetry_last_control_error": str(
            qt_runtime_telemetry.get("last_control_error") or ""
        ),
        "native_qt_overlay_enabled": qt_runtime_telemetry.get("qt_overlay_enabled"),
        "native_qt_overlay_software_mode": qt_runtime_telemetry.get("qt_overlay_software_mode"),
        "native_qt_overlay_load_ok": qt_runtime_telemetry.get("qt_overlay_load_ok"),
        "native_qt_overlay_load_failures": qt_runtime_telemetry.get("qt_overlay_load_failures"),
        "native_qt_overlay_watchdog_enabled": qt_runtime_telemetry.get(
            "qt_overlay_watchdog_enabled"
        ),
        "native_qt_overlay_heartbeat_ok": qt_runtime_telemetry.get("qt_overlay_heartbeat_ok"),
        "native_qt_overlay_recycles": qt_runtime_telemetry.get("qt_overlay_recycles"),
        "native_qt_overlay_last_recycle_reason": qt_runtime_telemetry.get(
            "qt_overlay_last_recycle_reason"
        ),
        "native_qt_overlay_renderer_rss_mb": qt_runtime_telemetry.get("qt_overlay_renderer_rss_mb"),
        "native_qt_overlay_visible": qt_runtime_telemetry.get("qt_overlay_visible"),
        "native_qt_native_idle_enabled": qt_runtime_telemetry.get("qt_native_idle_enabled"),
        "native_qt_native_idle_visible": qt_runtime_telemetry.get("qt_native_idle_visible"),
        "native_qt_mpv_runtime_initialized": qt_runtime_telemetry.get("mpv_runtime_initialized"),
        "native_qt_mpv_runtime_playback_active": qt_runtime_telemetry.get(
            "mpv_runtime_playback_active"
        ),
        "native_qt_mpv_runtime_stream_loaded": qt_runtime_telemetry.get(
            "mpv_runtime_stream_loaded"
        ),
        "native_qt_mpv_runtime_playback_started": qt_runtime_telemetry.get(
            "mpv_runtime_playback_started"
        ),
        "native_qt_mpv_runtime_paused": qt_runtime_telemetry.get("mpv_runtime_paused"),
        "native_qt_mpv_runtime_time_pos": qt_runtime_telemetry.get("mpv_runtime_time_pos"),
        "native_qt_mpv_runtime_duration": qt_runtime_telemetry.get("mpv_runtime_duration"),
        "native_qt_mpv_runtime_volume": qt_runtime_telemetry.get("mpv_runtime_volume"),
        "native_qt_mpv_runtime_mute": qt_runtime_telemetry.get("mpv_runtime_mute"),
        "native_qt_mpv_runtime_path": public_media.sanitize_public_url(
            qt_runtime_telemetry.get("mpv_runtime_path")
        ),
        "native_qt_mpv_runtime_current_vo": str(
            qt_runtime_telemetry.get("mpv_runtime_current_vo") or ""
        ),
        "native_qt_mpv_runtime_current_ao": str(
            qt_runtime_telemetry.get("mpv_runtime_current_ao") or ""
        ),
        "native_qt_mpv_runtime_hwdec_current": str(
            qt_runtime_telemetry.get("mpv_runtime_hwdec_current") or ""
        ),
        "native_qt_mpv_runtime_aid": qt_runtime_telemetry.get("mpv_runtime_aid"),
        "native_qt_mpv_runtime_demuxer_cache_state": qt_runtime_telemetry.get(
            "mpv_runtime_demuxer_cache_state"
        ),
        "native_qt_mpv_runtime_sample_detail": str(
            qt_runtime_telemetry.get("mpv_runtime_sample_detail") or ""
        ),
        "native_qt_fd_count": qt_runtime_telemetry.get("qt_shell_fd_count"),
        "native_qt_fd_limit": qt_runtime_telemetry.get("qt_shell_fd_limit"),
        "native_qt_fd_warn_threshold": qt_runtime_telemetry.get("qt_shell_fd_warn_threshold"),
        "native_qt_fd_critical_threshold": qt_runtime_telemetry.get(
            "qt_shell_fd_critical_threshold"
        ),
        "native_qt_fd_headroom": qt_runtime_telemetry.get("qt_shell_fd_headroom"),
        "native_qt_fd_pressure_pct": qt_runtime_telemetry.get("qt_shell_fd_pressure_pct"),
        "native_qt_fd_warning": bool(qt_runtime_telemetry.get("qt_shell_fd_warning")),
        "native_qt_fd_warning_level": str(
            qt_runtime_telemetry.get("qt_shell_fd_warning_level") or "unknown"
        ),
        "resolver_provider": str(resolver_runtime_info.get("provider") or ""),
        "resolver_effective_format": str(resolver_runtime_info.get("effective_format") or ""),
        "resolver_last_transport": str(resolver_runtime_info.get("transport") or ""),
        "resolver_last_outcome_category": str(
            resolver_runtime_info.get("last_outcome_category") or "unknown"
        ),
        "resolver_last_error": str(resolver_runtime_info.get("last_error") or ""),
        "resolver_last_attempt_unix": float(resolver_runtime_info.get("last_attempt_unix") or 0.0),
        "resolver_last_success_unix": float(resolver_runtime_info.get("last_success_unix") or 0.0),
        "video_profile": profile,
        "display_cap_height": profile.get("display_cap_height"),
        "decode_profile": profile.get("decode_profile"),
        "av1_allowed": bool(profile.get("av1_allowed")),
        "av1_hwdec": bool(profile.get("av1_hwdec")),
        "gpu_vendor": str(profile.get("gpu_vendor") or ""),
        "hwdec_current": str(
            (native_qt_telemetry_source == "qt_runtime"
             and qt_runtime_telemetry.get("mpv_runtime_hwdec_current"))
            or getattr(player, "current_hwdec", lambda: "")()
            or ""
        ),
    }


@router.get("/notifications/capabilities")
def notifications_capabilities():
    return _routes_seam("_notification_capabilities", _notification_capabilities)()


@router.get("/runtime/capabilities")
def runtime_capabilities():
    return _routes_seam("_runtime_capabilities", _runtime_capabilities)()
