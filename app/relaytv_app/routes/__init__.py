# SPDX-License-Identifier: GPL-3.0-only
from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import (
    StreamingResponse,
    HTMLResponse,
    JSONResponse,
    Response,
)
from pydantic import BaseModel

import time
import datetime
import asyncio
import json as _json
import math
import os
import re
import threading
import socket
import urllib.request
from urllib.parse import urlencode, urlsplit, urlunsplit

from .. import (
    api_auth,
    config,
    discovery_mdns,
    i18n,
    playback_service,
    player,
    public_media,
    resolver,
    state,
    upload_store,
    video_profile,
    x11_overlay,
)
from ..debug import debug_log, get_logger
from ..config import env_choice, runtime_config
from ..integrations import browse_service, iptv_service, jellyfin_receiver, jellyfin_service
from ..realtime import (
    HEARTBEAT_SEC,
    PROTOCOL_VERSION,
    SUBPROTOCOL,
    OVERLAY_CHANNEL,
    UI_CHANNEL,
    RealtimeEvent,
    RealtimeSubscriptionClosed,
    realtime_hub,
    websocket_origin_allowed,
)
from ..thumb_cache import ensure_cached_sync, attach_local_thumbnail, thumb_id, local_rel_path
from .app_info import router as app_info_router
from .assets import _resolve_static_asset, router as assets_router
from .browse import router as browse_router
from .capabilities import (
    notifications_capabilities as notifications_capabilities,
    router as capabilities_router,
    runtime_capabilities as runtime_capabilities,
)
from .devices import router as devices_router
from .health import router as health_router
from .iptv import router as iptv_router
from .jellyfin import (
    JellyfinAudioSelectReq as JellyfinAudioSelectReq,
    JellyfinCommandReq as JellyfinCommandReq,
    JellyfinConnectReq as JellyfinConnectReq,
    JellyfinItemActionReq as JellyfinItemActionReq,
    JellyfinSubtitleSelectReq as JellyfinSubtitleSelectReq,
    _require_jellyfin_catalog_ready as _require_jellyfin_catalog_ready,
    jellyfin_audio_options as jellyfin_audio_options,
    jellyfin_audio_select as jellyfin_audio_select,
    jellyfin_catalog_cache_clear as jellyfin_catalog_cache_clear,
    jellyfin_integration_command as jellyfin_integration_command,
    jellyfin_integration_connect as jellyfin_integration_connect,
    jellyfin_integration_disconnect as jellyfin_integration_disconnect,
    jellyfin_integration_heartbeat as jellyfin_integration_heartbeat,
    jellyfin_integration_progress_snapshot as jellyfin_integration_progress_snapshot,
    jellyfin_integration_push as jellyfin_integration_push,
    jellyfin_integration_register as jellyfin_integration_register,
    jellyfin_integration_stopped as jellyfin_integration_stopped,
    jellyfin_integration_stopped_snapshot as jellyfin_integration_stopped_snapshot,
    jellyfin_home as jellyfin_home,
    jellyfin_integration_status as jellyfin_integration_status,
    jellyfin_item_action as jellyfin_item_action,
    jellyfin_item_adjacent as jellyfin_item_adjacent,
    jellyfin_item_detail as jellyfin_item_detail,
    jellyfin_movies as jellyfin_movies,
    jellyfin_search as jellyfin_search,
    jellyfin_subtitle_options as jellyfin_subtitle_options,
    jellyfin_subtitle_select as jellyfin_subtitle_select,
    jellyfin_tv_series as jellyfin_tv_series,
    jellyfin_tv_series_episodes as jellyfin_tv_series_episodes,
    jellyfin_tv_series_play_all as jellyfin_tv_series_play_all,
    jellyfin_tv_series_seasons as jellyfin_tv_series_seasons,
    router as jellyfin_router,
)
from .peers import (
    PeerCreateReq as PeerCreateReq,
    PeerPatchReq as PeerPatchReq,
    PeerSendReq as PeerSendReq,
    peers_add as peers_add,
    peers_identity as peers_identity,
    peers_list as peers_list,
    peers_probe as peers_probe,
    peers_probe_saved as peers_probe_saved,
    peers_remove as peers_remove,
    peers_send as peers_send,
    peers_update as peers_update,
    router as peers_router,
)
from .playback import (
    MuteReq as MuteReq,
    PlayAtReq as PlayAtReq,
    PlayNowReq as PlayNowReq,
    PlayReq as PlayReq,
    PlayTemporaryReq as PlayTemporaryReq,
    SeekAbsReq as SeekAbsReq,
    SeekReq as SeekReq,
    VolumeReq as VolumeReq,
    _play_now_item as _play_now_item,
    _preserve_current_to_queue_front as _preserve_current_to_queue_front,
    clear_now_playing as clear_now_playing,
    clear_resumable_session as clear_resumable_session,
    close as close,
    mute as mute,
    next_track as next_track,
    pause as pause,
    play as play,
    play_at as play_at,
    playback_play as playback_play,
    playback_state as playback_state,
    playback_toggle as playback_toggle,
    play_now as play_now,
    play_temporary as play_temporary,
    play_temporary_cancel as play_temporary_cancel,
    playback_live as playback_live,
    previous as previous,
    resume as resume,
    resume_session as resume_session,
    seek as seek,
    seek_abs as seek_abs,
    ShareReq as ShareReq,
    share as share,
    share_target as share_target,
    smart as smart,
    stop as stop,
    toggle_pause as toggle_pause,
    volume as volume,
)
from .playback import router as playback_router
from .plex import router as plex_router
from .postlive import router as postlive_router
from .queue import router as queue_router
from .realtime import router as realtime_router
from .settings import (
    SettingsReq as SettingsReq,
    YouTubeCookiesUploadReq as YouTubeCookiesUploadReq,
    clear_youtube_cookies as clear_youtube_cookies,
    get_settings as get_settings,
    router as settings_router,
    update_settings as update_settings,
    upload_youtube_cookies as upload_youtube_cookies,
)
from .seerr import router as seerr_router
from .snapshots import router as snapshots_router
from .status import router as status_router
from .ui import router as ui_router
from .youtube_stream import router as youtube_stream_router
from .uploads import (
    ingest_media as ingest_media,
    ingest_media_enqueue as ingest_media_enqueue,
    ingest_media_play as ingest_media_play,
    router as uploads_router,
)

router = APIRouter()
router.include_router(app_info_router)
router.include_router(assets_router)
router.include_router(browse_router)
router.include_router(capabilities_router)
router.include_router(devices_router)
router.include_router(health_router)
router.include_router(iptv_router)
router.include_router(jellyfin_router)
router.include_router(peers_router)
router.include_router(playback_router)
router.include_router(plex_router)
router.include_router(postlive_router)
router.include_router(queue_router)
router.include_router(realtime_router)
router.include_router(settings_router)
router.include_router(seerr_router)
router.include_router(snapshots_router)
router.include_router(status_router)
router.include_router(ui_router)
router.include_router(youtube_stream_router)
router.include_router(uploads_router)
logger = get_logger("routes")


def _env_choice(name: str) -> bool | None:
    return env_choice(name, extended=True)


def _idle_weather_proxy_url(settings_payload: dict | None) -> str:
    settings = settings_payload if isinstance(settings_payload, dict) else {}
    weather = settings.get("weather") if isinstance(settings, dict) else {}
    weather = weather if isinstance(weather, dict) else {}
    try:
        lat = float(weather.get("latitude"))
    except Exception:
        lat = 40.7128
    try:
        lon = float(weather.get("longitude"))
    except Exception:
        lon = -74.0060
    units = (
        "celsius" if str(weather.get("units") or "").strip().lower() == "metric" else "fahrenheit"
    )
    wind_units = "kmh" if units == "celsius" else "mph"
    forecast_days = 7
    try:
        requested_days = int(weather.get("forecast_days") or 7)
        if requested_days in (1, 3, 7):
            forecast_days = requested_days
    except Exception:
        pass
    params = {
        "latitude": f"{lat:.4f}",
        "longitude": f"{lon:.4f}",
        "current": "temperature_2m,weather_code,is_day,apparent_temperature,wind_speed_10m",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,wind_speed_10m_max",
        "temperature_unit": units,
        "wind_speed_unit": wind_units,
        "forecast_days": str(forecast_days),
    }
    return "https://api.open-meteo.com/v1/forecast?" + urlencode(params)


# =========================
# API Models
# =========================


class OverlayReq(BaseModel):
    title: str | None = None
    text: str | None = None
    duration: float = 5.0
    position: str = "top-left"
    style: dict | None = None
    image_url: str | None = None
    level: str = "info"
    icon: str | None = None
    link_url: str | None = None
    link_text: str | None = None


class OverlayClientStateReq(BaseModel):
    state: str
    reason: str | None = None
    client_event: str | None = None
    client_reason: str | None = None
    active_toasts: int | None = None


def _overlay_osd_debug_enabled() -> bool:
    v = (
        (os.getenv("RELAYTV_OVERLAY_OSD_DEBUG") or os.getenv("OVERLAY_OSD_DEBUG") or "")
        .strip()
        .lower()
    )
    return v in ("1", "true", "yes", "on")


def _playback_notification_display_sec() -> float:
    """Default time standard playback notifications stay visible."""
    try:
        sec = float(os.getenv("RELAYTV_PLAYBACK_NOTIFY_DISPLAY_SEC", "4.5"))
    except Exception:
        sec = 4.5
    return max(0.8, sec)


def _playback_notification_fade_ms() -> int:
    """Toast exit glide/dissolve duration for overlay playback notifications."""
    try:
        ms = int(float(os.getenv("RELAYTV_PLAYBACK_NOTIFY_FADE_MS", "560")))
    except Exception:
        ms = 560
    return max(80, ms)


def _overlay_allow_images() -> bool:
    override = (os.getenv("RELAYTV_OVERLAY_TOAST_IMAGES") or "").strip().lower()
    if override in ("1", "true", "yes", "on"):
        return True
    if override in ("0", "false", "no", "off"):
        return False
    try:
        profile = video_profile.get_profile() or {}
        if str(profile.get("decode_profile") or "").strip().lower() == "arm_safe":
            software_override = (os.getenv("RELAYTV_QT_OVERLAY_SOFTWARE") or "").strip().lower()
            if software_override in ("0", "false", "no", "off"):
                return False
            return True
    except Exception:
        pass
    return True


def _overlay_prefers_native_qt_toast(image_url: str | None = None) -> bool:
    if not _qt_shell_runtime_running():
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
        profile = video_profile.get_profile() or {}
        return str(profile.get("decode_profile") or "").strip().lower() == "arm_safe"
    except Exception:
        return False


def _native_qt_toast_image_url(image_url: str | None) -> str | None:
    text = str(image_url or "").strip()
    if not text:
        return None
    if not _overlay_prefers_native_qt_toast(text):
        return text
    lowered = text.lower()
    if lowered.startswith("data:image/") or text.startswith("/"):
        return text
    if not lowered.startswith(("http://", "https://")):
        return text
    try:
        item = {"thumbnail": text}
        attach_local_thumbnail(item)
        local_thumb = str(item.get("thumbnail_local") or "").strip()
        if local_thumb:
            return local_thumb
        tid = thumb_id(text)
        if ensure_cached_sync(tid):
            return local_rel_path(tid)
    except Exception:
        pass
    return text


def _overlay_debug_bg_css() -> str:
    """Optional debug tint for diagnosing overlay visibility/z-order."""
    raw = (os.getenv("RELAYTV_OVERLAY_DEBUG_BG") or "").strip()
    if not raw:
        return "transparent"
    # Allow common CSS color syntaxes while blocking unsafe injection.
    if not re.fullmatch(r"[#(),.%\w\s-]{1,80}", raw):
        return "transparent"
    return raw


def _x11_mode_notifications() -> bool:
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
    settings_mode = (
        ((getattr(state, "get_settings", lambda: {})().get("video_mode")) or "").strip().lower()
    )
    mode = env_mode or settings_mode
    if mode == "x11":
        return True
    if mode == "drm":
        return False

    # auto/unknown: rely on DISPLAY first; XDG_SESSION_TYPE can be blank in containers.
    xdg = os.getenv("XDG_SESSION_TYPE", "").strip().lower()
    if xdg == "wayland":
        return False
    try:
        return bool(
            getattr(
                player, "_has_x11_display", lambda: bool((os.getenv("DISPLAY") or "").strip())
            )()
        )
    except Exception:
        return bool((os.getenv("DISPLAY") or "").strip())


def _qt_shell_runtime_running() -> bool:
    try:
        return bool(getattr(player, "_qt_shell_running", lambda: False)())
    except Exception:
        return False


def _host_session_type() -> str:
    return (
        (os.getenv("RELAYTV_HOST_SESSION_TYPE") or os.getenv("XDG_SESSION_TYPE") or "")
        .strip()
        .lower()
    )


def _display_session_available() -> bool:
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
    return _x11_mode_notifications() or _qt_shell_runtime_running()


def _headless_runtime() -> bool:
    return (not _display_session_available()) and (not _qt_shell_runtime_running())


def _visual_runtime_mode() -> str:
    """Runtime visual mode: qt_shell | x11_display | wayland_display | headless."""
    if _qt_shell_runtime_running():
        return "qt_shell"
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
    if has_wayland and not has_x11:
        return "wayland_display"
    if has_x11:
        return "x11_display"
    if _host_session_type() == "wayland":
        return "wayland_display"
    if _display_session_available():
        return "x11_display"
    return "headless"


def _native_qt_notification_runtime_enabled() -> bool:
    try:
        return _overlay_prefers_native_qt_toast(None)
    except Exception:
        return False


def _notification_strategy() -> str:
    """Runtime notification routing mode: native_qt | overlay | headless."""
    if _headless_runtime():
        return "headless"
    if _native_qt_notification_runtime_enabled():
        return "native_qt"
    return "overlay"


def _notifications_available() -> tuple[bool, str]:
    strategy = _notification_strategy()
    if strategy == "headless":
        return False, "headless_runtime"
    if strategy == "native_qt":
        return True, "native_qt"
    return True, "overlay"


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


def _notification_capabilities() -> dict:
    strategy = _notification_strategy()
    available, reason = _notifications_available()
    visual_runtime_mode = _visual_runtime_mode()
    subscribers = realtime_hub.subscriber_count(OVERLAY_CHANNEL)
    overlay_info = (
        state.get_overlay_delivery_state_info()
        if hasattr(state, "get_overlay_delivery_state_info")
        else {}
    )
    if hasattr(state, "update_overlay_delivery_state"):
        overlay_state = str(overlay_info.get("overlay_delivery_state") or "")
        overlay_age = overlay_info.get("overlay_delivery_last_client_event_age_sec")
        if not available:
            overlay_info = state.update_overlay_delivery_state(
                "headless", reason, client_event="server", client_reason=reason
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
        "idle_notifications_enabled": _idle_notifications_enabled_for_player(),
        "notifications_available": available,
        "notifications_reason": reason,
        "overlay_subscribers": max(0, int(subscribers)),
        "notifications_deliverable": bool(
            available and (strategy == "native_qt" or subscribers > 0)
        ),
        "headless_runtime": _headless_runtime(),
        "overlay_only_notifications": _overlay_only_notifications_mode(),
        **_native_qt_overlay_compat_metadata(),
        **overlay_info,
    }


def _runtime_capabilities(*, playing: bool | None = None) -> dict:
    qt_backend = False
    qt_running = False
    try:
        qt_backend = bool(getattr(player, "_qt_shell_backend_enabled", lambda: False)())
        qt_running = bool(getattr(player, "_qt_shell_running", lambda: False)())
    except Exception:
        qt_backend = False
        qt_running = False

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
    display_session_available = _display_session_available()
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

    caps = _notification_capabilities()
    profile: dict[str, object] = {}
    try:
        profile = dict(video_profile.get_profile() or {})
    except Exception:
        profile = {}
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
        "qt_shell_running": qt_running,
        "qt_shell_pid": qt_shell_pid,
        "mpv_pid": mpv_pid,
        "display_session_available": display_session_available,
        "x11_overlay_mode": _x11_mode_notifications(),
        "overlay_only_notifications": bool(caps.get("overlay_only_notifications")),
        "headless_runtime": bool(caps.get("headless_runtime")),
        "visual_runtime_mode": str(caps.get("visual_runtime_mode") or _visual_runtime_mode()),
        "notification_strategy": str(caps.get("notification_strategy") or _notification_strategy()),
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
    }


def _push_overlay_toast(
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
    style: dict | None = None,
) -> str:
    """Deliver a toast through the active notification runtime."""
    image_url = _native_qt_toast_image_url(image_url)
    clean_title = str(title or "").strip() or None
    tv_locale = i18n.resolve_device_locale(_tv_locale_settings())
    tv_dir = "rtl" if i18n.is_rtl(tv_locale) else "ltr"
    image_fallback = i18n.t("tv.toast.image_fallback", locale=tv_locale)
    payload = {
        "type": "toast",
        "title": clean_title,
        "text": text,
        "duration": float(duration),
        "duration_ms": max(250, int(float(duration) * 1000.0)),
        "level": (level or "info"),
        "icon": icon,
        "link_url": link_url,
        "link_text": link_text,
        "position": position,
        "style": style or {},
        "image_url": image_url,
        "locale": tv_locale,
        "dir": tv_dir,
        "image_fallback": image_fallback,
        "ts": time.time(),
    }
    if _overlay_prefers_native_qt_toast(image_url):
        try:
            result = player.qt_shell_runtime_overlay_toast(
                title=clean_title,
                text=text,
                duration=float(duration),
                level=(level or "info"),
                icon=icon,
                image_url=image_url,
                link_url=link_url,
                link_text=link_text,
                position=position,
                style=style,
            )
            if isinstance(result, dict) and result.get("error") == "success":
                try:
                    if hasattr(state, "update_overlay_delivery_state"):
                        state.update_overlay_delivery_state(
                            "displaying",
                            "native_toast_pushed",
                            client_event="toast",
                            client_reason="native_toast_pushed",
                        )
                except Exception:
                    pass
                return "native_qt"
        except Exception:
            pass
        if image_url:
            payload["image_url"] = None
            try:
                if hasattr(state, "update_overlay_delivery_state"):
                    state.update_overlay_delivery_state(
                        "retrying",
                        "native_toast_failed_overlay_fallback",
                        client_event="toast",
                        client_reason="native_toast_failed_overlay_fallback",
                    )
            except Exception:
                pass
    _x11_overlay_push(payload)
    return "overlay"


def _queue_toast_metadata_wait_sec(item: object = None) -> float:
    raw = (os.getenv("RELAYTV_QUEUE_TOAST_METADATA_WAIT_SEC") or "1.2").strip()
    if isinstance(item, dict) and bool(item.get("_metadata_lightweight")):
        raw = (os.getenv("RELAYTV_QUEUE_TOAST_LIGHTWEIGHT_WAIT_SEC") or "20").strip()
    try:
        return max(0.0, min(float(raw), 30.0))
    except Exception:
        return 20.0 if isinstance(item, dict) and bool(item.get("_metadata_lightweight")) else 1.2


def _queue_toast_payload(item: object, fallback_label: str) -> tuple[str, str | None]:
    queue_label = str(fallback_label or "item")
    thumb = None
    if isinstance(item, dict):
        queue_label = str(item.get("title") or item.get("url") or queue_label)
        thumb = item.get("thumbnail_local") or item.get("thumbnail")
    queue_label = public_media.sanitize_embedded_urls(queue_label).strip() or "item"
    return queue_label, (str(thumb).strip() if thumb else None)


def _queue_toast_allows_lightweight_payload(item: object) -> bool:
    if not isinstance(item, dict):
        return True
    if not bool(item.get("_metadata_lightweight")):
        return True
    provider = str(item.get("provider") or "").strip().lower()
    return provider in {"youtube"}


def _queue_toast_metadata_ready(item: object, fallback_label: str) -> bool:
    if not isinstance(item, dict):
        return True
    if not _queue_toast_allows_lightweight_payload(item):
        return False
    label, thumb = _queue_toast_payload(item, fallback_label)
    url = str(item.get("url") or "").strip()
    safe_url = public_media.sanitize_public_url(url)
    return bool(
        label
        and label != url
        and label != safe_url
        and (thumb or not bool(item.get("_metadata_lightweight")))
    )


def _tv_locale_settings() -> dict[str, object] | None:
    """Return active TV settings payload when an explicit device locale is configured."""
    try:
        settings_snapshot = state.get_settings() if hasattr(state, "get_settings") else None
    except Exception:
        settings_snapshot = None
    if isinstance(settings_snapshot, dict):
        raw_locale = settings_snapshot.get("locale")
        if raw_locale is not None and str(raw_locale).strip().lower() not in ("", "auto"):
            return settings_snapshot
    return None


def _inline_script_json(payload: object) -> str:
    """Serialize ``payload`` safely for embedding inside an HTML ``<script>`` block.

    Every ``<``, ``>``, and ``&`` becomes a JSON ``\\uXXXX`` escape so no catalog
    string can close the element (``</script>``) or push the HTML tokenizer into
    the escaped-script states (``<!--`` / ``<script``) that swallow the real
    closing tag. U+2028/U+2029 are escaped for pre-ES2019 JavaScript engines.
    The output is still valid JSON and parses back to the identical payload.
    """
    raw = _json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    return (
        raw.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _escape_html_attr(value: object) -> str:
    return (
        str(value or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#39;")
    )


def _tv_i18n_bootstrap() -> tuple[str, str, dict[str, object]]:
    """Build ``(html_lang, html_dir, bootstrap_payload)`` for TV surfaces."""
    try:
        settings_snapshot = state.get_settings() if hasattr(state, "get_settings") else {}
    except Exception:
        settings_snapshot = {}
    if not isinstance(settings_snapshot, dict):
        settings_snapshot = {}

    raw_locale: object = settings_snapshot.get("locale")
    if raw_locale is None or str(raw_locale).strip().lower() in ("", "auto"):
        bus_resolved = i18n.resolve_device_locale(None)
        if bus_resolved != i18n.DEFAULT_LOCALE:
            raw_locale = bus_resolved

    clock_format = i18n.normalize_clock_format(settings_snapshot.get("clock_format"))
    pseudo_ok = i18n.pseudo_locale_enabled()
    norm_locale = i18n.normalize_locale(raw_locale, allow_auto=True, default=i18n.AUTO_LOCALE)
    if not norm_locale or norm_locale == i18n.AUTO_LOCALE:
        effective_locale = i18n.DEFAULT_LOCALE
    elif norm_locale == i18n.PSEUDO_LOCALE:
        effective_locale = i18n.PSEUDO_LOCALE if pseudo_ok else i18n.DEFAULT_LOCALE
    else:
        effective_locale = norm_locale

    payload = i18n.bootstrap_payload(
        effective_locale,
        clock_format=clock_format,
        asset_version=_ui_asset_version(),
        allow_pseudo=pseudo_ok,
    )
    catalog_locale = str(payload.get("locale") or i18n.DEFAULT_LOCALE)
    direction = "rtl" if i18n.is_rtl(effective_locale) else "ltr"
    payload["catalog_locale"] = catalog_locale
    payload["locale"] = effective_locale
    payload["dir"] = direction
    return effective_locale, direction, payload


def _push_queue_added_toast(item: object, fallback_label: str) -> None:
    wait_deadline = time.time() + _queue_toast_metadata_wait_sec(item)
    while time.time() < wait_deadline:
        if _queue_toast_metadata_ready(item, fallback_label):
            break
        time.sleep(0.05)
    if not _queue_toast_metadata_ready(item, fallback_label):
        return
    queue_label, thumb = _queue_toast_payload(item, fallback_label)
    _push_overlay_toast(
        text=i18n.tv_t(
            "tv.toast.queue_added",
            settings_payload=_tv_locale_settings(),
            title=queue_label,
        ),
        duration=_playback_notification_display_sec(),
        level="info",
        icon="share",
        image_url=thumb,
    )


def _push_queue_added_toast_async(item: object, fallback_label: str) -> None:
    def _run() -> None:
        try:
            _push_queue_added_toast(item, fallback_label)
        except Exception:
            pass

    try:
        threading.Thread(target=_run, daemon=True, name="relaytv-queue-toast").start()
    except Exception:
        _run()


# =========================
# Realtime event publication and SSE compatibility adapters
# =========================


def _x11_overlay_push(event: dict) -> None:
    """Push a toast/overlay event to any connected X11 overlay clients."""
    if realtime_hub.subscriber_count(OVERLAY_CHANNEL) <= 0:
        try:
            if hasattr(state, "update_overlay_delivery_state"):
                state.update_overlay_delivery_state(
                    "disconnected",
                    "toast_dropped_no_subscribers",
                    client_event=str(event.get("type") or "toast"),
                    client_reason="toast_dropped_no_subscribers",
                )
        except Exception:
            pass
        return
    try:
        if hasattr(state, "update_overlay_delivery_state"):
            state.update_overlay_delivery_state(
                "displaying",
                "toast_pushed",
                client_event=str(event.get("type") or "toast"),
                client_reason="toast_pushed",
            )
    except Exception:
        pass
    realtime_hub.publish(OVERLAY_CHANNEL, str(event.get("type") or "toast"), event)


_ACTIVE_REALTIME_SUBSCRIPTIONS: set[object] = set()


async def _x11_overlay_sse() -> object:
    """Server-Sent Events stream for X11 overlay."""

    async def gen():
        subscription = realtime_hub.subscribe(OVERLAY_CHANNEL, transport="sse", maxsize=50)
        _ACTIVE_REALTIME_SUBSCRIPTIONS.add(subscription)
        try:
            if hasattr(state, "update_overlay_delivery_state"):
                state.update_overlay_delivery_state(
                    "connected",
                    "subscriber_connected",
                    client_event="subscriber",
                    client_reason="subscriber_connected",
                )
        except Exception:
            pass
        try:
            hello = _json.dumps({"type": "hello", "ts": time.time()})
            yield f"data: {hello}\n\n"
            while True:
                try:
                    message = await asyncio.wait_for(subscription.get(), timeout=15.0)
                    payload = _json.dumps(message.data, separators=(",", ":"), ensure_ascii=False)
                    yield f"data: {payload}\n\n"
                except asyncio.TimeoutError:
                    yield f"data: {_json.dumps({'type': 'ping', 'ts': time.time()}, separators=(',', ':'))}\n\n"
                except RealtimeSubscriptionClosed:
                    break
        except asyncio.CancelledError:
            raise
        finally:
            _ACTIVE_REALTIME_SUBSCRIPTIONS.discard(subscription)
            subscription.close()
            try:
                if (
                    hasattr(state, "update_overlay_delivery_state")
                    and realtime_hub.subscriber_count(OVERLAY_CHANNEL) <= 0
                ):
                    state.update_overlay_delivery_state(
                        "disconnected",
                        "subscriber_gone",
                        client_event="subscriber",
                        client_reason="subscriber_gone",
                    )
            except Exception:
                pass

    return StreamingResponse(gen(), media_type="text/event-stream")


async def _x11_overlay_websocket_session(websocket: WebSocket) -> None:
    if SUBPROTOCOL not in _websocket_requested_subprotocols(websocket):
        await websocket.close(code=1002, reason="unsupported realtime protocol")
        return
    if not websocket_origin_allowed(
        origin=websocket.headers.get("origin"),
        host=websocket.headers.get("host"),
        websocket_scheme=str(websocket.scope.get("scheme") or "ws"),
    ):
        await websocket.close(code=1008, reason="origin not allowed")
        return

    await websocket.accept(subprotocol=SUBPROTOCOL)
    subscription = realtime_hub.subscribe(
        OVERLAY_CHANNEL,
        transport="websocket",
        maxsize=50,
    )
    _ACTIVE_REALTIME_SUBSCRIPTIONS.add(subscription)
    try:
        if hasattr(state, "update_overlay_delivery_state"):
            state.update_overlay_delivery_state(
                "connected",
                "subscriber_connected",
                client_event="subscriber",
                client_reason="subscriber_connected",
            )
    except Exception:
        pass

    receive_task: asyncio.Task | None = None
    event_task: asyncio.Task | None = None
    try:
        hello = RealtimeEvent.create(
            "hello",
            0,
            {
                "protocol_version": PROTOCOL_VERSION,
                "heartbeat_sec": HEARTBEAT_SEC,
                "replay": False,
            },
        )
        await websocket.send_json(hello.envelope())
        receive_task = asyncio.create_task(websocket.receive())
        event_task = asyncio.create_task(subscription.get())
        while True:
            done, _pending = await asyncio.wait(
                {receive_task, event_task},
                timeout=float(HEARTBEAT_SEC),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if receive_task in done:
                incoming = receive_task.result()
                if incoming.get("type") == "websocket.disconnect":
                    break
                await websocket.close(code=1008, reason="read-only realtime channel")
                break
            if event_task in done:
                event = event_task.result()
                await websocket.send_json(event.envelope())
                while True:
                    try:
                        event = subscription.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    await websocket.send_json(event.envelope())
                event_task = asyncio.create_task(subscription.get())
                continue
            ping = RealtimeEvent.create(
                "ping",
                realtime_hub.current_sequence(OVERLAY_CHANNEL),
                {"type": "ping", "ts": time.time()},
            )
            await websocket.send_json(ping.envelope())
    except (WebSocketDisconnect, RealtimeSubscriptionClosed):
        pass
    finally:
        _ACTIVE_REALTIME_SUBSCRIPTIONS.discard(subscription)
        subscription.close()
        for task in (receive_task, event_task):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(task for task in (receive_task, event_task) if task is not None),
            return_exceptions=True,
        )
        try:
            if (
                hasattr(state, "update_overlay_delivery_state")
                and realtime_hub.subscriber_count(OVERLAY_CHANNEL) <= 0
            ):
                state.update_overlay_delivery_state(
                    "disconnected",
                    "subscriber_gone",
                    client_event="subscriber",
                    client_reason="subscriber_gone",
                )
        except Exception:
            pass


def _ui_event_push(event_name: str, event: dict) -> None:
    """Push a lightweight UI event to any connected /ui SSE clients."""
    realtime_hub.publish(UI_CHANNEL, event_name, event)


def _ui_event_push_queue(
    action: str,
    queue: list[object] | None = None,
    queue_length: int | None = None,
    source: str = "api",
) -> None:
    if queue is None:
        with state.QUEUE_LOCK:
            state.ensure_queue_item_ids(state.QUEUE)
            queue = list(state.QUEUE)
    # Supplied snapshots already carry ids assigned at insertion under the
    # queue lock. Publication must never mutate their shared dictionaries.
    queue = _annotate_queue_items(queue)
    qlen = int(queue_length) if queue_length is not None else len(queue)
    _ui_event_push(
        "queue",
        {
            "type": "queue",
            "action": str(action or "").strip() or "refresh",
            "source": str(source or "").strip() or "api",
            "queue_length": qlen,
            "queue": queue,
            "ts": time.time(),
        },
    )


def _annotate_upload_item(item: object) -> object:
    annotated = upload_store.annotate_item(item)
    if isinstance(annotated, dict):
        from ..thumb_cache import sync_local_thumbnail

        annotated = sync_local_thumbnail(dict(annotated))
        if isinstance(item, dict) and annotated.get("thumbnail_local"):
            item["thumbnail_local"] = annotated["thumbnail_local"]
    return public_media.public_media_item(annotated)


def _annotate_upload_items(items: list[object] | None) -> list[object]:
    return [_annotate_upload_item(item) for item in list(items or [])]


def _annotate_queue_items(items: list[object] | None) -> list[object]:
    annotated: list[object] = []
    for item in list(items or []):
        public = _annotate_upload_item(item)
        queue_id = state.queue_item_id(item)
        if queue_id and isinstance(public, dict):
            public["queue_id"] = queue_id
        annotated.append(public)
    return annotated


def _ui_event_push_jellyfin(
    action: str,
    *,
    refresh_active_tab: bool = False,
    refresh_settings: bool = False,
    refresh_status: bool = True,
    reason: str = "",
) -> None:
    _ui_event_push(
        "jellyfin",
        {
            "type": "jellyfin",
            "action": str(action or "").strip() or "refresh",
            "reason": str(reason or "").strip(),
            "refresh_active_tab": bool(refresh_active_tab),
            "refresh_settings": bool(refresh_settings),
            "refresh_status": bool(refresh_status),
            "ts": time.time(),
        },
    )


def _host_urls() -> list[str]:
    port = config.server_port()
    out: list[str] = [f"http://127.0.0.1:{port}/ui", f"http://localhost:{port}/ui"]
    ips: set[str] = set()
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, family=socket.AF_INET)
        for info in infos:
            ip = info[4][0]
            if ip and not ip.startswith("127."):
                ips.add(ip)
    except Exception:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith("127."):
            ips.add(ip)
    except Exception:
        pass

    for ip in sorted(ips):
        out.append(f"http://{ip}:{port}/ui")
    seen: set[str] = set()
    deduped: list[str] = []
    for u in out:
        if u not in seen:
            deduped.append(u)
            seen.add(u)
    return deduped


def _public_host_urls() -> list[str]:
    out: list[str] = []
    for u in _host_urls():
        low = u.lower()
        if "127.0.0.1" in low or "localhost" in low:
            continue
        out.append(u)
    return out


def _best_connect_url(req: Request | None = None) -> str:
    urls = _public_host_urls()
    if urls:
        return urls[0]
    if req is not None:
        try:
            host = str(req.url.hostname or "").strip()
            scheme = str(req.url.scheme or "http").strip() or "http"
            port = req.url.port
            if host and host not in ("127.0.0.1", "localhost"):
                netloc = f"{host}:{port}" if port else host
                return f"{scheme}://{netloc}/ui"
        except Exception:
            pass
    for u in _host_urls():
        if "127.0.0.1" in u or "localhost" in u:
            continue
        return u
    return _host_urls()[0]


def _render_connect_qr_svg(url: str, include_logo: bool = True) -> str:
    def _inline_logo_svg(x: int, y: int, w: int, h: int) -> str:
        try:
            explicit = (os.getenv("RELAYTV_LOGO_PATH") or "").strip()
            logo_path = (
                explicit
                if explicit and os.path.exists(explicit)
                else _resolve_static_asset("brand", "logo.svg")
            )
            if not logo_path or not os.path.exists(logo_path):
                return ""
            with open(logo_path, "r", encoding="utf-8", errors="ignore") as f:
                raw = f.read()
            start = raw.find("<svg")
            if start < 0:
                return ""
            open_end = raw.find(">", start)
            close = raw.rfind("</svg>")
            if open_end < 0 or close <= open_end:
                return ""
            inner = raw[open_end + 1 : close]
            # Remove editor-only metadata for better embedded renderer compatibility.
            inner = re.sub(
                r"<sodipodi:namedview[\s\S]*?</sodipodi:namedview>", "", inner, flags=re.IGNORECASE
            )
            inner = re.sub(r"<sodipodi:namedview[\s\S]*?/>", "", inner, flags=re.IGNORECASE)
            return (
                f"<svg x='{x}' y='{y}' width='{w}' height='{h}' viewBox='0 0 120 120' "
                f"xmlns='http://www.w3.org/2000/svg' xmlns:xlink='http://www.w3.org/1999/xlink' "
                f"xmlns:inkscape='http://www.inkscape.org/namespaces/inkscape' "
                f"xmlns:sodipodi='http://sodipodi.sourceforge.net/DTD/sodipodi-0.dtd'>{inner}</svg>"
            )
        except Exception:
            return ""

    # Lazy import to avoid making runtime/test import-time hard dependent.
    try:
        import qrcode  # type: ignore
    except Exception:
        safe = (url or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        logo_markup = _inline_logo_svg(196, 276, 120, 120) if include_logo else ""
        return (
            "<?xml version='1.0' encoding='UTF-8'?>"
            "<svg xmlns='http://www.w3.org/2000/svg' width='512' height='512' viewBox='0 0 512 512' role='img' aria-label='RelayTV connect'>"
            "<rect width='512' height='512' rx='24' fill='#ffffff'/>"
            "<rect x='32' y='32' width='448' height='448' rx='20' fill='#0f172a' opacity='0.06'/>"
            "<text x='256' y='206' text-anchor='middle' font-size='24' font-family='ui-sans-serif,system-ui,Segoe UI,Arial' fill='#0f172a'>Install qrcode package for scannable QR</text>"
            f"<text x='256' y='242' text-anchor='middle' font-size='14' font-family='ui-monospace,Consolas,Menlo,monospace' fill='#334155'>{safe}</text>"
            + logo_markup
            + "</svg>"
        )

    qr = qrcode.QRCode(  # type: ignore[attr-defined]
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_H,  # type: ignore[attr-defined]
        box_size=1,
        border=2,
    )
    qr.add_data(url)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    modules = len(matrix)
    mod_px = 8
    size = modules * mod_px

    out: list[str] = [
        "<?xml version='1.0' encoding='UTF-8'?>",
        (
            f"<svg xmlns='http://www.w3.org/2000/svg' xmlns:xlink='http://www.w3.org/1999/xlink' "
            f"width='{size}' height='{size}' viewBox='0 0 {size} {size}' role='img' aria-label='RelayTV connect QR'>"
        ),
        f"<rect width='{size}' height='{size}' fill='#ffffff'/>",
    ]
    module_color = "#000000"
    for y, row in enumerate(matrix):
        x = 0
        while x < modules:
            while x < modules and not row[x]:
                x += 1
            if x >= modules:
                break
            start = x
            while x < modules and row[x]:
                x += 1
            run = x - start
            out.append(
                f"<rect x='{start * mod_px}' y='{y * mod_px}' width='{run * mod_px}' height='{mod_px}' fill='{module_color}'/>"
            )

    if include_logo:
        badge = max(56, int(size * 0.24))
        bx = (size - badge) // 2
        by = (size - badge) // 2
        logo = int(badge * 0.72)
        lx = (size - logo) // 2
        ly = (size - logo) // 2
        rad = max(8, int(badge * 0.18))
        out.append(
            f"<rect x='{bx}' y='{by}' width='{badge}' height='{badge}' rx='{rad}' ry='{rad}' fill='#ffffff' stroke='#dbe3f0' stroke-width='2'/>"
        )
        logo_markup = _inline_logo_svg(lx, ly, logo, logo)
        if logo_markup:
            out.append(logo_markup)
        else:
            out.append(
                f"<text x='{size // 2}' y='{(size // 2) + 5}' text-anchor='middle' font-size='{max(10, int(logo * 0.28))}' font-family='ui-sans-serif,system-ui,Segoe UI,Arial' fill='#0f172a' font-weight='700'>RelayTV</text>"
            )

    out.append("</svg>")
    return "".join(out)


def _idle_panel_catalog() -> dict[str, dict[str, object]]:
    return {
        "weather": {
            "title": "Weather",
            "desc": "Current + short outlook",
            "layouts": ["split", "minimal"],
        },
    }


def _idle_html() -> str:
    return r"""<!doctype html>
<html lang="__HTML_LANG__" dir="__HTML_DIR__">
<head>
  <meta charset="utf-8"/>
  <meta name="viewport" content="width=device-width,initial-scale=1"/>
  <title>RelayTV Idle</title>
  <style>
    :root{
      --bg:#08111d;
      --bg2:#0d1827;
      --txt:#eef5ff;
      --muted:#b9cbe4;
      --panel:rgba(13,24,38,.36);
      --panel-strong:rgba(13,24,38,.56);
      --stroke:rgba(205,226,255,.18);
      --stroke-strong:rgba(205,226,255,.28);
      --accent:#57a3ff;
    }
    html{font-size:clamp(12px,1.4815vmin,32px)}
    *{box-sizing:border-box;cursor:none!important}
    html,body{margin:0;height:100%;font-family:Inter,system-ui,Segoe UI,Roboto,Arial,sans-serif;color:var(--txt);cursor:none!important}
    body{
      background:
        radial-gradient(56.25rem 32.5rem at 18% 82%, rgba(25,75,138,.20), transparent 68%),
        radial-gradient(68.75rem 40rem at 50% -12%, rgba(145,190,255,.12), transparent 60%),
        linear-gradient(180deg,var(--bg),var(--bg2));
      overflow:hidden;
      cursor:none!important
    }
    .wrap{height:100%;display:grid;grid-template-rows:auto 1fr auto;gap:1.125rem;padding:1.625rem 1.875rem 1.625rem}
    .top{display:flex;justify-content:center;align-items:flex-start;pointer-events:none;width:100%;overflow:visible}
    .heroLogo{
      display:block;
      width:min(36vw,22.5rem);
      max-width:calc(100vw - 3.75rem);
      height:auto;
      object-fit:contain;
      object-position:center;
      filter:drop-shadow(0 0 1.75rem rgba(133,191,255,.12));
      opacity:.96;
      margin-top:.125rem
    }
    .stage{
      min-height:0;
      display:flex;
      align-items:center;
      justify-content:center
    }
    .heroRail{
      width:min(100%,70rem);
      display:grid;
      gap:1.625rem;
      align-content:center
    }
    .timePanel{
      display:grid;
      grid-template-columns:minmax(0,1fr);
      grid-template-rows:auto auto;
      column-gap:2.125rem;
      row-gap:1.125rem;
      align-items:center;
      min-height:18.75rem;
      padding:.5rem .75rem 0;
    }
    .timePanel.hasWeather{
      grid-template-columns:minmax(0,1fr) minmax(18.75rem,26.875rem);
    }
    .timeMain{
      display:grid;
      justify-items:end;
      align-content:center;
      gap:.625rem;
      padding-inline-end:.75rem
    }
    .timeDivider{
      display:none
    }
    .weatherHeroPanel{
      display:none;
      align-content:center;
      gap:.5rem;
      padding-inline-start:2.125rem;
      position:relative
    }
    .timePanel.hasWeather .weatherHeroPanel{
      display:grid
    }
    .timePanel.hasWeather .weatherHeroPanel::before{
      content:"";
      position:absolute;
      inset-inline-start:0;
      top:0;
      bottom:0;
      width:1px;
      background:linear-gradient(180deg, transparent, rgba(235,242,255,.28), transparent)
    }
    .time{font-size:8rem;font-weight:300;font-variant-numeric:tabular-nums;line-height:.88;letter-spacing:-.05em;text-shadow:0 .625rem 2.25rem rgba(0,0,0,.16)}
    .date{margin-top:0;color:rgba(230,239,251,.86);font-size:2.125rem;letter-spacing:.01em}
    .urls{display:none}
    .pill{
      padding:.625rem 1rem;
      border-radius:999px;
      background:rgba(255,255,255,.04);
      border:1px solid rgba(205,226,255,.16);
      color:#e8f2ff;
      font:600 1.125rem/1.2 ui-monospace,Menlo,monospace
    }
    .forecastStrip{
      grid-column:1 / -1;
      display:none;
      grid-template-columns:minmax(0,1fr);
      align-content:start
    }
    .timePanel.hasWeather .forecastStrip{
      display:grid
    }
    .panel{
      background:none;
      border:none;
      border-radius:0;
      padding:0;
      box-shadow:none;
      backdrop-filter:none
    }
    .cardTitle{font-size:12px;letter-spacing:.16em;text-transform:uppercase;color:rgba(230,241,255,.44)}
    .cardDesc{margin-top:.375rem;color:rgba(197,214,235,.66);font-size:.8125rem}
    .cardValue{margin-top:.75rem;font-size:1.5rem;font-weight:750}
    .weatherNow{
      margin-top:0;
      position:relative;
      padding-inline-end:0;
      display:grid;
      grid-template-columns:auto 1fr;
      gap:1.125rem;
      align-items:center
    }
    .weatherHeading{display:block}
    .weatherHeading .cardDesc{margin-top:.25rem}
    .weatherCurrent{display:block;margin-top:0}
    .weatherTemp{font-size:3.625rem;font-weight:400;line-height:.9;letter-spacing:-.04em}
    .weatherSummary{font-size:1.5rem;color:rgba(230,241,255,.90);margin-top:.25rem}
    .weatherMeta{margin-top:.625rem;display:flex;flex-wrap:wrap;gap:.4375rem .75rem;font-size:.8125rem;color:#dce9ff}
    .weatherMeta b{font-weight:760;color:#f3f8ff}
    .wxHero{
      position:relative;
      top:auto;
      right:auto;
      bottom:auto;
      display:grid;
      justify-items:center;
      align-items:center;
      width:7rem;
      min-width:7rem;
      height:7rem;
      padding-top:0;
      border-radius:0;
      border:none;
      background:none;
      overflow:visible
    }
    .wxHero::before{content:none}
    .wxCode{position:relative;width:7rem;height:7rem;object-fit:contain;filter:drop-shadow(0 .5rem 1rem rgba(0,0,0,.18))}
    .weatherDays{
      margin-top:0;
      padding-top:1.125rem;
      padding-bottom:1.125rem;
      position:relative;
      display:grid;
      grid-template-columns:repeat(auto-fit,minmax(7.375rem,1fr));
      gap:0
    }
    .weatherDays::before,
    .weatherDays::after{
      content:"";
      position:absolute;
      left:0;
      right:0;
      height:1px;
      background:linear-gradient(90deg, transparent, rgba(235,242,255,.28), transparent)
    }
    .weatherDays::before{top:0}
    .weatherDays::after{bottom:0}
    .weatherDay{
      display:grid;
      justify-items:center;
      align-content:center;
      gap:.5rem;
      min-height:8.5rem;
      padding:.875rem .625rem .75rem;
      position:relative
    }
    .weatherDay + .weatherDay::before{
      content:"";
      position:absolute;
      inset-inline-start:0;
      top:1.125rem;
      bottom:1.125rem;
      width:1px;
      background:linear-gradient(180deg, transparent, rgba(235,242,255,.28), transparent)
    }
    .weatherDow{font-size:.875rem;font-weight:700;color:#f0f6ff;text-transform:none;letter-spacing:.01em}
    .weatherCond{display:grid;justify-items:center;gap:.375rem;min-width:0}
    .weatherIcon{width:3.625rem;height:3.625rem;display:block;object-fit:contain}
    .weatherLabel{font-size:.8125rem;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
    .weatherRange{font-size:1.125rem;color:#f1f6ff;font-weight:500;white-space:nowrap}
    .weatherDatapoint{display:none}
    .footer{
      display:flex;
      justify-content:space-between;
      align-items:end;
      gap:1.125rem;
      min-height:3.375rem
    }
    .deviceName{
      font-size:1.875rem;
      font-weight:700;
      letter-spacing:.01em;
      color:#edf5ff;
      text-shadow:0 .375rem 1.5rem rgba(0,0,0,.25)
    }
    .statusWrap{
      display:grid;
      justify-items:end;
      gap:.3125rem;
      min-width:0;
      max-width:100%
    }
    .footerStatus{
      color:rgba(221,233,248,.7);
      font-size:.875rem;
      letter-spacing:.14em;
      text-transform:uppercase;
      max-width:100%;
      white-space:nowrap;
      overflow:hidden;
      text-overflow:ellipsis
    }
    /* Keep the status line clear of the fixed QR card */
    body.hasQr .footer{padding-inline-end:calc(var(--idleQrSizePx,10.5rem) + 1.5rem)}
    @media (max-width:760px){
      body.hasQr .footer{padding-inline-end:calc(var(--idleQrSizeMobilePx,7.25rem) + 1.25rem)}
    }
    .footerMeta{
      color:rgba(197,214,235,.56);
      font-size:.75rem;
      letter-spacing:.08em;
      text-transform:uppercase
    }
    @media (max-width:760px){
      html{font-size:16px}
      .wrap{padding:18px 18px 20px}
      .stage{align-items:start}
      .heroRail{width:100%;justify-self:stretch}
      .heroLogo{width:min(92vw,360px);max-width:calc(100vw - 36px)}
      .timePanel{grid-template-columns:minmax(0,1fr);grid-template-rows:auto auto auto;row-gap:18px;min-height:0;padding-top:0}
      .timeMain{justify-items:start;padding-inline-end:0}
      .timeDivider{display:none}
      .weatherHeroPanel{padding-inline-start:0}
      .time{font-size:78px}
      .date{font-size:22px}
      .pill{font-size:13px;padding:8px 12px}
      .footer{align-items:start;flex-direction:column;gap:8px}
      .statusWrap{justify-items:start}
      .deviceName{font-size:22px}
      .weatherNow{grid-template-columns:1fr;justify-items:start}
      .wxHero{width:84px;min-width:84px;height:84px}
      .wxCode{width:84px;height:84px}
      .weatherDays{grid-template-columns:repeat(3,minmax(0,1fr))}
      .weatherDay{min-height:122px}
      .weatherDay + .weatherDay::before{top:14px;bottom:14px}
    }
    .hidden{display:none !important}
    .idleQrWrap{
      position:fixed;inset-inline-end:1.125rem;bottom:1.125rem;z-index:40;
      display:flex;flex-direction:column;align-items:center;gap:.5rem;
      background:rgba(8,15,27,.84);border:1px solid rgba(116,162,230,.28);border-radius:.875rem;
      padding:.625rem .625rem .5rem;box-shadow:0 .875rem 1.75rem rgba(0,0,0,.38);backdrop-filter:blur(.375rem)
    }
    .idleQrImg{
      width:var(--idleQrSizePx,10.5rem);height:var(--idleQrSizePx,10.5rem);display:block;background:#fff;border-radius:.625rem;
      border:1px solid rgba(116,162,230,.32)
    }
    .idleQrLabel{
      max-width:calc(var(--idleQrSizePx,10.5rem) + .25rem);color:#d8e8ff;font-size:.6875rem;line-height:1.2;text-align:center;
      white-space:nowrap;overflow:hidden;text-overflow:ellipsis
    }
    @media (max-width:760px){
      .idleQrWrap{inset-inline-end:10px;bottom:10px;padding:8px 8px 6px}
      .idleQrImg{width:var(--idleQrSizeMobilePx,7.25rem);height:var(--idleQrSizeMobilePx,7.25rem)}
      .idleQrLabel{max-width:calc(var(--idleQrSizeMobilePx,7.25rem) + 2px);font-size:10px}
    }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="top">
      <img class="heroLogo" src="/pwa/brand/banner.png" alt="RelayTV banner"/>
    </div>
    <section class="stage">
      <div class="heroRail">
        <section class="timePanel">
          <div class="timeMain">
            <div id="clock" class="time" dir="ltr">--:--</div>
            <div id="date" class="date">---</div>
            <div id="urls" class="urls" dir="ltr"></div>
          </div>
          <div class="timeDivider"></div>
          <div id="weatherHeroPanel" class="weatherHeroPanel"></div>
          <div id="forecastStrip" class="forecastStrip"></div>
        </section>
      </div>
    </section>
    <div class="footer">
      <div id="idleDeviceName" class="deviceName">RelayTV</div>
      <div class="statusWrap">
        <div id="now" class="footerStatus" data-i18n="tv.idle.status_idle">__IDLE_STATUS_TEXT__</div>
        <div id="idleFooterMeta" class="footerMeta" data-i18n="tv.idle.dashboard_subtitle">__IDLE_SUBTITLE_TEXT__</div>
      </div>
    </div>
  </div>
  <div id="idleQrWrap" class="idleQrWrap hidden" aria-hidden="true">
    <img id="idleQrImg" class="idleQrImg" src="" alt="__IDLE_QR_ALT__" data-i18n-aria-label="tv.idle.scan_qr_alt"/>
    <div id="idleQrLabel" class="idleQrLabel" dir="ltr"></div>
  </div>
  <script>
    window.RELAYTV_I18N = __I18N_BOOTSTRAP__;
    const CATALOG = __IDLE_CATALOG__;
    const CLOCK_OFFSET_MINUTES = Number(__CLOCK_OFFSET_MINUTES__) || 0;
    const SERVER_NOW_MS = Number(__SERVER_NOW_MS__) || Date.now();
    const CLOCK_SKEW_MS = SERVER_NOW_MS - Date.now();
    let __idleQrEnabled = true;
    let __idleQrSize = 168;
    let __idleQrUrl = '';

    const IDLE_RTL_LANGS = new Set(['ar','dv','fa','he','ku','ps','sd','ug','ur','yi']);
    const IDLE_RTL_SCRIPTS = new Set(['Arab','Hebr','Syrc','Thaa']);
    const IDLE_CLOCK_FORMATS = new Set(['auto','12h','24h']);

    function _normIdleLocale(raw, allowAuto=true){
      if (raw === null || raw === undefined || typeof raw === 'boolean') return allowAuto ? 'auto' : 'en';
      const txt = String(raw).trim().replace(/_/g, '-');
      if (!txt) return allowAuto ? 'auto' : 'en';
      if (txt.toLowerCase() === 'auto') return allowAuto ? 'auto' : 'en';
      if (txt.toLowerCase() === 'x-pseudo') return 'x-pseudo';
      if (!/^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$/.test(txt)) return allowAuto ? 'auto' : 'en';
      const parts = txt.split('-');
      parts[0] = parts[0].toLowerCase();
      for (let i = 1; i < parts.length; i += 1) {
        if (/^[A-Za-z]{4}$/.test(parts[i])) {
          parts[i] = parts[i].charAt(0).toUpperCase() + parts[i].slice(1).toLowerCase();
        } else if (/^(?:[A-Za-z]{2}|[0-9]{3})$/.test(parts[i])) {
          parts[i] = parts[i].toUpperCase();
        } else {
          parts[i] = parts[i].toLowerCase();
        }
      }
      return parts.join('-');
    }

    function _normIdleClockFormat(raw){
      const txt = String(raw ?? '').trim().toLowerCase();
      return IDLE_CLOCK_FORMATS.has(txt) ? txt : 'auto';
    }

    function _isIdleRtl(locale){
      const norm = _normIdleLocale(locale, false);
      if (!norm || norm === 'x-pseudo') return false;
      const supported = Array.isArray(__i18nState.supported) ? __i18nState.supported : [];
      const found = supported.find((item) => item && String(item.code || '').toLowerCase() === norm.toLowerCase());
      if (found && (found.dir === 'rtl' || found.dir === 'ltr')) return found.dir === 'rtl';
      const parts = norm.split('-');
      if (IDLE_RTL_LANGS.has(parts[0])) return true;
      if (parts.length > 1 && IDLE_RTL_SCRIPTS.has(parts[1])) return true;
      return false;
    }

    const __bootI18n = (window.RELAYTV_I18N && typeof window.RELAYTV_I18N === 'object') ? window.RELAYTV_I18N : {};
    const __i18nState = {
      locale: _normIdleLocale(__bootI18n.locale || 'en', false),
      catalogLocale: _normIdleLocale(__bootI18n.catalog_locale || __bootI18n.locale || 'en', false),
      clockFormat: _normIdleClockFormat(__bootI18n.clock_format),
      assetVersion: String(__bootI18n.asset_version || ''),
      supported: Array.isArray(__bootI18n.supported) ? __bootI18n.supported : [{code:'en', dir:'ltr'}],
      messages: Object.assign({}, (__bootI18n.messages && typeof __bootI18n.messages === 'object') ? __bootI18n.messages : {}),
      fallbackMessages: {},
      catalogCache: new Map(),
      pluralCache: new Map(),
      rev: 0,
      syncGen: 0,
      pendingKey: '',
      pendingPromise: null,
    };
    if (__i18nState.catalogLocale === 'en') {
      __i18nState.fallbackMessages = Object.assign({}, __i18nState.messages);
    }
    if (Object.keys(__i18nState.messages).length) {
      __i18nState.catalogCache.set(__i18nState.catalogLocale, Object.assign({}, __i18nState.messages));
    }

    function _idleIntlLocale(){
      return (!__i18nState.locale || __i18nState.locale === 'x-pseudo') ? 'en' : __i18nState.locale;
    }

    function _idlePluralCat(locale, count){
      const loc = (!locale || locale === 'x-pseudo') ? 'en' : locale;
      let pr = __i18nState.pluralCache.get(loc);
      if (!pr) {
        try { pr = new Intl.PluralRules(loc); } catch (_e) { pr = new Intl.PluralRules('en'); }
        __i18nState.pluralCache.set(loc, pr);
      }
      try { return pr.select(count); } catch (_e) { return count === 1 ? 'one' : 'other'; }
    }

    function _idleT(key, vars){
      if (!key) return '';
      const active = __i18nState.messages || {};
      const fallback = __i18nState.fallbackMessages || {};
      let tmpl = null;
      if (vars && typeof vars === 'object' && typeof vars.count === 'number' && Number.isFinite(vars.count)) {
        const cat = _idlePluralCat(__i18nState.locale, vars.count);
        tmpl = active[`${key}_${cat}`] || active[`${key}_other`] || active[key];
        if (!tmpl) {
          const enCat = _idlePluralCat('en', vars.count);
          tmpl = fallback[`${key}_${enCat}`] || fallback[`${key}_other`] || fallback[key];
        }
      } else {
        tmpl = active[key] || fallback[key] || null;
      }
      if (typeof tmpl !== 'string' || !tmpl) return key;
      if (!vars || typeof vars !== 'object' || !tmpl.includes('{')) return tmpl;
      return tmpl.replace(/\{([A-Za-z0-9_]+)\}/g, (full, name) => (
        Object.prototype.hasOwnProperty.call(vars, name) && vars[name] !== undefined && vars[name] !== null
          ? String(vars[name])
          : full
      ));
    }

    function _matchIdleCatalogCode(locale){
      const norm = _normIdleLocale(locale, false);
      if (norm === 'x-pseudo') return 'x-pseudo';
      const supported = Array.isArray(__i18nState.supported) ? __i18nState.supported : [];
      const byLower = new Map();
      const byBase = new Map();
      for (const entry of supported) {
        const code = _normIdleLocale(entry && entry.code, false);
        if (!code) continue;
        byLower.set(code.toLowerCase(), code);
        const base = code.split('-')[0].toLowerCase();
        if (!byBase.has(base)) byBase.set(base, code);
      }
      const parts = norm.split('-');
      const candidates = [norm];
      if (parts.length > 2) candidates.push(`${parts[0]}-${parts[1]}`);
      candidates.push(parts[0]);
      for (const cand of candidates) {
        const hit = byLower.get(cand.toLowerCase());
        if (hit) return hit;
      }
      return byBase.get(parts[0].toLowerCase()) || 'en';
    }

    async function _fetchIdleCatalog(code){
      if (__i18nState.catalogCache.has(code)) return __i18nState.catalogCache.get(code);
      const qs = __i18nState.assetVersion ? `?v=${encodeURIComponent(__i18nState.assetVersion)}` : '';
      const res = await fetch(`/static/locales/${encodeURIComponent(code)}.json${qs}`, {cache:'default'});
      if (!res.ok) throw new Error(`locale ${code} ${res.status}`);
      const data = await res.json();
      if (data && typeof data === 'object') {
        __i18nState.catalogCache.set(code, Object.assign({}, data));
        return data;
      }
      return null;
    }

    function _applyIdleStaticChrome(){
      const metaEl = document.getElementById('idleFooterMeta');
      const subtitle = _idleT('tv.idle.dashboard_subtitle');
      if (metaEl && metaEl.textContent !== subtitle) metaEl.textContent = subtitle;
      const qrImg = document.getElementById('idleQrImg');
      const qrAlt = _idleT('tv.idle.scan_qr_alt');
      if (qrImg && qrImg.getAttribute('alt') !== qrAlt) qrImg.setAttribute('alt', qrAlt);
    }

    async function _syncIdleLocale(settings){
      // refresh() runs on a 4s interval and can overlap a slow catalog fetch
      // (weather alone may take 9s), so every new target claims a generation.
      // Duplicate polls for the same in-flight target coalesce onto it, while
      // any newer different target -- even a no-op return to the current
      // locale -- invalidates older in-flight switches so a late catalog never
      // overwrites the locale the TV was told to show more recently.
      const rawLoc = settings && settings.locale !== undefined ? settings.locale : 'auto';
      const pref = _normIdleLocale(rawLoc, true);
      const nextLocale = pref === 'auto' ? 'en' : pref;
      const nextClock = _normIdleClockFormat(settings && settings.clock_format);
      const nextCatalog = _matchIdleCatalogCode(nextLocale);
      const targetKey = `${nextLocale}|${nextClock}|${nextCatalog}`;
      if (__i18nState.pendingPromise && __i18nState.pendingKey === targetKey) {
        return await __i18nState.pendingPromise;
      }
      const gen = ++__i18nState.syncGen;
      __i18nState.pendingKey = '';
      __i18nState.pendingPromise = null;
      if (
        nextLocale === __i18nState.locale
        && nextClock === __i18nState.clockFormat
        && nextCatalog === __i18nState.catalogLocale
      ) {
        return;
      }
      const run = (async () => {
        let loadedCatalog = nextCatalog === __i18nState.catalogLocale;
        let catData = null;
        if (!loadedCatalog) {
          try {
            if (!Object.keys(__i18nState.fallbackMessages).length && nextCatalog !== 'en') {
              try {
                const enData = await _fetchIdleCatalog('en');
                if (enData && !Object.keys(__i18nState.fallbackMessages).length) {
                  __i18nState.fallbackMessages = Object.assign({}, enData);
                }
              } catch (_enErr) {
                // Preserve existing fallbackMessages if English catalog fetch fails.
              }
            }
            catData = await _fetchIdleCatalog(nextCatalog);
          } catch (_e) {
            catData = null;
          }
        }
        if (gen !== __i18nState.syncGen) return;
        if (catData) {
          __i18nState.messages = Object.assign({}, __i18nState.fallbackMessages, catData);
          if (nextCatalog === 'en') __i18nState.fallbackMessages = Object.assign({}, catData);
          __i18nState.catalogLocale = nextCatalog;
          loadedCatalog = true;
        }
        if (!loadedCatalog) {
          if (Object.keys(__i18nState.fallbackMessages).length) {
            __i18nState.messages = Object.assign({}, __i18nState.fallbackMessages);
            __i18nState.catalogLocale = 'en';
          }
          if (nextLocale === 'x-pseudo') {
            // Pseudo-locale is gated off on production servers; fall back to English cleanly.
            __i18nState.locale = 'en';
          }
        }
        if (!(nextLocale === 'x-pseudo' && __i18nState.catalogLocale !== 'x-pseudo')) {
          __i18nState.locale = nextLocale;
        }
        __i18nState.clockFormat = nextClock;
        __i18nState.rev += 1;
        const dir = _isIdleRtl(__i18nState.locale) ? 'rtl' : 'ltr';
        if (document.documentElement) {
          document.documentElement.lang = __i18nState.locale;
          document.documentElement.dir = dir;
        }
        if (window.RELAYTV_I18N && typeof window.RELAYTV_I18N === 'object') {
          window.RELAYTV_I18N.locale = __i18nState.locale;
          window.RELAYTV_I18N.dir = dir;
          window.RELAYTV_I18N.clock_format = __i18nState.clockFormat;
          window.RELAYTV_I18N.messages = __i18nState.messages;
        }
        _applyIdleStaticChrome();
        tick();
      })();
      __i18nState.pendingKey = targetKey;
      __i18nState.pendingPromise = run;
      try {
        await run;
      } finally {
        if (__i18nState.pendingPromise === run) {
          __i18nState.pendingKey = '';
          __i18nState.pendingPromise = null;
        }
      }
    }

    function _serverClockDate(){
      return new Date(Date.now() + CLOCK_SKEW_MS + (CLOCK_OFFSET_MINUTES * 60000));
    }
    function _fmtClockTime(date){
      const deviceLocale = _idleIntlLocale();
      const fmt = __i18nState.clockFormat;
      const opts = {
        timeZone: 'UTC',
        hour: fmt === '24h' ? '2-digit' : 'numeric',
        minute: '2-digit',
      };
      if (fmt === '12h') opts.hour12 = true;
      else if (fmt === '24h') opts.hour12 = false;
      try {
        return new Intl.DateTimeFormat(deviceLocale, opts).format(date);
      } catch (_e) {
        const h24 = date.getUTCHours();
        const min = String(date.getUTCMinutes()).padStart(2, '0');
        if (fmt === '24h') return `${String(h24).padStart(2, '0')}:${min}`;
        const h12 = (h24 % 12) || 12;
        return `${h12}:${min} ${h24 >= 12 ? 'PM' : 'AM'}`;
      }
    }
    function _fmtClockDate(date){
      const deviceLocale = _idleIntlLocale();
      try {
        return new Intl.DateTimeFormat(deviceLocale, {
          timeZone: 'UTC',
          weekday: 'long',
          month: 'long',
          day: 'numeric',
        }).format(date);
      } catch (_e) {
        return date.toISOString().slice(0, 10);
      }
    }
    function tick(){
      const d=_serverClockDate();
      const clockEl = document.getElementById('clock');
      const timeStr = _fmtClockTime(d);
      if (clockEl && clockEl.textContent !== timeStr) {
        clockEl.textContent = timeStr;
      }
      const dateEl = document.getElementById('date');
      const dateStr = _fmtClockDate(d);
      if (dateEl && dateEl.textContent !== dateStr) {
        dateEl.textContent = dateStr;
      }
    }
    _applyIdleStaticChrome();
    setInterval(tick,1000); tick();

    function _applyIdleQrSizing(px){
      let size = Number(px);
      if (!Number.isFinite(size)) size = 168;
      size = Math.max(96, Math.min(280, Math.round(size)));
      __idleQrSize = size;
      const mobile = Math.max(88, Math.min(220, Math.round(size * 0.7)));
      const root = document.documentElement;
      if (root && root.style) {
        root.style.setProperty('--idleQrSizePx', `${size / 16}rem`);
        root.style.setProperty('--idleQrSizeMobilePx', `${mobile / 16}rem`);
      }
    }
    _applyIdleQrSizing(__idleQrSize);

    function setIdleQr(url){
      const wrap = document.getElementById('idleQrWrap');
      const img = document.getElementById('idleQrImg');
      const label = document.getElementById('idleQrLabel');
      if (!wrap || !img || !label) return;
      const show = !!(__idleQrEnabled && url && String(url).trim());
      document.body.classList.toggle('hasQr', show);
      if (!show) {
        wrap.classList.add('hidden');
        wrap.setAttribute('aria-hidden', 'true');
        return;
      }
      const target = String(url || '').trim();
      if (__idleQrUrl !== target) {
        __idleQrUrl = target;
        img.src = `/qr/connect.svg?logo=1&u=${encodeURIComponent(target)}&ts=${Date.now()}`;
      }
      const targetLabel = target.replace(/^https?:\/\//i, '');
      if (label.textContent !== targetLabel) {
        label.textContent = targetLabel;
      }
      wrap.classList.remove('hidden');
      wrap.setAttribute('aria-hidden', 'false');
    }

    async function refreshUrls(){
      try{
        const r=await fetch('/x11/host_urls',{cache:'no-store'});
        const j=await r.json();
        const el=document.getElementById('urls');
        const src=((j.public_urls&&j.public_urls.length)?j.public_urls:(j.urls||[])).filter(u=>!u.includes('127.0.0.1')&&!u.includes('localhost'));
        if (el){
          el.innerHTML='';
          src.slice(0,4).forEach(u=>{ const p=document.createElement('div'); p.className='pill'; p.textContent=u; el.appendChild(p); });
        }
        setIdleQr(src[0] || '');
      }catch(_e){
        setIdleQr('');
      }
    }
    setInterval(refreshUrls,30000); refreshUrls();

    function wxCodeToAsset(code, isDay=true){
      if (code === 0) return isDay ? 'clear_day.svg' : 'clear_night.svg';
      if (code === 1) return isDay ? 'mostly_clear_day.svg' : 'mostly_clear_night.svg';
      if (code === 2) return isDay ? 'partly_cloudy_day.svg' : 'partly_cloudy_night.svg';
      if (code === 3) return 'cloudy.svg';
      if ([45,48].includes(code)) return 'haze_fog_dust_smoke.svg';
      if ([51,53,55,56,57].includes(code)) return 'drizzle.svg';
      if ([61,63,80,81].includes(code)) return 'showers_rain.svg';
      if ([65,82].includes(code)) return 'heavy_rain.svg';
      if ([66,67].includes(code)) return 'mixed_rain_hail_sleet.svg';
      if ([71,73,85].includes(code)) return 'flurries.svg';
      if ([75,86].includes(code)) return 'heavy_snow.svg';
      if (code === 77) return 'icy.svg';
      if (code === 95) return 'thunderstorms.svg';
      if ([96,99].includes(code)) return 'strong_thunderstorms.svg';
      return 'not-available.svg';
    }

    function wxTheme(){
      try{
        return (window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches) ? 'light' : 'dark';
      }catch(_e){
        return 'dark';
      }
    }

    function wxAssetImg(code, isDay, className='weatherIcon'){
      const asset = wxCodeToAsset(code, isDay);
      const label = escIdleHtml(wxCodeToLabel(code));
      const theme = wxTheme();
      return `<img class="${className}" src="/pwa/weather/${asset}?theme=${encodeURIComponent(theme)}" alt="${label}" loading="lazy" decoding="async"/>`;
    }

    function wxCodeToLabel(code){
      const num = Number(code);
      if (!Number.isFinite(num) || num < 0) return _idleT('tv.weather.weather_unavailable');
      if (num === 0) return _idleT('tv.weather.clear');
      if ([1,2].includes(num)) return _idleT('tv.weather.partly_cloudy');
      if (num === 3) return _idleT('tv.weather.overcast');
      if ([45,48].includes(num)) return _idleT('tv.weather.fog');
      if ([51,53,55,56,57].includes(num)) return _idleT('tv.weather.drizzle');
      if ([61,63,65,80,81,82].includes(num)) return _idleT('tv.weather.rain');
      if ([66,67].includes(num)) return _idleT('tv.weather.freezing_rain');
      if ([71,73,75,77,85,86].includes(num)) return _idleT('tv.weather.snow');
      if ([95,96,99].includes(num)) return _idleT('tv.weather.thunderstorm');
      return _idleT('tv.weather.mixed');
    }

    async function fetchWeather(settings){
      const w = settings?.weather || {};
      const lat = Number.isFinite(Number(w.latitude)) ? Number(w.latitude) : 40.7128;
      const lon = Number.isFinite(Number(w.longitude)) ? Number(w.longitude) : -74.006;
      const forecastDays = [1,3,7].includes(Number(w.forecast_days)) ? Number(w.forecast_days) : 7;
      const units = (w.units === 'metric') ? 'celsius' : 'fahrenheit';
      const windUnits = (w.units === 'metric') ? 'kmh' : 'mph';
      const url = `https://api.open-meteo.com/v1/forecast?latitude=${lat}&longitude=${lon}&current=temperature_2m,weather_code,is_day,apparent_temperature,wind_speed_10m&daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,wind_speed_10m_max&temperature_unit=${units}&wind_speed_unit=${windUnits}&forecast_days=${forecastDays}`;
      const r = await fetch(url, {cache:'no-store'});
      if (!r.ok) throw new Error('weather fetch failed');
      return await r.json();
    }

    const WEATHER_REFRESH_MS = 180000; // 3 minutes
    const WEATHER_REQUEST_TIMEOUT_MS = 9000;
    let __weatherCache = null;
    let __weatherCacheAt = 0;
    let __weatherInflight = null;
    let __weatherSig = '';
    let __idlePanelsRenderSig = '';

    function weatherSignature(settings){
      const w = settings?.weather || {};
      const lat = Number.isFinite(Number(w.latitude)) ? Number(w.latitude).toFixed(4) : '40.7128';
      const lon = Number.isFinite(Number(w.longitude)) ? Number(w.longitude).toFixed(4) : '-74.0060';
      const units = (w.units === 'metric') ? 'metric' : 'imperial';
      const days = [1,3,7].includes(Number(w.forecast_days)) ? String(Number(w.forecast_days)) : '7';
      return `${lat}|${lon}|${units}|${days}`;
    }

    function weatherViewSignature(settings, weatherData){
      const w = settings?.weather || {};
      const location = String(w.location_name || '').trim();
      const hasCurrent = !!(weatherData && weatherData.current);
      return `${weatherSignature(settings)}|${location}|${__weatherCacheAt}|${hasCurrent ? '1' : '0'}|${__i18nState.locale}|${__i18nState.clockFormat}|${__i18nState.rev}`;
    }

    async function weatherForIdle(settings){
      const sig = weatherSignature(settings);
      if (sig !== __weatherSig) {
        __weatherSig = sig;
        __weatherCache = null;
        __weatherCacheAt = 0;
      }

      const now = Date.now();
      if (__weatherCache && (now - __weatherCacheAt) < WEATHER_REFRESH_MS) {
        return __weatherCache;
      }
      if (__weatherInflight) {
        try { return await __weatherInflight; } catch(_e) {}
      }

      __weatherInflight = (async () => {
        try {
          const timeout = new Promise((_, reject) => setTimeout(() => reject(new Error('weather timeout')), WEATHER_REQUEST_TIMEOUT_MS));
          const fresh = await Promise.race([fetchWeather(settings), timeout]);
          __weatherCache = fresh;
          __weatherCacheAt = Date.now();
          return fresh;
        } catch (_e) {
          // Keep last good weather data visible during API/rate-limit hiccups.
          if (__weatherCache) return __weatherCache;
          return null;
        } finally {
          __weatherInflight = null;
        }
      })();
      return await __weatherInflight;
    }

    function escIdleHtml(v){
      return String(v ?? '').replace(/[&<>"']/g, (ch) => (
        ch === '&' ? '&amp;' : ch === '<' ? '&lt;' : ch === '>' ? '&gt;' : ch === '"' ? '&quot;' : '&#39;'
      ));
    }

    function _fmtForecastWeekday(isoDate){
      const d = new Date(`${isoDate}T00:00:00Z`);
      if (!Number.isFinite(d.getTime())) return '--';
      try {
        return new Intl.DateTimeFormat(_idleIntlLocale(), {timeZone: 'UTC', weekday: 'short'}).format(d);
      } catch (_e) {
        return d.toLocaleDateString([], {timeZone: 'UTC', weekday: 'short'});
      }
    }

    function renderWeatherCard(heroCard, forecastCard, panel, settings, weatherData){
      const wset = settings?.weather || {};
      const unitSym = (wset.units === 'metric') ? '°C' : '°F';
      if (!weatherData || !weatherData.current){
        heroCard.innerHTML = `<div class="cardTitle">${escIdleHtml(_idleT('tv.weather.unknown'))}</div><div class="cardDesc">${escIdleHtml(_idleT('tv.weather.live_forecast_unavailable'))}</div><div class="cardValue">${wxAssetImg(-1, true, "weatherIcon")} --</div>`;
        forecastCard.innerHTML = '';
        return;
      }
      const cur = weatherData.current;
      const temp = Number(cur.temperature_2m);
      const feelsLike = Number(cur.apparent_temperature);
      const windNow = Number(cur.wind_speed_10m);
      const code = Number(cur.weather_code);
      const days = [1,3,7].includes(Number(wset.forecast_days)) ? Number(wset.forecast_days) : 7;
      const layout = (panel.layout||'split');
      const daily = weatherData.daily || {};
      const times = Array.isArray(daily.time) ? daily.time : [];
      const mins = Array.isArray(daily.temperature_2m_min) ? daily.temperature_2m_min : [];
      const maxs = Array.isArray(daily.temperature_2m_max) ? daily.temperature_2m_max : [];
      const codes = Array.isArray(daily.weather_code) ? daily.weather_code : [];
      const rainChance = Array.isArray(daily.precipitation_probability_max) ? daily.precipitation_probability_max : [];
      const winds = Array.isArray(daily.wind_speed_10m_max) ? daily.wind_speed_10m_max : [];
      const isDay = Number(cur.is_day) === 1;
      const icon = wxAssetImg(code, isDay, "wxCode");
      const location = escIdleHtml(String(wset.location_name || '').trim());
      const windUnit = (wset.units === 'metric') ? 'km/h' : 'mph';
      const safeTemp = Number.isFinite(temp) ? `${Math.round(temp)}${unitSym}` : '--';
      const safeFeels = Number.isFinite(feelsLike) ? `${Math.round(feelsLike)}${unitSym}` : '--';
      const feelsCopy = escIdleHtml(_idleT('tv.weather.feels_like', {temp: safeFeels}));
      const windCopy = escIdleHtml(
        Number.isFinite(windNow)
          ? _idleT('tv.weather.wind', {speed: Math.round(windNow), unit: windUnit})
          : _idleT('tv.weather.wind', {speed: '--', unit: ''}).trim()
      );
      const forecast = times.slice(0, days).map((t, i) => {
        const dow = escIdleHtml(_fmtForecastWeekday(t));
        const lo = Number(mins[i]);
        const hi = Number(maxs[i]);
        const c = Number(codes[i]);
        const rain = Number(rainChance[i]);
        const wind = Number(winds[i]);
        const condLabel = escIdleHtml(wxCodeToLabel(c));
        const range = `${Number.isFinite(hi) ? Math.round(hi) : '--'}${unitSym}/${Number.isFinite(lo) ? Math.round(lo) : '--'}${unitSym}`;
        const rainText = escIdleHtml(Number.isFinite(rain) ? _idleT('tv.weather.rain_chance', {percent: Math.round(rain)}) : '--');
        const windText = escIdleHtml(Number.isFinite(wind) ? _idleT('tv.weather.wind', {speed: Math.round(wind), unit: windUnit}) : '--');
        return `<div class="weatherDay"><div class="weatherDow">${dow}</div><div class="weatherCond">${wxAssetImg(c, true)}<div class="weatherLabel">${condLabel}</div></div><div class="weatherRange" dir="ltr">${range}</div><div class="weatherDatapoint rain">${rainText}</div><div class="weatherDatapoint wind">${windText}</div></div>`;
      }).join('');
      heroCard.innerHTML = `
        <div class="weatherHero">
          <div class="weatherNow">
            <div class="wxHero">${icon}</div>
            <div class="weatherCurrent">
              <div class="weatherTemp" dir="ltr">${safeTemp}</div>
              <div class="weatherSummary">${escIdleHtml(wxCodeToLabel(code))}</div>
              <div class="cardDesc">${location || escIdleHtml(_idleT('tv.weather.local_forecast'))}</div>
              <div class="weatherMeta"><span>${feelsCopy}</span><span>${windCopy}</span></div>
            </div>
          </div>
        </div>
      `;
      const unavailAlt = escIdleHtml(_idleT('tv.weather.weather_unavailable'));
      forecastCard.innerHTML = `<div class="weatherDays">${forecast || `<div class="weatherDay"><div class="weatherDow">--</div><img class="weatherIcon" src="/pwa/weather/not-available.svg" alt="${unavailAlt}"/><div class="weatherRange">--</div></div>`}</div>`;
    }

    function renderPanels(cfg, settings, weatherData){
      const timePanel = document.querySelector('.timePanel');
      const hero=document.getElementById('weatherHeroPanel');
      const forecast=document.getElementById('forecastStrip');
      if (!hero || !forecast || !timePanel) return;
      const weatherPanel = ((cfg && cfg.weather) || {});
      const weatherLayout = String(weatherPanel.layout || 'split');
      const renderSig = weatherPanel.enabled
        ? `weather|${weatherLayout}|${weatherViewSignature(settings, weatherData)}`
        : 'weather|disabled';
      if (renderSig === __idlePanelsRenderSig) return;
      __idlePanelsRenderSig = renderSig;
      timePanel.classList.toggle('hasWeather', !!weatherPanel.enabled);
      hero.innerHTML='';
      forecast.innerHTML='';
      if (!weatherPanel.enabled) return;
      renderWeatherCard(hero, forecast, weatherPanel, settings, weatherData);
    }

    let __cachedSettings = null;
    let __cachedSettingsAt = 0;

    async function getSettings(){
      const now = Date.now();
      if (__cachedSettings && (now - __cachedSettingsAt) < 4000) {
        return __cachedSettings;
      }
      try {
        const setRes = await fetch('/settings', {cache:'no-store'});
        __cachedSettings = await setRes.json();
        __cachedSettingsAt = now;
      } catch (_e) {}
      return __cachedSettings || {};
    }

    async function refresh(){
      try{
        const [settings, stRes] = await Promise.all([getSettings(), fetch('/status',{cache:'no-store'})]);
        await _syncIdleLocale(settings);
        const st=await stRes.json();
        const name = (settings.device_name || st.device_name || 'RelayTV');
        const dn = document.getElementById('idleDeviceName');
        if (dn && dn.textContent !== name) dn.textContent = name;
        __idleQrEnabled = (settings.idle_qr_enabled !== false);
        _applyIdleQrSizing(settings.idle_qr_size);
        if (!__idleQrEnabled) setIdleQr('');
        else if (__idleQrUrl) setIdleQr(__idleQrUrl);
        let weatherData = null;
        if (((settings.idle_panels||{}).weather||{}).enabled) {
          weatherData = await weatherForIdle(settings);
        }
        renderPanels(settings.idle_panels||{}, settings, weatherData);
        const np=st.now_playing||null;
        // Only live sessions may say Now Playing; a retained item after close
        // is "Ended", not something still on the screen.
        const sessState = String(st.state || '').trim().toLowerCase();
        const npTitle = np ? String(np.title || np.url || _idleT('remote.play')) : '';
        let nowText = _idleT('tv.idle.status_idle');
        if (np && (st.playing || st.paused || sessState === 'playing' || sessState === 'paused')) {
          nowText = (st.paused || sessState === 'paused')
            ? _idleT('tv.idle.status_paused', {title: npTitle})
            : _idleT('tv.idle.status_now_playing', {title: npTitle});
        } else if (np && sessState === 'closed') {
          nowText = _idleT('tv.idle.status_ended', {title: npTitle});
        }
        const nowEl = document.getElementById('now');
        if (nowEl && nowEl.textContent !== nowText) {
          nowEl.textContent = nowText;
        }
      }catch(_e){}
    }
    setInterval(refresh,4000); refresh();
  </script>
</body>
</html>"""


_X11_OVERLAY_HTML = r"""<!doctype html>
<html lang="__HTML_LANG__" dir="__HTML_DIR__">
<head>
  <meta charset="utf-8"/>
  <meta name="viewport" content="width=device-width,initial-scale=1"/>
  <title>RelayTV Overlay</title>
  <style>
    :root{
      --overlay-debug-bg:__OVERLAY_DEBUG_BG__;
      --bg0:#070b13;
      --bg1:#0b1220;
      --card:rgba(15,22,36,.72);
      --card-border:rgba(42,168,255,.22);
      --txt:rgba(241,247,255,.96);
      --muted:rgba(208,222,245,.72);
      --accent:#2aa8ff;
      --ok:#33d18f;
      --warn:#ffbf43;
      --err:#ff6f91;
      --shadow:0 22px 44px rgba(0,0,0,.40);
      --radius:20px;
      --overlay-scale:1;
      --toast-width:620px;
      --toast-media-width:540px;
      --toast-min-width:420px;
      --toast-center-width:540px;
      --toast-min-height:112px;
      --toast-gap:14px;
      --toast-edge-x:56px;
      --toast-edge-y:44px;
      --toast-pad-y:14px;
      --toast-pad-x:16px;
      --toast-content-pad-right:12px;
      --toast-radius:26px;
      --toast-shadow-y:20px;
      --toast-shadow-blur:48px;
      --toast-top-gap:22px;
      --toast-tile-size:84px;
      --toast-tile-radius:18px;
      --toast-icon-size:56px;
      --toast-title-font:25px;
      --toast-single-font:23px;
      --toast-text-font:19px;
      --toast-text-gap:5px;
      --toast-link-font:17px;
      --toast-link-gap:6px;
      --toast-image-gap:14px;
      --toast-image-height:286px;
      --toast-image-radius:16px;
      --toast-enter-dist:180px;
      --toast-exit-dist:260px;
      --toast-rim-width:1.5px;
      --toast-glint-w:150px;
      --toast-glint-h:3px;
    }
    html,body{height:100%;margin:0;overflow:hidden;background:var(--overlay-debug-bg);color:var(--txt);font-family:Inter,system-ui,-apple-system,Segoe UI,Roboto,Arial,sans-serif;cursor:none!important;-webkit-font-smoothing:antialiased;}
    body *{cursor:none!important;}
    body,.stage{pointer-events:none;}
    .stage{position:fixed;inset:0;opacity:0;visibility:hidden;transition:opacity .20s ease,visibility .20s ease;}
    body.idle .stage{opacity:1;visibility:visible;}
    .idleFrame{position:absolute;inset:0;width:100%;height:100%;border:0;background:transparent;pointer-events:none;}

    @keyframes toastEnter{
      0%{
        opacity:0;
        transform:translate3d(var(--toast-enter-x,0px),var(--toast-enter-y,-164px),0) scale(.94);
      }
      38%{
        opacity:.94;
      }
      100%{
        opacity:1;
        transform:translate3d(0,0,0) scale(1);
      }
    }
    @keyframes toastExit{
      0%{
        opacity:1;
        transform:translate3d(0,0,0) scale(1);
      }
      100%{
        opacity:0;
        transform:translate3d(var(--toast-exit-x,-240px),var(--toast-exit-y,0px),0) scale(.965);
      }
    }
    @keyframes toastTileEnter{
      0%{opacity:.45;transform:scale(.88);}
      100%{opacity:1;transform:scale(1);}
    }

    .toasts{position:fixed;max-width:min(var(--toast-width),80vw);display:flex;flex-direction:column;gap:var(--toast-gap);pointer-events:none;z-index:20;}
    .toasts.top-left{
      top:var(--toast-edge-y);left:var(--toast-edge-x);right:auto;bottom:auto;transform:none;align-items:flex-start;
      --toast-enter-x:0px;--toast-enter-y:calc(-100% - var(--toast-edge-y) - 12px);
      --toast-exit-x:calc(-65% - var(--toast-edge-x));--toast-exit-y:0px;
    }
    .toasts.top-right{
      top:var(--toast-edge-y);right:var(--toast-edge-x);left:auto;bottom:auto;transform:none;align-items:flex-end;
      --toast-enter-x:0px;--toast-enter-y:calc(-100% - var(--toast-edge-y) - 12px);
      --toast-exit-x:calc(65% + var(--toast-edge-x));--toast-exit-y:0px;
    }
    .toasts.bottom-left{
      bottom:var(--toast-edge-y);left:var(--toast-edge-x);right:auto;top:auto;transform:none;align-items:flex-start;
      --toast-enter-x:0px;--toast-enter-y:calc(100% + var(--toast-edge-y) + 12px);
      --toast-exit-x:calc(-65% - var(--toast-edge-x));--toast-exit-y:0px;
    }
    .toasts.bottom-right{
      bottom:var(--toast-edge-y);right:var(--toast-edge-x);left:auto;top:auto;transform:none;align-items:flex-end;
      --toast-enter-x:0px;--toast-enter-y:calc(100% + var(--toast-edge-y) + 12px);
      --toast-exit-x:calc(65% + var(--toast-edge-x));--toast-exit-y:0px;
    }
    .toasts.top-center{
      top:var(--toast-edge-y);left:50%;right:auto;bottom:auto;max-width:min(var(--toast-center-width),80vw);transform:translateX(-50%);align-items:center;
      --toast-enter-x:0px;--toast-enter-y:calc(-100% - var(--toast-edge-y) - 12px);
      --toast-exit-x:0px;--toast-exit-y:calc(-100% - var(--toast-edge-y));
    }

    .toast{
      --tile-glow-a:rgba(42,168,255,.42);
      --tile-glow-b:rgba(56,189,248,.36);
      position:relative;
      box-sizing:border-box;
      width:max-content;
      min-width:min(var(--toast-min-width),76vw);
      max-width:min(var(--toast-width),80vw);
      min-height:var(--toast-min-height);
      overflow:hidden;
      padding:var(--toast-pad-y) var(--toast-pad-x);
      border-radius:var(--toast-radius);
      background:
        linear-gradient(114deg,rgba(96,189,255,.20) 0%,rgba(42,168,255,.085) 40%,rgba(14,116,244,0) 40.8%),
        radial-gradient(120% 140% at 12% 0%,rgba(30,144,255,.28) 0%,rgba(14,62,138,0) 62%),
        linear-gradient(135deg,rgba(13,38,76,.93) 0%,rgba(7,20,44,.96) 100%);
      border:1px solid rgba(56,189,248,.34);
      box-shadow:0 var(--toast-shadow-y) var(--toast-shadow-blur) rgba(2,8,23,.62),0 0 28px rgba(42,168,255,.18);
      color:#f0f7ff;
      display:flex;
      flex-direction:column;
      justify-content:center;
      pointer-events:none;
      backface-visibility:hidden;
      animation:toastEnter 720ms cubic-bezier(.22,1,.36,1) both;
    }
    .toast.has-media{
      width:min(var(--toast-media-width),80vw);
    }
    .toasts.top-center .toast{max-width:min(var(--toast-center-width),80vw);}
    .toast::after{
      content:"";
      position:absolute;
      inset:0;
      border-radius:inherit;
      padding:var(--toast-rim-width);
      background:
        radial-gradient(var(--toast-glint-w) var(--toast-glint-h) at 36% 0%,rgba(186,230,253,.98),rgba(56,189,248,.45) 55%,rgba(56,189,248,0) 100%),
        radial-gradient(var(--toast-glint-w) var(--toast-glint-h) at 62% 100%,rgba(125,211,252,.92),rgba(42,168,255,.40) 55%,rgba(42,168,255,0) 100%),
        linear-gradient(155deg,rgba(96,189,255,.52) 0%,rgba(42,168,255,.18) 48%,rgba(56,189,248,.42) 100%);
      -webkit-mask:linear-gradient(#000 0 0) content-box,linear-gradient(#000 0 0);
      -webkit-mask-composite:xor;
      mask:linear-gradient(#000 0 0) content-box,linear-gradient(#000 0 0);
      mask-composite:exclude;
      pointer-events:none;
    }
    .toast.is-exiting{
      animation:toastExit __PLAYBACK_NOTIFY_FADE_MS__ms cubic-bezier(.32,0,.67,0) forwards;
    }
    .toast.success{--tile-glow-a:rgba(52,211,153,.34);--tile-glow-b:rgba(56,189,248,.30);}
    .toast.warn{--tile-glow-a:rgba(251,191,36,.34);--tile-glow-b:rgba(56,189,248,.26);}
    .toast.error{--tile-glow-a:rgba(251,113,133,.36);--tile-glow-b:rgba(56,189,248,.26);}

    .toastTop{display:flex;align-items:center;gap:var(--toast-top-gap);min-width:0;}
    .toastTile{
      position:relative;
      width:var(--toast-tile-size);
      height:var(--toast-tile-size);
      flex:0 0 auto;
      border-radius:var(--toast-tile-radius);
      overflow:hidden;
      background:
        radial-gradient(68% 30% at 50% 90%,var(--tile-glow-b),rgba(0,0,0,0) 100%),
        radial-gradient(64% 64% at 48% 38%,var(--tile-glow-a),rgba(0,0,0,0) 100%),
        linear-gradient(160deg,#0d2854 0%,#06132b 100%);
      border:1px solid rgba(96,189,255,.30);
      box-shadow:inset 0 1px 0 rgba(186,230,253,.22),0 6px 18px rgba(2,8,24,.48);
      display:grid;
      place-items:center;
      animation:toastTileEnter 580ms cubic-bezier(.22,1,.36,1) 60ms both;
    }
    .toastTile svg{width:var(--toast-icon-size);height:var(--toast-icon-size);display:block;overflow:visible;}

    .tContent{display:flex;flex-direction:column;justify-content:center;gap:var(--toast-text-gap);min-width:0;flex:1 1 auto;padding-inline-end:var(--toast-content-pad-right);}
    .tTitle{
      font-size:var(--toast-title-font);
      font-weight:600;
      letter-spacing:-0.015em;
      line-height:1.22;
      color:#f0f7ff;
      overflow:hidden;
      text-overflow:ellipsis;
      white-space:nowrap;
    }
    .tTitle.single{
      font-size:var(--toast-single-font);
      white-space:normal;
      display:-webkit-box;
      -webkit-line-clamp:2;
      -webkit-box-orient:vertical;
    }
    .tTxt{
      font-size:var(--toast-text-font);
      font-weight:400;
      letter-spacing:-0.005em;
      line-height:1.32;
      color:rgba(196,222,255,.88);
      white-space:pre-line;
      display:-webkit-box;
      -webkit-line-clamp:2;
      -webkit-box-orient:vertical;
      overflow:hidden;
    }
    .toast a{color:#60bdff;text-decoration:underline;font-weight:600;font-size:var(--toast-link-font);display:inline-block;margin-top:var(--toast-link-gap);pointer-events:auto;}
    .toastMedia{
      position:relative;
      margin-top:var(--toast-image-gap);
      width:100%;
      border-radius:var(--toast-image-radius);
      overflow:hidden;
      background:#061226;
      border:1px solid rgba(96,189,255,.28);
      box-shadow:0 10px 26px rgba(2,8,24,.50);
      display:none;
    }
    .toastMedia.ready{display:block;}
    .toastMedia .toastImg{
      display:block;
      width:100%;
      aspect-ratio:16/9;
      max-height:var(--toast-image-height);
      object-fit:cover;
    }

  </style>
</head>
<body class="playing">
  <div class="stage">
    <iframe class="idleFrame" src="about:blank" title="RelayTV Idle" aria-label="RelayTV Idle"></iframe>
  </div>

  <div class="toasts top-left" id="toasts"></div>

  <script src="/static/ui/realtime_transport.js?v=__UI_ASSET_V__"></script>
  <script>
    window.RELAYTV_I18N = __I18N_BOOTSTRAP__;
    const $ = (id)=>document.getElementById(id);
    let _toastSvgSeq = 0;
    function buildToastIconSvg(iconKey, level){
      const id = `tg${++_toastSvgSeq}`;
      const key = String(iconKey || level || 'info').toLowerCase();
      let stopA = '#67e8f9', stopB = '#2aa8ff';
      if(level === 'success' || key === 'check'){ stopA = '#34d399'; stopB = '#38bdf8'; }
      else if(level === 'warn' || key === 'warn'){ stopA = '#fbbf24'; stopB = '#38bdf8'; }
      else if(level === 'error' || key === 'error'){ stopA = '#fb7185'; stopB = '#38bdf8'; }
      const defs = `<defs><linearGradient id="${id}" x1="12" y1="10" x2="52" y2="50" gradientUnits="userSpaceOnUse"><stop offset="0%" stop-color="${stopA}"/><stop offset="100%" stop-color="${stopB}"/></linearGradient></defs>`;
      const base = `<path d="M12 49 L32 55 L52 49" fill="none" stroke="url(#${id})" stroke-width="2" stroke-linecap="round" opacity="0.65"/>`;
      let glyph = '';
      if(key === 'camera'){
        glyph = `<path d="M15 27 L32 14 L49 27 V44 H15 Z" fill="rgba(56,189,248,0.10)" stroke="url(#${id})" stroke-width="2.4" stroke-linejoin="round"/><rect x="24.5" y="25.5" width="15" height="14" rx="4.5" fill="rgba(15,23,42,0.85)" stroke="#e0f2fe" stroke-width="1.8"/><circle cx="32" cy="32.5" r="3.2" fill="${stopA}"/>`;
      } else if(key === 'play'){
        glyph = `<rect x="15" y="15" width="34" height="30" rx="9" fill="rgba(56,189,248,0.10)" stroke="url(#${id})" stroke-width="2.4"/><path d="M27.5 23.5 L40.5 30 L27.5 36.5 Z" fill="#f0f9ff" stroke="url(#${id})" stroke-width="1.4" stroke-linejoin="round"/>`;
      } else if(key === 'share'){
        glyph = `<rect x="14" y="18" width="28" height="24" rx="6" fill="rgba(56,189,248,0.09)" stroke="url(#${id})" stroke-width="2.2"/><path d="M31 31 L47 15 M37 15 H47 V25" fill="none" stroke="#f0f9ff" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/>`;
      } else if(key === 'check' || level === 'success'){
        glyph = `<circle cx="32" cy="29" r="14.5" fill="rgba(52,211,153,0.12)" stroke="url(#${id})" stroke-width="2.4"/><path d="M25 29.5 L30 34.5 L39.5 24.5" fill="none" stroke="#ecfdf5" stroke-width="2.8" stroke-linecap="round" stroke-linejoin="round"/>`;
      } else if(key === 'warn' || level === 'warn'){
        glyph = `<path d="M32 14 L49 43 H15 Z" fill="rgba(251,191,36,0.12)" stroke="url(#${id})" stroke-width="2.4" stroke-linejoin="round"/><path d="M32 24.5 V33.5" stroke="#fffbeb" stroke-width="2.8" stroke-linecap="round"/><circle cx="32" cy="38.5" r="1.7" fill="#fffbeb"/>`;
      } else if(key === 'error' || level === 'error'){
        glyph = `<circle cx="32" cy="29" r="14.5" fill="rgba(251,113,133,0.12)" stroke="url(#${id})" stroke-width="2.4"/><path d="M26.5 23.5 L37.5 34.5 M37.5 23.5 L26.5 34.5" stroke="#fff1f2" stroke-width="2.6" stroke-linecap="round"/>`;
      } else {
        glyph = `<path d="M32 14 C24.8 14 20 19.2 20 26.5 V34 L16.5 38 H47.5 L44 34 V26.5 C44 19.2 39.2 14 32 14 Z" fill="rgba(56,189,248,0.10)" stroke="url(#${id})" stroke-width="2.3" stroke-linejoin="round"/><circle cx="32" cy="42.5" r="2.6" fill="#e0f2fe"/>`;
      }
      return `<svg viewBox="0 0 64 64" aria-hidden="true" focusable="false">${defs}${base}${glyph}</svg>`;
    }
    const overlayAllowToastImages = __OVERLAY_ALLOW_IMAGES__;
    let _wasPlaying = true;
    let _overlayRealtimeTransport = null;
    let _overlayRealtimeGeneration = 0;
    let _overlayRealtimeConnecting = false;
    let _overlayRealtimeCapabilities = null;
    let _overlayRealtimeRetryTimer = 0;
    let _overlayRealtimeFailures = 0;
    let _overlayLastEventTs = Date.now();
    let _overlayReportedState = '';
    const _overlayRealtimePolicy = RelayTVRealtime.createPolicy({
      fallbackCapabilities:{
        protocol_version:0,
        websocket:{enabled:false},
        sse:{enabled:true, overlay:'/x11/overlay/events'},
      },
      capabilityTtlMs:300000,
      websocketCooldownMs:60000,
    });
    const overlayToastMetrics = [
      ['--toast-width', 620],
      ['--toast-media-width', 540],
      ['--toast-min-width', 420],
      ['--toast-center-width', 540],
      ['--toast-min-height', 112],
      ['--toast-gap', 14],
      ['--toast-edge-x', 56],
      ['--toast-edge-y', 44],
      ['--toast-pad-y', 14],
      ['--toast-pad-x', 16],
      ['--toast-content-pad-right', 12],
      ['--toast-radius', 26],
      ['--toast-shadow-y', 20],
      ['--toast-shadow-blur', 48],
      ['--toast-top-gap', 22],
      ['--toast-tile-size', 84],
      ['--toast-tile-radius', 18],
      ['--toast-icon-size', 56],
      ['--toast-title-font', 25],
      ['--toast-single-font', 23],
      ['--toast-text-font', 19],
      ['--toast-text-gap', 5],
      ['--toast-link-font', 17],
      ['--toast-link-gap', 6],
      ['--toast-image-gap', 14],
      ['--toast-image-height', 286],
      ['--toast-image-radius', 16],
      ['--toast-enter-dist', 180],
      ['--toast-exit-dist', 260],
      ['--toast-glint-w', 150],
      ['--toast-glint-h', 3],
    ];

    function updateOverlayToastScale(){
      try{
        const vw = Math.max(1, Number(window.innerWidth || 1920));
        const vh = Math.max(1, Number(window.innerHeight || 1080));
        const scale = Math.min(4, Math.max(0.75, Math.min(vw / 1920, vh / 1080)));
        const root = document.documentElement;
        root.style.setProperty('--overlay-scale', scale.toFixed(3));
        for(const [name, base] of overlayToastMetrics){
          root.style.setProperty(name, `${Math.round(Number(base) * scale)}px`);
        }
      }catch(_e){}
    }

    updateOverlayToastScale();
    window.addEventListener('resize', updateOverlayToastScale, {passive:true});

    function overlayPlaybackVisible(state){
      const j = state || {};
      const sessionState = String(j.state || '').trim().toLowerCase();
      if (sessionState === 'closed') return false;
      const runtimeState = String(j.playback_runtime_state || '').trim().toLowerCase();
      const qtRuntimeActive = (
        j.native_qt_mpv_runtime_playback_active === true
        || j.native_qt_mpv_runtime_stream_loaded === true
        || j.native_qt_mpv_runtime_playback_started === true
      );
      const sessionActive = (
        j.playing === true
        || sessionState === 'playing'
        || sessionState === 'paused'
        || runtimeState === 'playing'
        || runtimeState === 'paused'
        || runtimeState === 'buffering'
        || runtimeState === 'degraded'
        || j.transition_in_progress === true
        || j.transitioning_between_items === true
      );
      if (j.native_qt_telemetry_selected) {
        return qtRuntimeActive || sessionActive;
      }
      return sessionActive;
    }

    function _overlayToastCount(){
      try{return document.querySelectorAll('#toasts .toast').length;}catch(_e){return 0;}
    }

    let _overlayReportTimer = null;
    let _overlayPendingReport = null;
    let _overlayLastReportTs = 0;
    let _overlayReportedReason = '';
    const _overlayClientHeartbeatMs = 20000;

    const _overlayClientToken = "__OVERLAY_CLIENT_TOKEN__";

    function _sendOverlayState(payload){
      try{
        const headers = {'Content-Type':'application/json'};
        if (_overlayClientToken) {
          headers['X-RelayTV-Overlay-Token'] = _overlayClientToken;
        }
        fetch('/x11/overlay/client_state', {
          method:'POST',
          headers,
          body: JSON.stringify(payload)
        }).catch(()=>{});
      }catch(_e){}
    }

    function reportOverlayState(state, reason='', clientEvent='client', clientReason='', force=false){
      try{
        const nextState = String(state || '').trim().toLowerCase() || 'connected';
        const nextReason = String(reason || '').trim().toLowerCase();
        const evt = String(clientEvent || 'client').trim().toLowerCase();
        const creason = String(clientReason || nextReason).trim().toLowerCase();
        const isPing = (creason === 'stream_ping' || evt === 'stream_ping');
        const now = Date.now();
        // Keep server-side delivery health current without reporting every stream ping.
        if(
          isPing &&
          nextState === _overlayReportedState &&
          (now - _overlayLastReportTs) < _overlayClientHeartbeatMs
        ) return;

        if(!force && nextState === _overlayReportedState && nextReason === _overlayReportedReason) return;
        _overlayReportedState = nextState;
        _overlayReportedReason = nextReason;

        const payload = {
          state: nextState,
          reason: nextReason,
          client_event: evt,
          client_reason: creason,
          active_toasts: _overlayToastCount(),
        };

        const isUrgent = (nextState === 'displaying' || nextState === 'draining' || evt === 'toast');
        if(isUrgent || (now - _overlayLastReportTs) >= 500){
          if(_overlayReportTimer){ clearTimeout(_overlayReportTimer); _overlayReportTimer = null; }
          _overlayPendingReport = null;
          _overlayLastReportTs = now;
          _sendOverlayState(payload);
        } else {
          _overlayPendingReport = payload;
          if(!_overlayReportTimer){
            _overlayReportTimer = setTimeout(()=>{
              _overlayReportTimer = null;
              if(_overlayPendingReport){
                _overlayLastReportTs = Date.now();
                const p = _overlayPendingReport;
                _overlayPendingReport = null;
                _sendOverlayState(p);
              }
            }, 500);
          }
        }
      }catch(_e){}
    }

    function refreshIdleFrame(force=false){
      const frame = document.querySelector('.idleFrame');
      if (!frame) return;
      if (!force && !document.body.classList.contains('idle')) return;
      frame.src = `/idle?ts=${Date.now()}`;
    }

    function idleDashboardEnabled(state){
      return !(state && state.idle_dashboard_enabled === false);
    }

    let _statusPollTimer = null;
    let _statusPollInFlight = false;

    function scheduleNowPlayingPoll(delayMs){
      if (_statusPollTimer) clearTimeout(_statusPollTimer);
      const ms = Math.max(250, Number(delayMs || 800));
      _statusPollTimer = setTimeout(refreshNowPlaying, ms);
    }

    async function refreshNowPlaying(){
      if (_statusPollInFlight) return;
      _statusPollInFlight = true;
      let timeoutId = null;
      let nextDelay = 900;
      try{
        const ctrl = new AbortController();
        timeoutId = setTimeout(() => ctrl.abort(), 1200);
        let j = null;
        try {
          const fast = await fetch('/playback/state', {cache:'no-store', signal: ctrl.signal});
          if (fast.ok) j = await fast.json();
        } catch(_e) {}
        if (!j) {
          const r = await fetch('/status', {cache:'no-store', signal: ctrl.signal});
          j = await r.json();
        }
        const isPlaying = overlayPlaybackVisible(j);
        const idleEnabled = idleDashboardEnabled(j);
        if (isPlaying){
          document.body.classList.add('playing');
          document.body.classList.remove('idle');
          _wasPlaying = true;
          nextDelay = 450;
        } else if (idleEnabled) {
          document.body.classList.remove('playing');
          document.body.classList.add('idle');
          if (_wasPlaying) refreshIdleFrame(true);
          _wasPlaying = false;
          nextDelay = 2500;
        } else {
          document.body.classList.remove('playing');
          document.body.classList.remove('idle');
          _wasPlaying = false;
          nextDelay = 2500;
        }
      }catch(_e){
        nextDelay = 1200;
      }finally{
        if (timeoutId) clearTimeout(timeoutId);
        _statusPollInFlight = false;
        scheduleNowPlayingPoll(nextDelay);
      }
    }
    refreshNowPlaying();

    const _knownPrefixTitles = {
      'playing now': 'Playing Now',
      'added to queue': 'Added to Queue',
      'temporary playback': 'Temporary Playback',
      'playback failed': 'Playback Failed',
    };

    function _overlayI18nText(key, fallback){
      try{
        const boot = (typeof globalThis !== 'undefined' && globalThis && globalThis.RELAYTV_I18N) ? globalThis.RELAYTV_I18N : null;
        const val = boot && boot.messages && boot.messages[key];
        if(typeof val === 'string' && val) return val;
      }catch(_e){}
      return fallback;
    }

    function _overlayTextDir(){
      try{
        const boot = (typeof globalThis !== 'undefined' && globalThis && globalThis.RELAYTV_I18N) ? globalThis.RELAYTV_I18N : null;
        if(boot && (boot.dir === 'rtl' || boot.dir === 'ltr')) return boot.dir;
        if(typeof document !== 'undefined' && document && document.documentElement && document.documentElement.dir){
          return document.documentElement.dir === 'rtl' ? 'rtl' : 'ltr';
        }
      }catch(_e){}
      return '';
    }

    function resolveToastCopy(msg){
      const explicitTitle = String(msg?.title || '').trim();
      const rawText = String(msg?.text || '').trim();
      if(explicitTitle){
        return {title: explicitTitle, body: rawText === explicitTitle ? '' : rawText};
      }
      if(!rawText){
        if(String(msg?.image_url || '').trim()){
          const imgFallback = (typeof msg?.image_fallback === 'string' && msg.image_fallback)
            ? msg.image_fallback
            : _overlayI18nText('tv.toast.image_fallback', '[image]');
          return {title: imgFallback, body: ''};
        }
        return {title: '', body: ''};
      }
      if(rawText.includes('\n')){
        const lines = rawText.split(/\r?\n/).map(s => s.trim()).filter(Boolean);
        if(lines.length >= 2){
          return {title: lines[0], body: lines.slice(1).join(' ')};
        }
        return {title: lines[0] || rawText, body: ''};
      }
      const colonMatch = /^(\[?\p{L}[^\n:：]{1,48}?)\s*(?::\s+|：\s*)(.+)$/u.exec(rawText);
      if(colonMatch){
        const rawPrefix = colonMatch[1].trim();
        const mapped = _knownPrefixTitles[rawPrefix.toLowerCase()] || rawPrefix;
        return {title: mapped, body: colonMatch[2].trim()};
      }
      const dashMatch = /^(.{4,42}?)\s+[—–]\s+(.+)$/.exec(rawText);
      if(dashMatch){
        const rest = dashMatch[2].trim();
        const body = rest ? (rest[0].toUpperCase() + rest.slice(1)) : '';
        return {title: dashMatch[1].trim(), body};
      }
      return {title: rawText, body: ''};
    }

    function addToast(msg){
      const root = $('toasts');
      if(!root) return;
      try{
        const allowedPositions = new Set(['top-right', 'top-left', 'bottom-right', 'bottom-left', 'top-center']);
        const position = allowedPositions.has(msg.position) ? msg.position : 'top-left';
        root.className = `toasts ${position}`;
        const el = document.createElement('div');
        const level = String(msg.level || 'info').toLowerCase();
        const levelCls = level === 'success' ? 'success' : level === 'warn' ? 'warn' : level === 'error' ? 'error' : '';
        el.className = levelCls ? `toast ${levelCls}` : 'toast';
        const toastDir = (msg && (msg.dir === 'rtl' || msg.dir === 'ltr')) ? msg.dir : _overlayTextDir();
        const toastLocale = (msg && typeof msg.locale === 'string' && msg.locale.trim()) ? msg.locale.trim() : '';
        if(typeof document !== 'undefined' && document && document.documentElement){
          if(toastLocale) document.documentElement.lang = toastLocale;
          if(toastDir) document.documentElement.dir = toastDir;
        }
        if(typeof globalThis !== 'undefined' && globalThis && globalThis.RELAYTV_I18N && typeof globalThis.RELAYTV_I18N === 'object'){
          if(toastLocale) globalThis.RELAYTV_I18N.locale = toastLocale;
          if(toastDir) globalThis.RELAYTV_I18N.dir = toastDir;
        }
        if(toastDir) el.dir = toastDir;

        const top = document.createElement('div');
        top.className = 'toastTop';

        const tile = document.createElement('div');
        tile.className = 'toastTile';
        tile.innerHTML = buildToastIconSvg(msg.icon, level);

        const content = document.createElement('div');
        content.className = 'tContent';
        const copy = resolveToastCopy(msg);
        if(copy.title){
          const ttlEl = document.createElement('div');
          ttlEl.className = copy.body ? 'tTitle' : 'tTitle single';
          ttlEl.textContent = copy.title;
          content.appendChild(ttlEl);
        }
        if(copy.body){
          const txt = document.createElement('div');
          txt.className = 'tTxt';
          txt.textContent = copy.body;
          content.appendChild(txt);
        }

        const rawLinkUrl = String(msg.link_url || '').trim();
        const safeLinkUrl = /^(https?:\/\/|\/)/i.test(rawLinkUrl) && !/^\/\//.test(rawLinkUrl) ? rawLinkUrl : '';
        const linkText = msg.link_text || rawLinkUrl;
        if(safeLinkUrl){
          const a = document.createElement('a');
          a.href = safeLinkUrl;
          a.textContent = linkText;
          a.target = '_blank';
          a.rel = 'noopener noreferrer';
          content.appendChild(a);
        }

        top.append(tile, content);
        el.appendChild(top);

        const rawImageUrl = String(msg.image_url || '').trim();
        if(overlayAllowToastImages && rawImageUrl){
          const safeImageUrl = /^(https?:\/\/|\/|data:image\/)/i.test(rawImageUrl) && !/^\/\//.test(rawImageUrl) ? rawImageUrl : '';
          if(safeImageUrl){
            const mediaWrap = document.createElement('div');
            mediaWrap.className = 'toastMedia';
            const img = document.createElement('img');
            img.className = 'toastImg';
            img.alt = '';
            img.decoding = 'async';
            img.loading = 'eager';
            img.referrerPolicy = 'no-referrer';
            let imgSettled = false;
            const dropImg = ()=>{
              if(imgSettled) return;
              imgSettled = true;
              try{ clearTimeout(imgTimeout); }catch(_e){}
              try{ img.removeAttribute('src'); }catch(_e){}
              try{ mediaWrap.remove(); }catch(_e){}
              el.classList.remove('has-media');
            };
            img.onload = ()=>{
              if(imgSettled) return;
              imgSettled = true;
              try{ clearTimeout(imgTimeout); }catch(_e){}
              el.classList.add('has-media');
              mediaWrap.classList.add('ready');
            };
            img.onerror = ()=>{ dropImg(); };
            const imgTimeout = setTimeout(()=>{ dropImg(); }, 4000);
            img.src = safeImageUrl;
            mediaWrap.appendChild(img);
            el.appendChild(mediaWrap);
          }
        }

        root.prepend(el);
        while(root.children.length > 4){
          try{ root.lastElementChild?.remove(); }catch(_e){ break; }
        }
        reportOverlayState('displaying', 'toast_visible', 'toast', 'toast_visible', true);
        const ttlSec = Number(msg.duration || __PLAYBACK_NOTIFY_DISPLAY_SEC__);
        const ttl = Math.min(30000, Math.max(800, Number.isFinite(ttlSec) ? Math.round(ttlSec * 1000) : Math.round(__PLAYBACK_NOTIFY_DISPLAY_SEC__ * 1000)));
        const exitMs = Math.max(80, Number(__PLAYBACK_NOTIFY_FADE_MS__ || 560));
        setTimeout(()=>{
          reportOverlayState('draining', 'toast_draining', 'toast', 'toast_draining', true);
          el.classList.add('is-exiting');
          setTimeout(()=>{
            try{ el.remove(); }catch(_e){}
            if(_overlayToastCount() <= 0) reportOverlayState('connected', 'toast_drained', 'toast', 'toast_drained', true);
          }, exitMs + 30);
        }, ttl);
      }catch(_e){}
    }

    async function loadOverlayRealtimeCapabilities(options){
      const settings = (options && typeof options === 'object') ? options : {};
      _overlayRealtimeCapabilities = await _overlayRealtimePolicy.discover(async()=>{
        const ctrl = new AbortController();
        const timeout = setTimeout(()=>ctrl.abort(), 2500);
        try{
          const response = await fetch('/realtime/capabilities', {cache:'no-store', signal:ctrl.signal});
          if(!response.ok){
            const error = new Error(`capabilities ${response.status}`);
            error.status = response.status;
            error.legacy = response.status === 404;
            throw error;
          }
          const payload = await response.json();
          if(Number(payload?.protocol_version) !== 1){
            const error = new Error('unsupported protocol');
            error.cacheFallback = true;
            throw error;
          }
          return payload;
        }finally{
          clearTimeout(timeout);
        }
      }, {force:settings.force === true});
      return _overlayRealtimeCapabilities;
    }

    function dispatchOverlayRealtime(msg, kind){
      if(!msg || typeof msg !== 'object') return;
      _overlayLastEventTs = Date.now();
      _overlayRealtimeFailures = 0;
      const event = String(msg.type || '').trim();
      reportOverlayState(
        'connected',
        'stream_connected',
        kind,
        event === 'ping' ? 'stream_ping' : (event || 'stream_event'),
        true
      );
      if(event === 'toast') addToast(msg);
    }

    function scheduleOverlayRealtimeRetry(){
      if(_overlayRealtimeRetryTimer) return;
      _overlayRealtimeFailures += 1;
      const exponent = Math.min(5, Math.max(0, _overlayRealtimeFailures - 1));
      const base = Math.min(30000, 1000 * (2 ** exponent));
      const delay = Math.round(base * (0.75 + Math.random() * 0.5));
      _overlayRealtimeRetryTimer = setTimeout(()=>{
        _overlayRealtimeRetryTimer = 0;
        connectEvents();
      }, delay);
    }

    function retireOverlayRealtime(active, reason, policyReason=reason){
      if(_overlayRealtimeTransport !== active || active.generation !== _overlayRealtimeGeneration) return;
      _overlayRealtimeTransport = null;
      _overlayRealtimeGeneration += 1;
      try{ active.handle.close(); }catch(_e){}
      _overlayRealtimePolicy.retire(active.kind, policyReason, active.websocketAttempt);
      reportOverlayState('retrying', reason, active.kind, reason, true);
      scheduleOverlayRealtimeRetry();
    }

    function openOverlaySse(capabilities, generation){
      if(generation !== _overlayRealtimeGeneration || _overlayRealtimeTransport) return;
      const path = String(capabilities?.sse?.overlay || '/x11/overlay/events');
      let es = null;
      try{ es = new EventSource(path); }catch(_e){ scheduleOverlayRealtimeRetry(); return; }
      const active = {kind:'sse', handle:es, generation};
      _overlayRealtimeTransport = active;
      es.onmessage = (ev)=>{
        if(_overlayRealtimeTransport !== active || generation !== _overlayRealtimeGeneration) return;
        try{ dispatchOverlayRealtime(JSON.parse(ev.data || '{}'), 'sse'); }catch(_e){}
      };
      es.onerror = ()=>retireOverlayRealtime(active, 'eventsource_error', 'error');
    }

    function openOverlayWebSocket(capabilities, generation){
      if(generation !== _overlayRealtimeGeneration || _overlayRealtimeTransport) return;
      const path = String(capabilities?.websocket?.overlay || '/x11/overlay/ws');
      const url = new URL(path, window.location.href);
      url.protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      let socket = null;
      try{ socket = new WebSocket(url.toString(), 'relaytv.realtime.v1'); }
      catch(_e){
        _overlayRealtimePolicy.retire('websocket', 'open_error', null);
        if(capabilities?.sse?.enabled !== false) openOverlaySse(capabilities, generation);
        else scheduleOverlayRealtimeRetry();
        return;
      }
      const active = {
        kind:'websocket',
        handle:socket,
        generation,
        websocketAttempt:_overlayRealtimePolicy.createWebSocketAttempt(capabilities),
      };
      _overlayRealtimeTransport = active;
      socket.onmessage = (ev)=>{
        if(_overlayRealtimeTransport !== active || generation !== _overlayRealtimeGeneration) return;
        let envelope = null;
        try{ envelope = JSON.parse(ev.data || '{}'); }
        catch(_e){
          retireOverlayRealtime(active, 'websocket_protocol_error', 'protocol_error');
          return;
        }
        const accepted = _overlayRealtimePolicy.acceptWebSocketEnvelope(active.websocketAttempt, envelope);
        if(!accepted){
          retireOverlayRealtime(active, 'websocket_protocol_error', 'protocol_error');
          return;
        }
        if(!accepted.payload.type) accepted.payload.type = accepted.event;
        dispatchOverlayRealtime(accepted.payload, 'websocket');
      };
      socket.onerror = ()=>{};
      socket.onclose = ()=>retireOverlayRealtime(active, 'websocket_closed', 'closed');
    }

    async function connectEvents(){
      if(_overlayRealtimeTransport || _overlayRealtimeConnecting) return;
      const generation = ++_overlayRealtimeGeneration;
      _overlayRealtimeConnecting = true;
      reportOverlayState('retrying', 'connect_start', 'realtime', 'connect_start', true);
      try{
        const capabilities = await loadOverlayRealtimeCapabilities();
        if(generation !== _overlayRealtimeGeneration || _overlayRealtimeTransport) return;
        const selected = _overlayRealtimePolicy.select(capabilities, {
          websocketAvailable:typeof window.WebSocket === 'function',
        });
        if(selected === 'websocket') openOverlayWebSocket(capabilities, generation);
        else if(selected === 'sse') openOverlaySse(capabilities, generation);
        else scheduleOverlayRealtimeRetry();
      }catch(_e){
        scheduleOverlayRealtimeRetry();
      }finally{
        if(generation === _overlayRealtimeGeneration) _overlayRealtimeConnecting = false;
      }
    }
    connectEvents();
    setInterval(()=>{
      const active = _overlayRealtimeTransport;
      if(!active) return;
      if((Date.now() - _overlayLastEventTs) < 30000) return;
      reportOverlayState('stale', 'stream_stale', active.kind, 'stream_stale', true);
      retireOverlayRealtime(active, 'stream_stale', 'stale');
    }, 10000);
    setInterval(async()=>{
      const active = _overlayRealtimeTransport;
      if(!active || active.kind !== 'sse') return;
      const generation = active.generation;
      const capabilities = await loadOverlayRealtimeCapabilities({force:true});
      if(_overlayRealtimeTransport !== active || generation !== _overlayRealtimeGeneration) return;
      const selected = _overlayRealtimePolicy.select(capabilities, {
        websocketAvailable:typeof window.WebSocket === 'function',
      });
      if(selected !== 'websocket') return;
      retireOverlayRealtime(active, 'websocket_reprobe', 'upgrade');
    }, 300000);
  </script>
</body>
</html>"""

# Temporary playback moved to playback_service (Phase 3 M4). These aliases
# keep existing callers and tests working: the stack/lock are the same
# objects, so in-place mutation is shared with the service.
_TEMP_PLAYBACK_LOCK = playback_service._TEMP_PLAYBACK_LOCK
_TEMP_PLAYBACK_STACK = playback_service._TEMP_PLAYBACK_STACK
_discard_temporary_playback = playback_service.discard_temporary_playback
_discard_interrupted_playback_state = playback_service.discard_interrupted_playback_state
_capture_current_playback_state = playback_service.capture_current_playback_state
_restore_playback_state = playback_service.restore_playback_state
_complete_temporary_playback = playback_service.complete_temporary_playback
_temporary_watchdog = playback_service.temporary_watchdog

# =========================
# API Endpoints
# =========================


@router.post("/overlay")
def overlay(req: OverlayReq):
    title = (req.title or "").strip() or None
    text = (req.text or "").strip()
    if not text and title:
        text = title
        title = None
    if not text and req.image_url:
        text = f"[image] {req.image_url}"
    if not text:
        raise HTTPException(status_code=400, detail="text or image_url is required")
    duration_ms = max(250, int(float(req.duration) * 1000.0))
    _ensure_notification_surface(wait_for_subscriber=True)
    # In visual runtimes we use overlay toasts only.
    # In headless runtime, notifications are unavailable.
    x11_overlay_mode = _x11_mode_notifications()
    qt_overlay_mode = _qt_shell_runtime_running()
    caps = _notification_capabilities()
    strategy = str(caps.get("notification_strategy") or _notification_strategy())
    overlay_only_mode = True
    if _overlay_osd_debug_enabled():
        debug_log(
            "osd",
            f"/overlay text_len={len(text)} x11_overlay_mode={x11_overlay_mode} qt_overlay_mode={qt_overlay_mode} strategy={strategy} overlay_only_mode={overlay_only_mode} duration_ms={duration_ms} position={req.position!r}",
        )
    if strategy == "headless":
        raise HTTPException(
            status_code=503,
            detail={
                "error": "notifications_unavailable",
                "reason": "headless_runtime",
                "message": "notifications unavailable in headless runtime",
            },
        )
    delivery_mode = "overlay"
    image_url = _native_qt_toast_image_url(req.image_url)
    native_qt_toast = _overlay_prefers_native_qt_toast(image_url)
    try:
        if native_qt_toast:
            result = player.qt_shell_runtime_overlay_toast(
                title=title,
                text=text,
                duration=float(req.duration),
                level=(req.level or "info"),
                icon=req.icon,
                image_url=image_url,
                link_url=req.link_url,
                link_text=req.link_text,
                position=req.position,
                style=req.style,
            )
            if isinstance(result, dict) and result.get("error") == "success":
                delivery_mode = "native_qt"
                try:
                    if hasattr(state, "update_overlay_delivery_state"):
                        state.update_overlay_delivery_state(
                            "displaying",
                            "native_toast_pushed",
                            client_event="toast",
                            client_reason="native_toast_pushed",
                        )
                except Exception:
                    pass
            else:
                _push_overlay_toast(
                    title=title,
                    text=text,
                    duration=float(req.duration),
                    level=(req.level or "info"),
                    icon=req.icon,
                    image_url=None,
                    link_url=req.link_url,
                    link_text=req.link_text,
                    position=req.position,
                    style=req.style,
                )
                delivery_mode = "overlay_fallback"
        else:
            _push_overlay_toast(
                title=title,
                text=text,
                duration=float(req.duration),
                level=(req.level or "info"),
                icon=req.icon,
                image_url=image_url,
                link_url=req.link_url,
                link_text=req.link_text,
                position=req.position,
                style=req.style,
            )
    except Exception:
        try:
            _push_overlay_toast(
                title=title,
                text=text,
                duration=float(req.duration),
                level=(req.level or "info"),
                icon=req.icon,
                image_url=None if native_qt_toast else image_url,
                link_url=req.link_url,
                link_text=req.link_text,
                position=req.position,
                style=req.style,
            )
            delivery_mode = "overlay_fallback"
        except Exception:
            pass
    return {
        "ok": True,
        "duration_ms": duration_ms,
        "position": req.position,
        "style": req.style or {},
        "visual_runtime_mode": str(caps.get("visual_runtime_mode") or _visual_runtime_mode()),
        "notification_strategy": strategy,
        "notifications_available": bool(caps.get("notifications_available")),
        "notifications_reason": str(caps.get("notifications_reason") or ""),
        "overlay_subscribers": int(caps.get("overlay_subscribers") or 0),
        "notifications_deliverable": bool(caps.get("notifications_deliverable")),
        "native_qt_idle_deprecated": bool(caps.get("native_qt_idle_deprecated")),
        "native_qt_idle_status": str(caps.get("native_qt_idle_status") or ""),
        "native_qt_idle_override_enabled": bool(caps.get("native_qt_idle_override_enabled")),
        "native_qt_toasts_deprecated": bool(caps.get("native_qt_toasts_deprecated")),
        "native_qt_toasts_status": str(caps.get("native_qt_toasts_status") or ""),
        "native_qt_toasts_override_enabled": bool(caps.get("native_qt_toasts_override_enabled")),
        "delivery_mode": delivery_mode,
    }


@router.post("/toast")
def toast(req: OverlayReq):
    """Alias for /overlay (mpv OSD + optional X11 overlay)."""
    return overlay(req)


@router.post("/notify")
def notify(req: OverlayReq):
    """Alias for /overlay to map cleanly to Home Assistant relaytv.notify services."""
    return overlay(req)


def _first_nonempty_str(values: list[object]) -> str:
    for v in values:
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


# Pure Jellyfin helpers (docs/ARCHITECTURE.md)
# live in integrations/jellyfin_service.py. These aliases keep the routes
# compatibility surface and existing monkeypatch targets stable.
_jellyfin_catalog_token = jellyfin_service.catalog_token
_extract_jellyfin_play_url = jellyfin_service.extract_play_url
_extract_jellyfin_item_id = jellyfin_service.extract_item_id
_canonical_jellyfin_item_id = jellyfin_service.canonical_item_id
_canonical_jellyfin_media_source_id = jellyfin_service.canonical_media_source_id
_extract_jellyfin_item_id_from_url = jellyfin_service.extract_item_id_from_url
_canonical_jellyfin_url_key = jellyfin_service.canonical_url_key
_extract_jellyfin_media_source_id = jellyfin_service.extract_media_source_id
_extract_jellyfin_item_ids = jellyfin_service.extract_item_ids
_extract_jellyfin_playlist_items = jellyfin_service.extract_playlist_items
_extract_jellyfin_play_mode = jellyfin_service.extract_play_mode
_normalize_jellyfin_action = jellyfin_service.normalize_action
_jellyfin_ticks_to_seconds = jellyfin_service.ticks_to_seconds
_extract_jellyfin_seek_seconds = jellyfin_service.extract_seek_seconds
_extract_jellyfin_start_seconds = jellyfin_service.extract_start_seconds
_extract_jellyfin_command_id = jellyfin_service.extract_command_id
_extract_jellyfin_volume = jellyfin_service.extract_volume
_normalize_jellyfin_source_url = jellyfin_service.normalize_source_url
_build_jellyfin_item_stream_url = jellyfin_service.build_item_stream_url
_build_jellyfin_item_transcode_url = jellyfin_service.build_item_transcode_url
_normalize_jellyfin_playback_mode = jellyfin_service.normalize_playback_mode
_extract_jellyfin_audio_stream_index = jellyfin_service.extract_audio_stream_index
_extract_jellyfin_subtitle_stream_index = jellyfin_service.extract_subtitle_stream_index
_apply_jellyfin_stream_params = jellyfin_service.apply_stream_params
_apply_jellyfin_media_source_param = jellyfin_service.apply_media_source_param
_extract_jellyfin_media_source_id_from_url = jellyfin_service.extract_media_source_id_from_url
_extract_jellyfin_audio_stream_index_from_url = jellyfin_service.extract_audio_stream_index_from_url
_extract_jellyfin_subtitle_stream_index_from_url = (
    jellyfin_service.extract_subtitle_stream_index_from_url
)
_extract_jellyfin_item_id_from_url_raw = jellyfin_service.extract_item_id_from_url_raw
_jellyfin_url_origin = jellyfin_service.url_origin
_looks_like_jellyfin_media_url = jellyfin_service.looks_like_media_url
_jellyfin_track_type_is_subtitle = jellyfin_service.track_type_is_subtitle
_effective_jellyfin_playback_mode = jellyfin_service.effective_playback_mode
_native_jellyfin_auto_transcode_guard_active = jellyfin_service.native_auto_transcode_guard_active
_jellyfin_target_max_streaming_bitrate = jellyfin_service.target_max_streaming_bitrate
_jellyfin_auto_prefers_transcode = jellyfin_service.auto_prefers_transcode
_select_jellyfin_playback_url = jellyfin_service.select_playback_url
_first_playable_jellyfin_episode = jellyfin_service.first_playable_episode
_resolve_jellyfin_playable_item = jellyfin_service.resolve_playable_item
_normalize_lang_pref = jellyfin_service._normalize_lang_pref
_language_aliases = jellyfin_service._language_aliases
_language_matches = jellyfin_service._language_matches
_preferred_jellyfin_stream_indices = jellyfin_service.preferred_stream_indices
_retarget_jellyfin_queue_stream_preferences = jellyfin_service.retarget_queue_stream_preferences
_is_generic_playback_title = jellyfin_service._is_generic_playback_title
_merge_jellyfin_playback_metadata = jellyfin_service.merge_playback_metadata
_jellyfin_enrich_now_stream_metadata = jellyfin_service.enrich_now_stream_metadata
_jellyfin_try_set_mpv_audio_track = jellyfin_service.try_set_mpv_audio_track
_jellyfin_try_set_mpv_subtitle_track = jellyfin_service.try_set_mpv_subtitle_track
_jellyfin_runtime_selected_audio_stream = jellyfin_service.runtime_selected_audio_stream
_jellyfin_runtime_selected_subtitle_stream = jellyfin_service.runtime_selected_subtitle_stream


def _env_flag(name: str, *, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return bool(default)
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


_jellyfin_emit_progress_hint = jellyfin_service.emit_progress_hint
_jellyfin_complete_ratio = jellyfin_service.complete_ratio
_jellyfin_complete_remaining_sec = jellyfin_service.complete_remaining_sec
_jellyfin_snap_position_ticks = jellyfin_service.snap_position_ticks
_jellyfin_played_percentage = jellyfin_service.played_percentage
_jellyfin_stopped_snapshot_from_now = jellyfin_service.stopped_snapshot_from_now
_jellyfin_stopped_snapshot = jellyfin_service.stopped_snapshot
_jellyfin_emit_stopped_payload = jellyfin_service.emit_stopped_payload
_jellyfin_emit_stopped_hint = jellyfin_service.emit_stopped_hint
_jellyfin_progress_snapshot = jellyfin_service.progress_snapshot
_extract_api_key_from_url = jellyfin_service._extract_api_key_from_url
_smart_item_from_url = jellyfin_service.smart_item_from_url
_reset_jellyfin_command_state = jellyfin_service.reset_command_state
_jellyfin_is_duplicate_command = jellyfin_service.is_duplicate_command
_jellyfin_should_suppress_duplicate_play = jellyfin_service.should_suppress_duplicate_play
_jellyfin_should_suppress_duplicate_ui_action = jellyfin_service.should_suppress_duplicate_ui_action


def _jellyfin_integration_command_impl(
    req: JellyfinCommandReq, *, guard=None, command_source: str = "http_api"
):
    """Normalized Jellyfin command ingress; product logic in jellyfin_service.

    This wrapper owns the route-side seams: playback control dispatch and
    UI eventing. The lambdas resolve module globals at call time so test
    monkeypatches on this module keep intercepting.
    """
    return jellyfin_service.handle_command(
        req,
        guard=guard,
        command_source=command_source,
        controls={
            "stop": lambda: stop(),
            "pause": lambda: pause(),
            "resume": lambda: resume(),
            "seek": lambda sec: seek_abs(SeekAbsReq(sec=float(sec))),
            "seek_relative": lambda delta: _seek_relative_result(float(delta)),
            "next": lambda: next_track(),
            "previous": lambda: previous(),
            "set_volume": lambda vol: volume(VolumeReq(set=vol)),
            "mute": lambda muted: mute(MuteReq(set=muted)),
        },
        ui={
            "toast": lambda **kw: _push_overlay_toast(**kw),
            "notification_display_sec": lambda: _playback_notification_display_sec(),
            "queue_event": lambda event, **kw: _ui_event_push_queue(event, **kw),
            "jellyfin_event": lambda event, **kw: _ui_event_push_jellyfin(event, **kw),
        },
    )


_can_preserve_closed_session = playback_service.can_preserve_closed_session


def _idle_dashboard_enabled_for_player() -> bool:
    try:
        return bool(getattr(player, "_idle_dashboard_enabled", lambda: True)())
    except Exception:
        return True


def _idle_notifications_enabled_for_player() -> bool:
    try:
        return bool(getattr(player, "idle_notifications_enabled", lambda: True)())
    except Exception:
        return True


def _idle_visual_surface_enabled_for_player() -> bool:
    try:
        return bool(getattr(player, "idle_visual_surface_enabled", lambda: True)())
    except Exception:
        return _idle_dashboard_enabled_for_player() or _idle_notifications_enabled_for_player()


def _ensure_notification_surface(*, wait_for_subscriber: bool = False) -> None:
    if not _idle_notifications_enabled_for_player():
        return
    try:
        qt_backend = bool(getattr(player, "_qt_shell_backend_enabled", lambda: False)())
        qt_running = bool(getattr(player, "_qt_shell_running", lambda: False)())
    except Exception:
        qt_backend = False
        qt_running = False
    if qt_running:
        try:
            x11_overlay.stop_overlay()
        except Exception:
            pass
    elif _idle_dashboard_enabled_for_player() and qt_backend:
        try:
            player.ensure_qt_shell_idle(force=True, allow_notification_fallback=True)
        except Exception:
            pass
    else:
        try:
            x11_overlay.start_overlay()
        except Exception:
            pass
    try:
        overlay_running = bool(x11_overlay.overlay_running())
    except Exception:
        overlay_running = False
    try:
        if not overlay_running and bool(
            getattr(player, "_qt_shell_backend_enabled", lambda: False)()
        ):
            player.ensure_qt_shell_idle(force=True, allow_notification_fallback=True)
    except Exception:
        pass
    if not wait_for_subscriber:
        return
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        try:
            if realtime_hub.subscriber_count(OVERLAY_CHANNEL) > 0:
                return
        except Exception:
            pass
        try:
            if bool(getattr(player, "_qt_shell_running", lambda: False)()):
                return
        except Exception:
            pass
        time.sleep(0.05)


def _ensure_idle_dashboard_surface() -> None:
    if not _idle_dashboard_enabled_for_player():
        return
    try:
        if bool(getattr(player, "_qt_shell_backend_enabled", lambda: False)()):
            player.ensure_qt_shell_idle(force=True)
            return
    except Exception:
        pass
    try:
        player.start_splash_screen()
    except Exception:
        pass


def _sync_idle_visual_surfaces_after_settings() -> None:
    try:
        playing = bool(player.is_playing())
    except Exception:
        playing = False
    if playing:
        return
    if not _idle_notifications_enabled_for_player():
        try:
            x11_overlay.stop_overlay()
        except Exception:
            pass
    if _idle_visual_surface_enabled_for_player():
        _ensure_idle_dashboard_surface()
        _ensure_notification_surface(wait_for_subscriber=False)
    else:
        try:
            playback_service.stop_all(restart_splash=False)
        except Exception:
            pass


@router.get("/x11/overlay")
def x11_overlay_page():
    """Transparent X11 overlay page (hidden while playing; toast-capable)."""
    html_lang, html_dir, i18n_payload = _tv_i18n_bootstrap()
    html = _X11_OVERLAY_HTML
    html = html.replace("__HTML_LANG__", _escape_html_attr(html_lang))
    html = html.replace("__HTML_DIR__", _escape_html_attr(html_dir))
    html = html.replace("__I18N_BOOTSTRAP__", _inline_script_json(i18n_payload))
    html = html.replace("__PLAYBACK_NOTIFY_FADE_MS__", str(_playback_notification_fade_ms()))
    html = html.replace(
        "__PLAYBACK_NOTIFY_DISPLAY_SEC__", str(_playback_notification_display_sec())
    )
    html = html.replace("__OVERLAY_DEBUG_BG__", _overlay_debug_bg_css())
    html = html.replace("__OVERLAY_ALLOW_IMAGES__", "true" if _overlay_allow_images() else "false")
    html = html.replace("__OVERLAY_CLIENT_TOKEN__", api_auth.overlay_client_token())
    html = html.replace("__IDLE_CACHE_BUSTER__", str(int(time.time() * 1000)))
    html = html.replace("__UI_ASSET_V__", _ui_asset_version())
    return HTMLResponse(
        html,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@router.get("/idle")
def idle_page():
    html_lang, html_dir, i18n_payload = _tv_i18n_bootstrap()
    messages = i18n_payload.get("messages") if isinstance(i18n_payload.get("messages"), dict) else {}
    status_text = str(messages.get("tv.idle.status_idle") or "Idle")
    subtitle_text = str(messages.get("tv.idle.dashboard_subtitle") or "RelayTV Idle Dashboard")
    qr_alt_text = str(messages.get("tv.idle.scan_qr_alt") or "QR code to open RelayTV remote")
    html = _idle_html()
    html = html.replace("__HTML_LANG__", _escape_html_attr(html_lang))
    html = html.replace("__HTML_DIR__", _escape_html_attr(html_dir))
    html = html.replace("__I18N_BOOTSTRAP__", _inline_script_json(i18n_payload))
    html = html.replace("__IDLE_STATUS_TEXT__", _escape_html_attr(status_text))
    html = html.replace("__IDLE_SUBTITLE_TEXT__", _escape_html_attr(subtitle_text))
    html = html.replace("__IDLE_QR_ALT__", _escape_html_attr(qr_alt_text))
    html = html.replace(
        "__IDLE_CATALOG__",
        _inline_script_json(_idle_panel_catalog()),
    )
    now = datetime.datetime.now().astimezone()
    offset_minutes = int((now.utcoffset() or datetime.timedelta(0)).total_seconds() // 60)
    html = html.replace("__CLOCK_OFFSET_MINUTES__", str(offset_minutes))
    html = html.replace("__SERVER_NOW_MS__", str(int(time.time() * 1000)))
    return HTMLResponse(
        html,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@router.get("/x11/overlay/events")
async def x11_overlay_events():
    return await _x11_overlay_sse()


@router.post("/x11/overlay/client_state")
def x11_overlay_client_state(req: OverlayClientStateReq):
    next_state = str(req.state or "connected").strip().lower() or "connected"
    reason = str(req.reason or "client_report").strip().lower() or "client_report"
    client_event = str(req.client_event or "client").strip().lower() or "client"
    client_reason = str(req.client_reason or reason).strip().lower()
    allowed = {
        "headless",
        "disconnected",
        "connected",
        "displaying",
        "stale",
        "retrying",
        "draining",
    }
    if next_state not in allowed:
        next_state = "connected"
        reason = "client_report_normalized"
    info = (
        state.update_overlay_delivery_state(
            next_state,
            reason,
            client_event=client_event,
            client_reason=client_reason,
        )
        if hasattr(state, "update_overlay_delivery_state")
        else {}
    )
    return {
        "ok": True,
        "active_toasts": max(0, int(req.active_toasts or 0)),
        **info,
    }


@router.get("/x11/host_urls")
def x11_host_urls():
    urls = _host_urls()
    public = _public_host_urls()
    return {
        "urls": urls,
        "public_urls": public,
        "primary": (public[0] if public else (urls[0] if urls else None)),
    }


@router.get("/qr/connect.svg")
def qr_connect_svg(request: Request, u: str | None = None, logo: int = 1):
    target = str(u or "").strip()
    if not target:
        target = _best_connect_url(request)
    # Normalize to a UI endpoint so scans always land on the remote UI.
    try:
        parsed = urlsplit(target)
        if not parsed.path or parsed.path == "/":
            target = urlunsplit((parsed.scheme, parsed.netloc, "/ui", "", ""))
    except Exception:
        pass
    svg = _render_connect_qr_svg(target, include_logo=(int(logo) != 0))
    return Response(
        svg,
        media_type="image/svg+xml",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
    )


# ---- IPC controls (used by web UI and optional HTTP Shortcuts later)


def _control_ack_payload(result: dict | None) -> dict[str, object]:
    if not isinstance(result, dict):
        return {}
    payload: dict[str, object] = {}
    request_id = str(result.get("request_id") or "").strip()
    if request_id:
        payload["request_id"] = request_id
    if "ack_observed" in result:
        payload["ack_observed"] = bool(result.get("ack_observed"))
    ack_reason = str(result.get("ack_reason") or "").strip()
    if ack_reason:
        payload["ack_reason"] = ack_reason
    return payload


def _control_result_or_raise(result: dict | None, *, action: str) -> dict[str, object]:
    if not isinstance(result, dict) or result.get("error") != "success":
        raise HTTPException(status_code=500, detail=f"{action} failed: {result}")
    return dict(result)


def _resume_paused_current_session_in_place(*, action: str = "resume") -> dict[str, object] | None:
    result = playback_service.resume_paused_in_place()
    if result is None:
        return None
    return {
        "ok": True,
        "action": action,
        "paused": False,
        "now_playing": _annotate_upload_item(state.NOW_PLAYING),
        **_control_ack_payload(result),
    }


def _seek_transition_hold_sec() -> float:
    raw = (os.getenv("RELAYTV_SEEK_TRANSITION_HOLD_SEC") or "").strip()
    if raw:
        try:
            return max(2.0, min(float(raw), 20.0))
        except Exception:
            pass
    return 6.0


def _qt_runtime_seek_via_time_pos(target_sec: float) -> dict[str, object] | None:
    try:
        target = float(target_sec)
    except Exception:
        return None
    if not math.isfinite(target):
        return None
    try:
        if not player._qt_shell_runtime_accepts_mpv_commands():
            return None
    except Exception:
        return None
    try:
        props = player.mpv_get_many(["time-pos", "duration"])
    except Exception:
        props = {}
    duration = None
    try:
        raw_duration = props.get("duration") if isinstance(props, dict) else None
        if raw_duration is not None:
            duration = float(raw_duration)
    except Exception:
        duration = None
    if duration is not None and math.isfinite(duration) and duration > 0.0:
        target = min(max(0.0, target), duration)
    else:
        target = max(0.0, target)
    result = _control_result_or_raise(player.mpv_set_result("time-pos", target), action="seek")
    player.note_playback_seek(target)
    return result


def _seek_live_cache_result(target_sec: float | None = None) -> dict[str, object]:
    props = player.mpv_get_many(["demuxer-cache-state"])
    dvr = player.extract_dvr_status(props.get("demuxer-cache-state"), is_live=True)
    if not dvr or not dvr["seekable"]:
        raise HTTPException(status_code=409, detail="Live DVR cache is not seekable yet")
    start, end = float(dvr["buffer_start"]), float(dvr["buffer_end"])
    # Stay inside the last decodable range, rather than seeking to EOF or asking
    # the demuxer for a byte/percentage seek on an unbounded stream.
    target = end - 0.5 if target_sec is None else float(target_sec)
    if not math.isfinite(target):
        raise HTTPException(status_code=422, detail="Seek position must be finite")
    target = min(max(start, target), end - 0.5)
    return _control_result_or_raise(
        player.mpv_command(["seek", target, "absolute+exact"]), action="seek"
    )


def _seek_to_live_result() -> dict[str, object]:
    res = _seek_live_cache_result()
    res["action"] = "live"
    return res


def _seek_relative_result(delta_sec: float) -> dict[str, object]:
    plex_result = playback_service.seek_plex_conversion(delta_sec=delta_sec)
    if isinstance(plex_result, dict):
        return plex_result
    now = getattr(state, "NOW_PLAYING", None)
    is_live = player._item_looks_like_live_stream(now) or (
        isinstance(now, dict) and bool(now.get("is_live"))
    )
    try:
        delta = float(delta_sec)
    except Exception:
        delta = 0.0
    if is_live and not math.isfinite(delta):
        raise HTTPException(status_code=422, detail="Seek offset must be finite")
    if math.isfinite(delta):
        try:
            try:
                props = player.mpv_get_many(
                    ["time-pos", "duration", "demuxer-cache-state"], fresh=True
                )
            except TypeError:
                props = player.mpv_get_many(["time-pos", "duration", "demuxer-cache-state"])
        except Exception:
            props = {}
        try:
            current = float((props or {}).get("time-pos"))
        except Exception:
            current = None
        if not is_live:
            recent_seek = getattr(player, "active_playback_seek_baseline", lambda _n=None: None)(
                now if isinstance(now, dict) else None
            )
            if recent_seek is not None:
                seek_pos, seek_at = recent_seek
                seek_age = max(0.0, time.time() - seek_at)
                if seek_age < 1.5 and (current is None or abs(current - seek_pos) > 2.0):
                    current = seek_pos + seek_age
        if is_live and (current is None or not math.isfinite(current)):
            raise HTTPException(status_code=409, detail="Live DVR playback position is unavailable")
        if current is not None and math.isfinite(current):
            if is_live and delta > 0:
                dvr = player.extract_dvr_status(props.get("demuxer-cache-state"), pos=current, dur=props.get("duration"), is_live=True)
                if dvr and dvr["seekable"] and float(dvr["delay_sec"]) <= (delta + 2.0):
                    return _seek_to_live_result()
            if is_live:
                return _seek_live_cache_result(current + delta)
            result = _qt_runtime_seek_via_time_pos(current + delta)
            if isinstance(result, dict):
                return result
    result = _control_result_or_raise(
        player.mpv_command(["seek", float(delta_sec), "relative"]), action="seek"
    )
    if not is_live and math.isfinite(delta):
        base_pos = None
        for candidate in (
            locals().get("current"),
            getattr(state, "SESSION_POSITION", None),
            now.get("resume_pos") if isinstance(now, dict) else None,
        ):
            try:
                val = float(candidate) if candidate is not None else None
            except Exception:
                val = None
            if val is not None and math.isfinite(val) and val >= 0.0:
                base_pos = val
                break
        if base_pos is not None:
            player.note_playback_seek(max(0.0, base_pos + delta))
    return result


def _seek_absolute_result(target_sec: float) -> dict[str, object]:
    if player._item_looks_like_live_stream(getattr(state, "NOW_PLAYING", None)):
        return _seek_live_cache_result(target_sec)
    plex_result = playback_service.seek_plex_conversion(target_sec=target_sec)
    if isinstance(plex_result, dict):
        return plex_result
    result = _qt_runtime_seek_via_time_pos(target_sec)
    if isinstance(result, dict):
        return result
    result = _control_result_or_raise(
        player.mpv_command(["seek", float(target_sec), "absolute"]), action="seek_abs"
    )
    player.note_playback_seek(max(0.0, float(target_sec)))
    return result


def _session_playing_fast() -> tuple[str, bool, bool]:
    """Cheap playing-state estimate for high-frequency UI polling."""
    sess = str(getattr(state, "SESSION_STATE", "idle") or "idle").strip().lower() or "idle"
    paused = sess == "paused"
    if bool(getattr(player, "startup_session_restore_pending", lambda: False)()):
        return sess, False, paused
    playing = sess in ("playing", "paused")
    try:
        explicit_stop_hold = float(getattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0) or 0.0) > (
            time.time() + 60.0
        )
    except Exception:
        explicit_stop_hold = False
    has_now_playing = isinstance(getattr(state, "NOW_PLAYING", None), dict)
    queue_length = len(getattr(state, "QUEUE", []) or [])
    natural_idle_hold = bool(getattr(player, "natural_idle_reset_holding", lambda: False)())
    if explicit_stop_hold and sess == "closed":
        return sess, False, False
    if (
        explicit_stop_hold
        and (not has_now_playing)
        and queue_length <= 0
        and sess in ("idle", "closed")
    ):
        return sess, False, False
    if (
        natural_idle_hold
        and (not has_now_playing)
        and queue_length <= 0
        and sess in ("idle", "closed")
    ):
        return sess, False, False
    if not playing:
        try:
            if bool(getattr(player, "playback_transitioning", lambda: False)()):
                playing = True
        except Exception:
            pass
    if not playing and isinstance(getattr(state, "NOW_PLAYING", None), dict):
        if sess not in ("idle", "closed"):
            playing = True
    return sess, playing, paused


def _derive_playback_runtime_state(
    *,
    sess: str,
    playing: bool,
    paused: bool,
    has_now_playing: bool,
    queue_length: int,
    transition_active: bool = False,
    telemetry_source: str = "none",
    telemetry_freshness: str = "unknown",
    backend_ready: bool | None = None,
) -> tuple[str, str]:
    sess_val = str(sess or "idle").strip().lower() or "idle"
    source_val = str(telemetry_source or "none").strip().lower() or "none"
    freshness_val = str(telemetry_freshness or "unknown").strip().lower() or "unknown"
    transition_reason = "queue_handoff" if int(queue_length or 0) > 0 else "play_transition"

    if sess_val == "closed":
        return "closed", "session_closed"
    if (
        backend_ready is False
        and has_now_playing
        and sess_val not in ("idle", "closed")
        and not transition_active
    ):
        return "degraded", "backend_not_ready"
    if playing:
        if paused:
            return "paused", ("runtime_paused" if source_val != "none" else "session_paused")
        if transition_active:
            return "buffering", transition_reason
        if freshness_val == "stale":
            return "degraded", "telemetry_stale"
        return "playing", ("runtime_active" if source_val != "none" else "session_active")
    if transition_active:
        return "buffering", transition_reason
    if source_val == "qt_runtime_stale" or freshness_val == "stale":
        return "degraded", "telemetry_stale"
    if has_now_playing:
        if sess_val in ("playing", "paused"):
            return "buffering", "session_runtime_gap"
        if sess_val not in ("idle", "closed"):
            return "buffering", "session_open_no_media"
    return "idle", "no_active_session"


def _playback_state_fast_snapshot() -> dict[str, object]:
    sess, playing, paused = _session_playing_fast()
    has_now_playing = isinstance(getattr(state, "NOW_PLAYING", None), dict)
    queue_length = len(getattr(state, "QUEUE", []) or [])
    transition_active = False
    try:
        manual_transition = bool(getattr(player, "playback_transitioning", lambda: False)())
        queue_handoff_transition = ((sess in ("playing", "paused")) or has_now_playing) and bool(
            getattr(player, "auto_next_transitioning", lambda: False)()
        )
        transition_active = bool(manual_transition or queue_handoff_transition)
    except Exception:
        transition_active = False
    try:
        explicit_stop_hold = float(getattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0) or 0.0) > (
            time.time() + 60.0
        )
    except Exception:
        explicit_stop_hold = False
    natural_idle_hold = bool(getattr(player, "natural_idle_reset_holding", lambda: False)())
    closed_stop_hold = explicit_stop_hold and sess == "closed"
    natural_idle_clear_hold = (
        natural_idle_hold
        and queue_length <= 0
        and (not has_now_playing)
        and sess in ("idle", "closed")
    )
    payload: dict[str, object] = {
        "state": sess,
        "idle_dashboard_enabled": bool(
            (state.get_settings() if hasattr(state, "get_settings") else {}).get(
                "idle_dashboard_enabled", True
            )
        ),
        "idle_notifications_enabled": bool(
            (state.get_settings() if hasattr(state, "get_settings") else {}).get(
                "idle_notifications_enabled", True
            )
        ),
        "playing": bool(playing),
        "paused": bool(paused),
        "has_now_playing": has_now_playing,
        "queue_length": queue_length,
        "playback_telemetry_source": "none",
        "playback_telemetry_freshness": "unknown",
        "position": None,
        "duration": None,
        "volume": None,
        "mute": None,
        "backend_ready": None,
        "native_qt_telemetry_selected": False,
        "native_qt_mpv_runtime_playback_active": None,
        "native_qt_mpv_runtime_stream_loaded": None,
        "native_qt_mpv_runtime_playback_started": None,
        "transitioning_between_items": transition_active,
        "transition_in_progress": transition_active,
        "dvr": None,
        "ts": int(time.time() * 1000),
    }
    try:
        qt_runtime = dict(getattr(player, "qt_shell_runtime_telemetry", lambda **_: {})() or {})
    except Exception:
        qt_runtime = {}

    field_map = (
        ("position", "mpv_runtime_time_pos"),
        ("duration", "mpv_runtime_duration"),
        ("volume", "mpv_runtime_volume"),
        ("mute", "mpv_runtime_mute"),
    )

    ipc_demuxer_cache: dict[str, object] | None = None

    def fill_from_mpv_ipc(*, force: bool = False) -> bool:
        nonlocal ipc_demuxer_cache
        if not force and not (bool(payload.get("playing")) or bool(payload.get("paused"))):
            return False
        try:
            props = player.mpv_get_many(["pause", "volume", "mute", "time-pos", "duration", "demuxer-cache-state"])
        except Exception:
            props = {}
        if not isinstance(props, dict):
            return False
        filled = False
        fallback_map = {
            "position": "time-pos",
            "duration": "duration",
            "volume": "volume",
            "mute": "mute",
        }
        for field, key in fallback_map.items():
            value = props.get(key)
            if value is not None:
                payload[field] = value
                filled = True
        if props.get("demuxer-cache-state") is not None:
            ipc_demuxer_cache = props.get("demuxer-cache-state")
        fallback_paused = props.get("pause")
        if isinstance(fallback_paused, bool):
            payload["paused"] = fallback_paused
            filled = True
        if filled:
            payload["playback_telemetry_source"] = "mpv_ipc"
            payload["playback_telemetry_freshness"] = "unknown"
            payload["backend_ready"] = True
        return filled

    def _populate_dvr() -> None:
        if has_now_playing and (bool(payload.get("playing")) or bool(payload.get("paused"))):
            now_item = getattr(state, "NOW_PLAYING", None)
            is_live = player._item_looks_like_live_stream(now_item) or (
                isinstance(now_item, dict)
                and (bool(now_item.get("is_live")) or str(now_item.get("provider") or "").lower() == "iptv")
            )
            if is_live:
                cache_state = qt_runtime.get("mpv_runtime_demuxer_cache_state") or ipc_demuxer_cache
                payload["dvr"] = player.extract_dvr_status(
                    cache_state,
                    pos=payload.get("position"),
                    dur=payload.get("duration"),
                    is_live=True,
                )

    if not bool(qt_runtime.get("selected")):
        fill_from_mpv_ipc()
        _populate_dvr()
        runtime_state, runtime_reason = _derive_playback_runtime_state(
            sess=sess,
            playing=bool(payload.get("playing")),
            paused=bool(payload.get("paused")),
            has_now_playing=has_now_playing,
            queue_length=queue_length,
            transition_active=transition_active,
            telemetry_source=str(payload.get("playback_telemetry_source") or "none"),
            telemetry_freshness=str(payload.get("playback_telemetry_freshness") or "unknown"),
            backend_ready=payload.get("backend_ready")
            if payload.get("backend_ready") is not None
            else None,
        )
        payload.update(state.update_playback_runtime_state(runtime_state, runtime_reason))
        return payload

    freshness = str(qt_runtime.get("freshness") or "unknown")
    source = "none"
    if bool(qt_runtime.get("available")):
        source = "qt_runtime"
    elif freshness == "stale":
        source = "qt_runtime_stale"
    if source != "none":
        payload["playback_telemetry_source"] = source
        payload["playback_telemetry_freshness"] = freshness
    payload["native_qt_telemetry_selected"] = bool(qt_runtime.get("selected"))
    payload["native_qt_mpv_runtime_playback_active"] = qt_runtime.get("mpv_runtime_playback_active")
    payload["native_qt_mpv_runtime_stream_loaded"] = qt_runtime.get("mpv_runtime_stream_loaded")
    payload["native_qt_mpv_runtime_playback_started"] = qt_runtime.get(
        "mpv_runtime_playback_started"
    )
    payload["backend_ready"] = (
        bool(qt_runtime.get("available")) if qt_runtime.get("selected") is not None else None
    )

    for field, key in field_map:
        value = qt_runtime.get(key)
        if value is not None:
            payload[field] = value

    runtime_paused = qt_runtime.get("mpv_runtime_paused")
    if isinstance(runtime_paused, bool):
        payload["paused"] = runtime_paused

    runtime_playing = any(
        qt_runtime.get(key) is True
        for key in (
            "mpv_runtime_playback_active",
            "mpv_runtime_stream_loaded",
            "mpv_runtime_playback_started",
        )
    )
    sample_detail = str(qt_runtime.get("mpv_runtime_sample_detail") or "").strip().lower()
    missing_runtime_fields = [field for field, _key in field_map if payload.get(field) is None]
    if (bool(payload.get("playing")) or runtime_playing) and (
        missing_runtime_fields or sample_detail.startswith("subprocess_runtime")
    ):
        fill_from_mpv_ipc(force=runtime_playing)
    if runtime_playing and not closed_stop_hold and not natural_idle_clear_hold:
        payload["playing"] = True
        payload["state"] = "paused" if bool(payload.get("paused")) else "playing"
    elif closed_stop_hold:
        transition_active = False
        payload["playing"] = False
        payload["paused"] = False
        payload["state"] = "closed"
        payload["native_qt_mpv_runtime_playback_active"] = False
        payload["native_qt_mpv_runtime_stream_loaded"] = False
        payload["native_qt_mpv_runtime_playback_started"] = False
    elif natural_idle_clear_hold:
        payload["playing"] = False
        payload["paused"] = False
        payload["state"] = "idle"
    transition_active = bool(transition_active)
    payload["transitioning_between_items"] = transition_active
    payload["transition_in_progress"] = transition_active
    _populate_dvr()
    runtime_state, runtime_reason = _derive_playback_runtime_state(
        sess=str(payload.get("state") or sess),
        playing=bool(payload.get("playing")),
        paused=bool(payload.get("paused")),
        has_now_playing=has_now_playing,
        queue_length=queue_length,
        transition_active=transition_active,
        telemetry_source=str(payload.get("playback_telemetry_source") or "none"),
        telemetry_freshness=str(payload.get("playback_telemetry_freshness") or "unknown"),
        backend_ready=payload.get("backend_ready")
        if payload.get("backend_ready") is not None
        else None,
    )
    payload.update(state.update_playback_runtime_state(runtime_state, runtime_reason))
    return payload


def _status_payload() -> dict[str, object]:
    settings_snapshot = state.get_settings() if hasattr(state, "get_settings") else {}
    with state.QUEUE_LOCK:
        state.ensure_queue_item_ids(state.QUEUE)
        q = list(state.QUEUE)
    sess = getattr(state, "SESSION_STATE", "idle")
    has_now_playing = isinstance(getattr(state, "NOW_PLAYING", None), dict)
    try:
        explicit_stop_hold = float(getattr(state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0) or 0.0) > (
            time.time() + 60.0
        )
    except Exception:
        explicit_stop_hold = False
    natural_idle_hold = bool(getattr(player, "natural_idle_reset_holding", lambda: False)())
    playing = player.is_playing()
    transitioning_between_items = False
    try:
        manual_transition = bool(getattr(player, "playback_transitioning", lambda: False)())
        queue_handoff_transition = ((sess in ("playing", "paused")) or has_now_playing) and bool(
            getattr(player, "auto_next_transitioning", lambda: False)()
        )
        if (
            (not playing)
            and bool(getattr(player, "_qt_shell_backend_enabled", lambda: False)())
            and (sess != "closed")
            and (manual_transition or queue_handoff_transition)
        ):
            # Qt startup/handoff gaps: keep UI in playing mode to avoid idle flashes.
            playing = True
            transitioning_between_items = True
    except Exception:
        transitioning_between_items = False
    if explicit_stop_hold and str(sess or "idle").strip().lower() == "closed":
        playing = False
        transitioning_between_items = False
    elif (
        explicit_stop_hold
        and (not has_now_playing)
        and (not q)
        and str(sess or "idle").strip().lower() in ("idle", "closed")
    ):
        playing = False
        transitioning_between_items = False
    elif (
        natural_idle_hold
        and (not has_now_playing)
        and (not q)
        and str(sess or "idle").strip().lower() in ("idle", "closed")
    ):
        playing = False
        transitioning_between_items = False
    runtime = _runtime_capabilities(playing=playing)
    # Treat the status assembler as the final trust boundary too. Runtime
    # adapters need the signed playback URL internally, but no adapter or test
    # double should be able to publish its credential-bearing form.
    runtime["native_qt_mpv_runtime_path"] = public_media.sanitize_public_url(
        runtime.get("native_qt_mpv_runtime_path")
    )
    effective_ytdlp_format = None
    try:
        effective_ytdlp_format = str(
            getattr(player, "_effective_ytdl_format", lambda s=None: "")(settings_snapshot) or ""
        )
    except Exception:
        effective_ytdlp_format = ""
    now_playing_item = getattr(state, "NOW_PLAYING", None)
    is_live_playing = bool(
        playing
        and (
            player._item_looks_like_live_stream(now_playing_item)
            or (
                isinstance(now_playing_item, dict)
                and (
                    bool(now_playing_item.get("is_live"))
                    or str(now_playing_item.get("provider") or "").lower() == "iptv"
                )
            )
        )
    )
    props: dict[str, object] = {}
    if playing:
        prop_names = ["pause", "volume", "mute", "time-pos", "duration"]
        if is_live_playing:
            prop_names.append("demuxer-cache-state")
        props = player.mpv_get_many(prop_names)
    paused = bool(props.get("pause")) if playing else False
    if playing and "pause" not in props:
        native_qt_paused = runtime.get("native_qt_mpv_runtime_paused")
        if isinstance(native_qt_paused, bool):
            paused = native_qt_paused
    # Lightweight session state (Phase 1 UX)
    if playing:
        sess = "paused" if paused else "playing"
        state.set_session_state(sess)
    elif sess not in ("closed",):
        if bool(getattr(player, "startup_session_restore_pending", lambda: False)()):
            # UI/status polling begins before the display runtime is ready.
            # Preserve the persisted candidate until the autoplay worker can
            # restore it instead of demoting it to idle and losing resume.
            paused = sess == "paused"
        elif sess == "paused" and isinstance(state.NOW_PLAYING, dict):
            # Preserve an explicit paused session during runtime telemetry gaps.
            # The autoplay worker treats idle as a natural end, so status/SSE
            # must not demote a resumable current item back to idle.
            playing = True
            paused = True
            state.set_session_state("paused")
        elif (
            sess == "playing"
            and isinstance(state.NOW_PLAYING, dict)
            and not (
                bool(getattr(player, "native_qt_playback_explicitly_ended", lambda: False)())
                and bool(
                    getattr(player, "_runtime_gap_completion_plausible", lambda _n: False)(
                        state.NOW_PLAYING
                    )
                )
            )
            and (
                str(state.NOW_PLAYING.get("provider") or "").strip().lower() == "iptv"
                or player._item_looks_like_live_stream(state.NOW_PLAYING)
            )
        ):
            # Runtime telemetry can briefly disappear while a live stream
            # buffers. Keep only live/IPTV sessions open; ordinary VOD falls
            # through so a crashed player still demotes to idle instead of
            # sticking in a stale playing/buffering session.
            pass
        else:
            native_active = False
            try:
                native_active = bool(
                    getattr(player, "_qt_runtime_active", lambda **_: False)(
                        require_active_session=False
                    )
                )
            except Exception:
                native_active = False
            if native_active and isinstance(state.NOW_PLAYING, dict):
                sess = "playing"
                state.set_session_state(sess)
            else:
                sess = "idle"
                state.set_session_state(sess)
    now_playing = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else state.NOW_PLAYING
    # Cleanup stale resumable-close markers when session is no longer "closed".
    if (
        (not playing)
        and sess != "closed"
        and isinstance(now_playing, dict)
        and bool(now_playing.get("closed"))
    ):
        now_playing = None
        try:
            state.set_now_playing(None)
        except Exception:
            pass
    resume_avail = (sess == "closed") and bool(state.NOW_PLAYING)
    vol = props.get("volume") if playing else None
    mute = props.get("mute") if playing else None
    pos = props.get("time-pos") if playing else None
    dur = props.get("duration") if playing else None
    if playing and pos is None:
        native_qt_pos = runtime.get("native_qt_mpv_runtime_time_pos")
        if isinstance(native_qt_pos, (int, float)):
            pos = float(native_qt_pos)
    if playing and dur is None:
        native_qt_dur = runtime.get("native_qt_mpv_runtime_duration")
        if isinstance(native_qt_dur, (int, float)):
            dur = float(native_qt_dur)
    dvr = None
    if is_live_playing:
        cache_state = props.get("demuxer-cache-state")
        if cache_state is None and runtime.get("native_qt_mpv_runtime_demuxer_cache_state"):
            cache_state = runtime.get("native_qt_mpv_runtime_demuxer_cache_state")
        dvr = player.extract_dvr_status(cache_state, pos=pos, dur=dur, is_live=True)
    mdns = discovery_mdns.status()
    jf_status: dict[str, object] = {}
    try:
        jf_status = jellyfin_receiver.status() or {}
    except Exception:
        jf_status = {}
    jf_enabled = bool(jf_status.get("enabled"))
    jf_running = bool(jf_status.get("running"))
    jf_connected = bool(jf_status.get("connected"))
    jf_authenticated = bool(jf_status.get("authenticated"))
    jf_control_auth_source = str(jf_status.get("control_auth_source") or "none")
    jf_cast_target_scope = str(jf_status.get("cast_target_scope") or "unavailable")
    jf_cast_target_ready = bool(jf_status.get("cast_target_ready"))
    jf_catalog_auth_source = str(jf_status.get("catalog_auth_source") or "none")
    jf_catalog_ready = bool(jf_status.get("catalog_ready"))
    jf_sync_health = str(jf_status.get("sync_health") or "")
    jf_sync_health_reason = str(jf_status.get("sync_health_reason") or "")
    jf_last_sync_age_sec = jf_status.get("last_sync_age_sec")
    jf_stopped_suppressed_count = int(jf_status.get("stopped_suppressed_count") or 0)
    jf_stopped_dedupe_enabled = bool(jf_status.get("stopped_dedupe_enabled"))
    jf_stopped_dedupe_window_sec = jf_status.get("stopped_dedupe_window_sec")
    jf_complete_ratio = jf_status.get("complete_ratio")
    jf_complete_remaining_sec = jf_status.get("complete_remaining_sec")
    jf_catalog_user_id = str(jf_status.get("catalog_user_id") or "")
    jf_catalog_user_source = str(jf_status.get("catalog_user_source") or "none")
    jf_catalog_user_id_rejected = str(jf_status.get("catalog_user_id_rejected") or "")
    jf_catalog_cache_entries = int(jf_status.get("catalog_cache_entries") or 0)
    jf_catalog_cache_max_entries = int(jf_status.get("catalog_cache_max_entries") or 0)
    jf_catalog_cache_clears = int(jf_status.get("catalog_cache_clears") or 0)
    jf_catalog_cache_last_cleared_ts = jf_status.get("catalog_cache_last_cleared_ts")
    jf_last_error = str(jf_status.get("last_error") or "")
    jf_server_type = (
        str(
            jf_status.get("server_type")
            or settings_snapshot.get("jellyfin_server_type")
            or "jellyfin"
        )
        .strip()
        .lower()
    )
    if jf_server_type not in ("jellyfin", "emby"):
        jf_server_type = "jellyfin"
    jf_server_url_configured = bool(
        str(jf_status.get("server_url") or "").strip()
        or str(settings_snapshot.get("jellyfin_server_url") or "").strip()
    )
    playback_telemetry_source = "none"
    playback_telemetry_freshness = "unknown"
    native_qt_runtime_mode = bool(
        runtime.get("player_backend") == "qt"
        and str(runtime.get("qt_runtime_mode_effective") or "") != "external_mpv"
    )
    if playing:
        native_qt_source = str(runtime.get("native_qt_telemetry_source") or "")
        if native_qt_source and native_qt_source != "none":
            playback_telemetry_source = native_qt_source
            playback_telemetry_freshness = str(
                runtime.get("native_qt_telemetry_freshness") or "unknown"
            )
        elif (not native_qt_runtime_mode) and bool(runtime.get("ipc_socket_exists")):
            playback_telemetry_source = "mpv_ipc"
            playback_telemetry_freshness = "unknown"
    include_mpv_log_tail = str(
        os.getenv("RELAYTV_STATUS_INCLUDE_MPV_LOG", "0") or ""
    ).strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    runtime_state_info = state.update_playback_runtime_state(
        *_derive_playback_runtime_state(
            sess=str(sess or "idle"),
            playing=bool(playing),
            paused=bool(paused),
            has_now_playing=isinstance(now_playing, dict),
            queue_length=len(q),
            transition_active=bool(transitioning_between_items),
            telemetry_source=playback_telemetry_source,
            telemetry_freshness=playback_telemetry_freshness,
            backend_ready=runtime.get("backend_ready") if isinstance(runtime, dict) else None,
        )
    )
    annotated_now_playing = _annotate_upload_item(now_playing)
    annotated_queue = _annotate_queue_items(q)
    iptv_status: dict[str, object] = {"enabled": iptv_service.enabled()}
    if iptv_status["enabled"]:
        try:
            iptv_status = iptv_service.status()
        except Exception:
            iptv_status.update({"source_count": 0, "channel_count": 0})
    browse_st: dict[str, object] = {}
    try:
        browse_st = browse_service.status_summary()
    except Exception:
        browse_st = {}
    # Durable-write health. A device whose disk stopped accepting writes used
    # to look completely healthy while quietly discarding every setting and
    # queue change; the key is absent while writes are landing, so the payload
    # only grows when something is actually wrong.
    persistence = (
        state.persistence_health() if hasattr(state, "persistence_health") else {"ok": True}
    )

    payload: dict[str, object] = {
        "state": sess,
        "device_name": str(settings_snapshot.get("device_name") or "RelayTV"),
        "idle_dashboard_enabled": bool(settings_snapshot.get("idle_dashboard_enabled", True)),
        "idle_notifications_enabled": bool(
            settings_snapshot.get("idle_notifications_enabled", True)
        ),
        "mdns_advertising": bool(mdns.get("active")),
        "mdns_service_type": str(mdns.get("service_type") or ""),
        "iptv_enabled": bool(iptv_status.get("enabled")),
        "iptv_source_count": int(iptv_status.get("source_count") or 0),
        "iptv_channel_count": int(iptv_status.get("channel_count") or 0),
        "browse_enabled": bool(browse_st.get("enabled")),
        "browse_connected": bool(browse_st.get("connected")),
        "browse_server_count": len(browse_st.get("servers") or []),
        "browse_connected_count": sum(
            1 for server in (browse_st.get("servers") or [])
            if server.get("enabled") and server.get("connected")
        ),
        "browse_best_latency_ms": browse_st.get("best_latency_ms"),
        "jellyfin_enabled": jf_enabled,
        "jellyfin_running": jf_running,
        "jellyfin_connected": jf_connected,
        "jellyfin_authenticated": jf_authenticated,
        "jellyfin_control_auth_source": jf_control_auth_source,
        "jellyfin_cast_target_scope": jf_cast_target_scope,
        "jellyfin_cast_target_ready": jf_cast_target_ready,
        "jellyfin_catalog_auth_source": jf_catalog_auth_source,
        "jellyfin_catalog_ready": jf_catalog_ready,
        "jellyfin_sync_health": jf_sync_health,
        "jellyfin_sync_health_reason": jf_sync_health_reason,
        "jellyfin_last_sync_age_sec": jf_last_sync_age_sec,
        "jellyfin_stopped_suppressed_count": jf_stopped_suppressed_count,
        "jellyfin_stopped_dedupe_enabled": jf_stopped_dedupe_enabled,
        "jellyfin_stopped_dedupe_window_sec": jf_stopped_dedupe_window_sec,
        "jellyfin_complete_ratio": jf_complete_ratio,
        "jellyfin_complete_remaining_sec": jf_complete_remaining_sec,
        "jellyfin_catalog_user_id": jf_catalog_user_id,
        "jellyfin_catalog_user_source": jf_catalog_user_source,
        "jellyfin_catalog_user_id_rejected": jf_catalog_user_id_rejected,
        "jellyfin_catalog_cache_entries": jf_catalog_cache_entries,
        "jellyfin_catalog_cache_max_entries": jf_catalog_cache_max_entries,
        "jellyfin_catalog_cache_clears": jf_catalog_cache_clears,
        "jellyfin_catalog_cache_last_cleared_ts": jf_catalog_cache_last_cleared_ts,
        "jellyfin_last_error": jf_last_error,
        "jellyfin_server_type": jf_server_type,
        "jellyfin_server_url_configured": jf_server_url_configured,
        "jellyfin_playback_mode": _effective_jellyfin_playback_mode(settings_snapshot),
        "pause_reason": state.get_pause_reason() if hasattr(state, "get_pause_reason") else None,
        "resume_available": resume_avail,
        # Same authoritative signal the fast snapshot carries; without it the
        # client's fast/full views can disagree at idle and flap the UI.
        "has_now_playing": isinstance(now_playing, dict),
        "playing": playing,
        "paused": paused,
        "playback_telemetry_source": playback_telemetry_source,
        "playback_telemetry_freshness": playback_telemetry_freshness,
        "volume": vol,
        "mute": mute,
        "position": pos,
        "duration": dur,
        "dvr": dvr,
        "now_playing": annotated_now_playing,
        "queue": annotated_queue,
        "queue_length": len(q),
        "transitioning_between_items": transitioning_between_items,
        "transition_in_progress": bool(transitioning_between_items),
        "last_transition_reason": str(
            runtime_state_info.get("playback_runtime_state_reason") or ""
        ),
        "mpv_log_tail": player.get_mpv_log_tail(40) if include_mpv_log_tail else [],
        **runtime_state_info,
        **runtime,
        "effective_ytdlp_format": effective_ytdlp_format,
    }
    if not persistence.get("ok", True):
        payload["persistence"] = persistence
    return payload


@router.get("/status")
def status():
    return _status_payload()


async def _ui_events_sse(request: Request) -> object:
    async def gen():
        subscription = realtime_hub.subscribe(
            UI_CHANNEL,
            transport="sse",
            maxsize=100,
            replay_latest=True,
        )
        _ACTIVE_REALTIME_SUBSCRIPTIONS.add(subscription)
        last_emit_ts = 0.0

        try:
            hello = _json.dumps(
                {"type": "hello", "ts": time.time()}, separators=(",", ":"), ensure_ascii=False
            )
            yield f"event: hello\ndata: {hello}\n\n"
            last_emit_ts = time.time()

            while True:
                if await request.is_disconnected():
                    break

                try:
                    message = await asyncio.wait_for(subscription.get(), timeout=5.0)
                    payload = _json.dumps(message.data, separators=(",", ":"), ensure_ascii=False)
                    yield f"event: {message.event}\ndata: {payload}\n\n"
                    last_emit_ts = time.time()
                    closed = False
                    while True:
                        try:
                            message = subscription.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                        except RealtimeSubscriptionClosed:
                            closed = True
                            break
                        payload = _json.dumps(
                            message.data, separators=(",", ":"), ensure_ascii=False
                        )
                        yield f"event: {message.event}\ndata: {payload}\n\n"
                        last_emit_ts = time.time()
                    if closed:
                        break
                except asyncio.TimeoutError:
                    pass
                except RealtimeSubscriptionClosed:
                    break

                # Idle ping cadence must stay well inside the client's health
                # window (app.js _uiEventHealthy) or a quiet stream reads as dead.
                if (time.time() - last_emit_ts) >= 5.0:
                    ping = _json.dumps(
                        {"type": "ping", "ts": time.time()},
                        separators=(",", ":"),
                        ensure_ascii=False,
                    )
                    yield f"event: ping\ndata: {ping}\n\n"
                    last_emit_ts = time.time()
        finally:
            _ACTIVE_REALTIME_SUBSCRIPTIONS.discard(subscription)
            subscription.close()

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


_UI_SAMPLER_TASK: asyncio.Task | None = None
_UI_SAMPLER_STOP: asyncio.Event | None = None


async def _ui_snapshot_sampler(stop_event: asyncio.Event) -> None:
    last_fast_json = ""
    last_status_json = ""
    last_has_now_playing = None
    last_queue_length = None
    last_full_ts = 0.0

    async def _wait(delay: float) -> None:
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass

    while not stop_event.is_set():
        if realtime_hub.subscriber_count(UI_CHANNEL) <= 0:
            last_fast_json = ""
            last_status_json = ""
            last_has_now_playing = None
            last_queue_length = None
            last_full_ts = 0.0
            await _wait(0.25)
            continue

        try:
            now_ts = time.monotonic()
            fast = await asyncio.to_thread(_playback_state_fast_snapshot)
            fast_json = _json.dumps(
                fast,
                separators=(",", ":"),
                ensure_ascii=False,
                sort_keys=True,
            )
            queue_length = int(fast.get("queue_length") or 0)
            has_now_playing = bool(fast.get("has_now_playing"))
            force_full = (
                last_queue_length is None
                or queue_length != last_queue_length
                or has_now_playing != last_has_now_playing
                or (now_ts - last_full_ts) >= 5.0
            )

            if fast_json != last_fast_json:
                last_fast_json = fast_json
                realtime_hub.publish(UI_CHANNEL, "playback", fast)

            if force_full:
                full = await asyncio.to_thread(_status_payload)
                full_json = _json.dumps(
                    full,
                    separators=(",", ":"),
                    ensure_ascii=False,
                    sort_keys=True,
                )
                if full_json != last_status_json:
                    last_status_json = full_json
                    realtime_hub.publish(UI_CHANNEL, "status", full)
                last_full_ts = time.monotonic()
                last_queue_length = queue_length
                last_has_now_playing = has_now_playing
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("ui_snapshot_sampler_failed", exc_info=True)
        await _wait(0.75)


async def start_realtime_runtime() -> None:
    global _UI_SAMPLER_STOP, _UI_SAMPLER_TASK
    if _UI_SAMPLER_TASK is not None and not _UI_SAMPLER_TASK.done():
        return
    _UI_SAMPLER_STOP = asyncio.Event()
    _UI_SAMPLER_TASK = asyncio.create_task(
        _ui_snapshot_sampler(_UI_SAMPLER_STOP),
        name="relaytv-ui-snapshot-sampler",
    )


async def stop_realtime_runtime() -> None:
    global _UI_SAMPLER_STOP, _UI_SAMPLER_TASK
    task = _UI_SAMPLER_TASK
    stop_event = _UI_SAMPLER_STOP
    _UI_SAMPLER_TASK = None
    _UI_SAMPLER_STOP = None
    if stop_event is not None:
        stop_event.set()
    if hasattr(realtime_hub, "close_all"):
        try:
            realtime_hub.close_all()
        except Exception:
            pass
    active = list(_ACTIVE_REALTIME_SUBSCRIPTIONS)
    _ACTIVE_REALTIME_SUBSCRIPTIONS.clear()
    for subscription in active:
        try:
            subscription.close()
        except Exception:
            pass
    if task is not None:
        await asyncio.gather(task, return_exceptions=True)


def _websocket_requested_subprotocols(websocket: WebSocket) -> set[str]:
    raw = str(websocket.headers.get("sec-websocket-protocol") or "")
    return {item.strip() for item in raw.split(",") if item.strip()}


async def _ui_websocket_session(websocket: WebSocket) -> None:
    if SUBPROTOCOL not in _websocket_requested_subprotocols(websocket):
        await websocket.close(code=1002, reason="unsupported realtime protocol")
        return
    if not websocket_origin_allowed(
        origin=websocket.headers.get("origin"),
        host=websocket.headers.get("host"),
        websocket_scheme=str(websocket.scope.get("scheme") or "ws"),
    ):
        await websocket.close(code=1008, reason="origin not allowed")
        return

    await websocket.accept(subprotocol=SUBPROTOCOL)
    subscription = realtime_hub.subscribe(
        UI_CHANNEL,
        transport="websocket",
        maxsize=100,
        replay_latest=True,
    )
    _ACTIVE_REALTIME_SUBSCRIPTIONS.add(subscription)
    receive_task: asyncio.Task | None = None
    event_task: asyncio.Task | None = None
    try:
        hello = RealtimeEvent.create(
            "hello",
            0,
            {
                "protocol_version": PROTOCOL_VERSION,
                "heartbeat_sec": HEARTBEAT_SEC,
                "replay": False,
            },
        )
        await websocket.send_json(hello.envelope())
        receive_task = asyncio.create_task(websocket.receive())
        event_task = asyncio.create_task(subscription.get())

        while True:
            done, _pending = await asyncio.wait(
                {receive_task, event_task},
                timeout=float(HEARTBEAT_SEC),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if receive_task in done:
                incoming = receive_task.result()
                if incoming.get("type") == "websocket.disconnect":
                    break
                await websocket.close(code=1008, reason="read-only realtime channel")
                break
            if event_task in done:
                event = event_task.result()
                await websocket.send_json(event.envelope())
                while True:
                    try:
                        event = subscription.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    await websocket.send_json(event.envelope())
                event_task = asyncio.create_task(subscription.get())
                continue

            ping = RealtimeEvent.create(
                "ping",
                realtime_hub.current_sequence(UI_CHANNEL),
                {"type": "ping", "ts": time.time()},
            )
            await websocket.send_json(ping.envelope())
    except (WebSocketDisconnect, RealtimeSubscriptionClosed):
        pass
    finally:
        _ACTIVE_REALTIME_SUBSCRIPTIONS.discard(subscription)
        subscription.close()
        for task in (receive_task, event_task):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(task for task in (receive_task, event_task) if task is not None),
            return_exceptions=True,
        )


@router.get("/ui/events")
async def ui_events(request: Request):
    return await _ui_events_sse(request)


@router.get("/idle/weather")
def get_idle_weather():
    settings = state.get_settings() if hasattr(state, "get_settings") else {}
    idle_panels = settings.get("idle_panels") if isinstance(settings, dict) else {}
    weather_panel = idle_panels.get("weather") if isinstance(idle_panels, dict) else {}
    if not (isinstance(weather_panel, dict) and weather_panel.get("enabled")):
        raise HTTPException(status_code=404, detail="weather panel disabled")
    req = urllib.request.Request(
        _idle_weather_proxy_url(settings), headers={"User-Agent": "RelayTV/1.0"}
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            payload = _json.loads(response.read().decode("utf-8", errors="replace"))
    except Exception as exc:
        logger.warning("idle_weather_proxy_failed error=%s", exc)
        raise HTTPException(status_code=502, detail="weather fetch failed") from exc
    return JSONResponse(payload)


@router.get("/ui")
def ui(request: Request = None):
    html = r"""<!doctype html>
<html lang="__UI_LANG__" dir="__UI_DIR__">
<head>
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
  <meta name="theme-color" content="#05070d" />
  <link rel="manifest" href="/manifest.json" />
  <meta name="mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />
  <link rel="icon" type="image/svg+xml" href="/pwa/brand/logo.svg?v=2" />
  <link rel="shortcut icon" href="/pwa/brand/logo.svg?v=2" />
  <link rel="apple-touch-icon" href="/pwa/brand/logo.svg?v=2" />
  <title>RelayTV</title>
  <link rel="stylesheet" href="/static/ui/app.css?v=__UI_ASSET_V__" />
  <link rel="stylesheet" href="/static/ui/jellyfin.css?v=__UI_ASSET_V__" />
  <link rel="stylesheet" href="/static/ui/plex.css?v=__UI_ASSET_V__" />
  <link rel="stylesheet" href="/static/ui/iptv.css?v=__UI_ASSET_V__" />
  <link rel="stylesheet" href="/static/ui/seerr.css?v=__UI_ASSET_V__" />
  <link rel="stylesheet" href="/static/ui/peers.css?v=__UI_ASSET_V__" />
  <script>
    if ('serviceWorker' in navigator) {
      window.addEventListener('load', () => {
        navigator.serviceWorker.register('/sw.js').catch(()=>{});
      });
    }
  </script>
</head>
<body>
  <div class="wrap">
    <header>
      <div id="hdrBrand" class="hdrBrand">
        <span class="hdrKicker" aria-hidden="true">RelayTV</span>
        <div class="hdrBrandTitleRow">
          <h1 id="appBrandName">RelayTV</h1>
          <svg class="hdrBrandChevron" viewBox="0 0 24 24" aria-hidden="true"><path d="M6.5 9.5L12 15l5.5-5.5" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" fill="none"/></svg>
        </div>
      </div>
      <div class="hdrRight">
        <div id="hdrActions" class="hdrActions" role="toolbar" aria-label="Quick actions" data-i18n-aria-label="header.quick_actions">
          <button id="jellyfinOpenBtn" class="hdrActionBtn jfLaunch" title="Browse library" aria-label="Browse library" data-i18n-title="header.browse_aria" data-i18n-aria-label="header.browse_aria"><svg class="hdrActionIcon" viewBox="0 0 24 24" aria-hidden="true"><rect x="3.5" y="4.5" width="17" height="15" rx="3" stroke="currentColor" stroke-width="1.9" fill="none"/><path d="M10.2 9.3v5.4l4.6-2.7-4.6-2.7z" fill="currentColor"/></svg><span class="hdrActionLabel" data-i18n="header.browse">Browse</span></button>
          <button id="plexOpenBtn" class="hdrActionBtn plexLaunch" title="Browse library" aria-label="Browse library" data-i18n-title="header.browse_aria" data-i18n-aria-label="header.browse_aria"><svg class="hdrActionIcon" viewBox="0 0 24 24" aria-hidden="true"><rect x="3.5" y="4.5" width="17" height="15" rx="3" stroke="currentColor" stroke-width="1.9" fill="none"/><path d="M10.2 9.3v5.4l4.6-2.7-4.6-2.7z" fill="currentColor"/></svg><span class="hdrActionLabel" data-i18n="header.browse">Browse</span></button>
          <button id="seerrOpenBtn" class="hdrActionBtn seerrLaunch" title="Add movies and shows" aria-label="Add movies and shows" data-i18n-title="header.add_movies_and_shows" data-i18n-aria-label="header.add_movies_and_shows"><svg class="hdrActionIcon" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="8.5" stroke="currentColor" stroke-width="1.9" fill="none"/><path d="M12 8.2v7.6M8.2 12h7.6" stroke="currentColor" stroke-width="2" stroke-linecap="round" fill="none"/></svg><span class="hdrActionLabel" data-i18n="header.add">Add</span></button>
          <button id="iptvOpenBtn" class="hdrActionBtn iptvLaunch" title="Watch live TV" aria-label="Watch live TV" data-i18n-title="header.watch_live_tv" data-i18n-aria-label="header.watch_live_tv"><svg class="hdrActionIcon" viewBox="0 0 24 24" aria-hidden="true"><rect x="3.5" y="6.5" width="17" height="12" rx="2.6" stroke="currentColor" stroke-width="1.9" fill="none"/><path d="M8.5 3.2L12 6.5l3.5-3.3M8.5 21h7" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" fill="none"/></svg><span class="hdrActionLabel" data-i18n="header.tv">TV</span></button>
          <button id="addUrlBtn" class="hdrActionBtn hdrAddBtn" title="Play a link" aria-label="Play a link" data-i18n-title="header.play_a_link" data-i18n-aria-label="header.play_a_link"><svg class="hdrActionIcon" viewBox="0 0 24 24" aria-hidden="true"><path d="M10 14a4.5 4.5 0 0 0 6.36 0l2.5-2.5a4.5 4.5 0 0 0-6.36-6.36l-1.25 1.25" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" fill="none"/><path d="M14 10a4.5 4.5 0 0 0-6.36 0l-2.5 2.5a4.5 4.5 0 0 0 6.36 6.36l1.25-1.25" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" fill="none"/></svg><span class="hdrActionLabel" data-i18n="header.link">Link</span></button>
        </div>
        <div class="hdrUtils">
          <button id="notifyOpenBtn" class="hdrNotifyBtn" title="Send notification" aria-label="Send notification" data-i18n-title="header.send_notification" data-i18n-aria-label="header.send_notification">
            <svg class="notifyGlyph" viewBox="0 0 24 24" aria-hidden="true"><path d="M18 8a6 6 0 1 0-12 0c0 7-3 9-3 9h18s-3-2-3-9" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" fill="none"/><path d="M13.7 21a2 2 0 0 1-3.4 0" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" fill="none"/></svg>
          </button>
          <div id="hdrMenuWrap" class="hdrMenuWrap">
            <button id="hdrMenuBtn" class="hdrMenuBtn" title="Menu" aria-label="Menu" aria-expanded="false" aria-haspopup="menu" aria-controls="hdrMenuPanel" data-i18n-title="header.menu" data-i18n-aria-label="header.menu">
              <svg class="menuGlyph" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h16M4 12h16M4 17h16" stroke="currentColor" stroke-width="2" stroke-linecap="round" fill="none"/></svg>
            </button>
            <div id="hdrMenuPanel" class="hdrMenuPanel hidden" role="menu" aria-label="Header menu" data-i18n-aria-label="header.header_menu">
              <button id="notifyMenuBtn" class="hdrMenuItem" role="menuitem" title="Send notification" data-i18n-title="header.send_notification"><svg class="miIcon" viewBox="0 0 24 24" aria-hidden="true"><path d="M18 8a6 6 0 1 0-12 0c0 7-3 9-3 9h18s-3-2-3-9" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" fill="none"/><path d="M13.7 21a2 2 0 0 1-3.4 0" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" fill="none"/></svg><span data-i18n="header.notification">Notification</span></button>
              <button id="histBtn" class="hdrMenuItem" role="menuitem" title="History" data-i18n-title="header.history"><svg class="miIcon" viewBox="0 0 24 24" aria-hidden="true"><path d="M4.5 5v4H8.5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" fill="none"/><path d="M5.2 9a8 8 0 1 1-1.1 4.5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" fill="none"/><path d="M12 8.5V12l2.6 1.7" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" fill="none"/></svg><span data-i18n="header.history">History</span></button>
              <button id="aboutBtn" class="hdrMenuItem" role="menuitem" title="About RelayTV" data-i18n-title="header.about_aria"><svg class="miIcon" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="8.6" stroke="currentColor" stroke-width="1.8" fill="none"/><path d="M12 11.2v5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" fill="none"/><circle cx="12" cy="7.9" r="1.15" fill="currentColor"/></svg><span data-i18n="header.about">About</span></button>
              <button id="settingsBtn" class="hdrMenuItem" role="menuitem" title="Settings" data-i18n-title="header.settings"><svg class="miIcon" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h8m6 0h2M4 12h2m6 0h8M4 17h10m6 0h0" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" fill="none"/><circle cx="15" cy="7" r="2" stroke="currentColor" stroke-width="1.8" fill="none"/><circle cx="9" cy="12" r="2" stroke="currentColor" stroke-width="1.8" fill="none"/><circle cx="17" cy="17" r="2" stroke="currentColor" stroke-width="1.8" fill="none"/></svg><span data-i18n="header.settings">Settings</span></button>
              <div class="hdrMenuTheme" role="group" aria-label="Theme" data-i18n-aria-label="header.theme">
                <span class="mtLabel" data-i18n="header.theme">Theme</span>
                <div class="mtSeg">
                  <button type="button" class="mtBtn" data-theme-mode="auto" role="menuitemradio" aria-checked="true" data-i18n="common.auto">Auto</button>
                  <button type="button" class="mtBtn" data-theme-mode="dark" role="menuitemradio" aria-checked="false" data-i18n="header.dark">Dark</button>
                  <button type="button" class="mtBtn" data-theme-mode="light" role="menuitemradio" aria-checked="false" data-i18n="header.light">Light</button>
                </div>
              </div>
              <div id="hdrMenuAndroidSection" class="hdrMenuAndroid hidden" role="group" aria-label="Android app" data-i18n-aria-label="header.android_app">
                <button id="androidServersBtn" type="button" class="hdrMenuItem" role="menuitem" title="Switch server" data-i18n-title="header.switch_server"><svg class="miIcon" viewBox="0 0 24 24" aria-hidden="true"><rect x="3.5" y="4.5" width="17" height="6" rx="2" stroke="currentColor" stroke-width="1.8" fill="none"/><rect x="3.5" y="13.5" width="17" height="6" rx="2" stroke="currentColor" stroke-width="1.8" fill="none"/><circle cx="7.5" cy="7.5" r="1" fill="currentColor"/><circle cx="7.5" cy="16.5" r="1" fill="currentColor"/></svg><span data-i18n="header.switch_server">Switch server</span></button>
                <button id="androidSettingsBtn" type="button" class="hdrMenuItem" role="menuitem" title="App settings" data-i18n-title="header.app_settings"><svg class="miIcon" viewBox="0 0 24 24" aria-hidden="true"><rect x="6.5" y="3.5" width="11" height="17" rx="2.4" stroke="currentColor" stroke-width="1.8" fill="none"/><path d="M10.5 17.5h3" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" fill="none"/></svg><span data-i18n="header.app_settings">App settings</span></button>
                <button id="androidReloadBtn" type="button" class="hdrMenuItem" role="menuitem" title="Reload" data-i18n-title="header.reload"><svg class="miIcon" viewBox="0 0 24 24" aria-hidden="true"><path d="M19.5 6.5v4.5H15" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" fill="none"/><path d="M19 11a7.5 7.5 0 1 0-1.6 5.4" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" fill="none"/></svg><span data-i18n="header.reload">Reload</span></button>
                <button id="androidPrivacyBtn" type="button" class="hdrMenuItem" role="menuitem" title="Privacy policy" data-i18n-title="header.privacy_policy"><svg class="miIcon" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.5l7 3v5.2c0 4.4-3 7.5-7 8.8-4-1.3-7-4.4-7-8.8V6.5l7-3z" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" fill="none"/></svg><span data-i18n="header.privacy_policy">Privacy policy</span></button>
              </div>
              <div class="hdrMenuFoot"><span id="menuDeviceName">RelayTV</span><span id="menuAppVersion"></span></div>
            </div>
          </div>
        </div>
      </div>
    </header>

    <div id="connBadge" class="connBadge hidden" role="status" aria-live="polite" data-i18n="header.reconnecting">Reconnecting…</div>

    <!-- Hidden by default: manual URL modal (opened via Link button) -->
    <div id="addBackdrop" class="modalBackdrop hidden" role="dialog" aria-modal="true" aria-labelledby="addModalTitle">
      <div class="modal addModal">
        <div class="modalTop">
          <div id="addModalTitle" class="modalTitle" data-i18n="header.play_a_link">Play a link</div>
          <div class="modalBtns">
            <button id="addCloseBtn" class="iconBtn sm" title="Close" aria-label="Close" data-i18n-title="common.close" data-i18n-aria-label="common.close">✕</button>
          </div>
        </div>

        <section class="amSection">
          <div class="fieldRow">
            <input id="addUrlInput" class="urlInput" type="url" dir="ltr" inputmode="url" autocomplete="off" spellcheck="false" placeholder="Paste a video URL…"  data-i18n-placeholder="link.paste_a_video_url"/>
            <button id="addPasteBtn" class="iconBtn sm" title="Paste from clipboard" aria-label="Paste" data-i18n-title="link.paste_from_clipboard" data-i18n-aria-label="link.paste">
              <svg width="18" height="18" viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
                <path d="M9 4h6a2 2 0 0 1 2 2v2H7V6a2 2 0 0 1 2-2Z" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/>
                <path d="M7 8H6a2 2 0 0 0-2 2v10a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V10a2 2 0 0 0-2-2h-1" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>
              </svg>
            </button>
          </div>
          <div class="modalBtns amActions">
            <button id="addQueueBtn" title="Add to queue" data-i18n="link.queue" data-i18n-title="queue.add_url">Queue</button>
            <button id="addPlayBtn" class="good" title="Play now" data-i18n="remote.play" data-i18n-title="queue.play_now">Play</button>
            <button id="addPlaylistBtn" class="hidden" type="button" data-i18n="link.add_entire_playlist">Add entire playlist</button>
          </div>
          <div id="playlistLinkHint" class="helperTxt hidden"></div>
          <div id="playlistImportPanel" class="amSection hidden">
            <div id="playlistImportStatus" class="helperTxt" role="status" aria-live="polite"></div>
            <div class="modalBtns amActions">
              <button id="playlistImportCancel" class="hidden" type="button" data-i18n="link.cancel_import">Cancel import</button>
              <button id="playlistImportCheck" class="hidden" type="button" data-i18n="link.check_status">Check status</button>
              <button id="playlistImportDismiss" class="hidden" type="button" data-i18n="link.dismiss">Dismiss</button>
            </div>
          </div>
          <div id="addHelperTxt" class="helperTxt" data-default="Tip: Clipboard paste works automatically on modern browsers (https/PWA/localhost only). “Queue” keeps the current playback." data-i18n="link.tip_clipboard_paste_works_automatically">Tip: Clipboard paste works automatically on modern browsers (https/PWA/localhost only). “Queue” keeps the current playback.</div>
        </section>
      </div>
    </div>

    <!-- Hidden by default: toast notification modal (opened via Notify button) -->
    <div id="notifyBackdrop" class="modalBackdrop hidden" role="dialog" aria-modal="true" aria-labelledby="notifyModalTitle">
      <div class="modal addModal notifyModal">
        <div class="modalTop">
          <div id="notifyModalTitle" class="modalTitle" data-i18n="notify.toast_notification">Toast notification</div>
          <div class="modalBtns">
            <button id="notifyCloseBtn" class="iconBtn sm" title="Close" aria-label="Close" data-i18n-title="common.close" data-i18n-aria-label="common.close">✕</button>
          </div>
        </div>

        <section id="notifySection" class="amSection">
          <div class="notifyField">
            <label for="notifyTitleInput" data-i18n="notify.title_optional">Title (optional)</label>
            <input id="notifyTitleInput" class="notifyInput" type="text" maxlength="120" placeholder="e.g. Smart Home System"  data-i18n-placeholder="notify.e_g_smart_home_system"/>
          </div>
          <div class="notifyField">
            <label for="notifyTextInput" data-i18n="notify.text">Text</label>
            <textarea id="notifyTextInput" class="notifyInput" maxlength="500" placeholder="Notification text…" data-i18n-placeholder="notify.notification_text"></textarea>
          </div>
          <div class="notifyGrid">
            <div class="notifyField">
              <label for="notifyImageInput" data-i18n="notify.image_optional">Image (optional)</label>
              <input id="notifyImageInput" class="notifyFile" type="file" accept="image/*" />
              <input id="notifyImageUrlInput" class="notifyInput" type="url" dir="ltr" inputmode="url" autocomplete="off" spellcheck="false" placeholder="Or paste image URL…"  data-i18n-placeholder="notify.or_paste_image_url"/>
            </div>
            <div class="notifyField">
              <label for="notifyPositionSelect" data-i18n="notify.screen_location">Screen location</label>
              <select id="notifyPositionSelect" class="notifyInput">
                <option value="top-left" selected data-i18n="notify.top_left">Top left</option>
                <option value="top-right" data-i18n="notify.top_right">Top right</option>
                <option value="top-center" data-i18n="notify.top_center">Top center</option>
                <option value="bottom-left" data-i18n="notify.bottom_left">Bottom left</option>
                <option value="bottom-right" data-i18n="notify.bottom_right">Bottom right</option>
              </select>
            </div>
            <div class="notifyField">
              <label for="notifyDurationInput" data-i18n="notify.seconds">Seconds</label>
              <input id="notifyDurationInput" class="notifyInput" type="number" inputmode="decimal" min="0.8" max="30" step="0.5" value="5" />
            </div>
          </div>
          <div class="notifyActions">
            <div id="notifyHelperTxt" class="helperTxt" aria-live="polite"></div>
            <button id="notifySendBtn" class="good" title="Send notification" data-i18n="notify.send" data-i18n-title="header.send_notification">Send</button>
          </div>
        </section>
      </div>
    </div>

    <!-- Hidden by default: history modal (opened via 🕘 button) -->
    <div id="histBackdrop" class="modalBackdrop hidden" role="dialog" aria-modal="true">
      <div class="modal histModal">
        <div class="modalTop">
          <div class="modalTitle" data-i18n="header.history">History</div>
          <div class="modalBtns">
            <button id="histClearBtn" class="danger" title="Clear history" data-i18n="common.clear" data-i18n-title="history.clear_history">Clear</button>
            <button id="histCloseBtn" class="iconBtn sm" title="Close" aria-label="Close" data-i18n-title="common.close" data-i18n-aria-label="common.close">✕</button>
          </div>
        </div>
        <div id="histList" class="histList"></div>
      </div>
    </div>

    <div id="peersBackdrop" class="modalBackdrop hidden" role="dialog" aria-modal="true" aria-labelledby="peersTitle">
      <div class="modal peersModal">
        <div class="modalTop">
          <div class="pmHeadText">
            <div id="peersTitle" class="modalTitle" data-i18n="peers.title">Send to another device</div>
            <div id="peersSubtitle" class="pmSub" data-i18n="peers.nothing_queued">Nothing queued</div>
          </div>
          <div class="modalBtns">
            <button id="peersCloseBtn" class="iconBtn sm" title="Close" aria-label="Close" data-i18n-title="common.close" data-i18n-aria-label="common.close">✕</button>
          </div>
        </div>

        <div id="peersModes" class="pmModes" role="radiogroup" aria-label="How to send" data-i18n-aria-label="peers.how_to_send">
          <button type="button" class="pmMode on" data-peer-mode="send" role="radio" aria-checked="true" title="Play on the other device and stop here" data-i18n="peers.mode_send" data-i18n-title="peers.mode_send_title">Send</button>
          <button type="button" class="pmMode" data-peer-mode="copy" role="radio" aria-checked="false" title="Play on the other device and keep playing here too" data-i18n="peers.mode_copy" data-i18n-title="peers.mode_copy_title">Copy</button>
        </div>

        <div id="peersStatus" class="pmStatus" role="status" aria-live="polite"></div>

        <div id="peersListHead" class="pmGroupHead hidden" data-i18n="peers.send_to_head">Send to:</div>
        <div id="peersList" class="pmList"></div>

        <div id="peersNearbyWrap" class="pmGroup hidden">
          <div class="pmGroupHead" data-i18n="peers.found_nearby">Found nearby</div>
          <div id="peersNearby" class="pmList"></div>
          <div id="peersNearbyNote" class="pmNote"></div>
        </div>

        <section class="pmAdd">
          <button id="peersAddToggle" class="pmAddToggle" aria-expanded="false" aria-controls="peersAddForm">
            <span aria-hidden="true">＋</span><span data-i18n="peers.add_device_manually">Add device manually</span>
          </button>
          <div id="peersAddForm" class="pmAddForm hidden">
            <label class="pmField">
              <span class="pmFieldLabel" data-i18n="peers.address">Address</span>
              <input id="peerUrlInput" class="pmInput" type="url" dir="ltr" inputmode="url" autocomplete="off" spellcheck="false" placeholder="http://192.168.1.42:8787" />
            </label>
            <label class="pmField">
              <span class="pmFieldLabel"><span data-i18n="peers.name">Name</span> <small data-i18n="peers.optional">optional</small></span>
              <input id="peerNameInput" class="pmInput" type="text" autocomplete="off" placeholder="Bedroom TV" data-i18n-placeholder="peers.bedroom_tv" />
            </label>
            <label class="pmField">
              <span class="pmFieldLabel"><span data-i18n="peers.api_token">API token</span> <small data-i18n="peers.token_only_if_required">only if that device requires one</small></span>
              <input id="peerTokenInput" class="pmInput" type="password" autocomplete="off" spellcheck="false" placeholder="Leave empty for most setups" data-i18n-placeholder="peers.token_placeholder" />
            </label>
            <div class="pmAddActions">
              <button id="peerTestBtn" class="pmGhostBtn" type="button" data-i18n="settings.test_connection">Test connection</button>
              <button id="peerSaveBtn" class="good" type="button" data-i18n="peers.add_device">Add device</button>
            </div>
            <div id="peerAddHelper" class="pmHelper" role="status" aria-live="polite"></div>
          </div>
        </section>

        <section id="peersPickWrap" class="pmPickWrap hidden">
          <div class="pmPickHead">
            <span class="pmGroupHead" data-i18n="peers.what_to_send">What to send</span>
            <span id="peersPickBulk" class="pmPickBulk hidden">
              <button id="peersPickAll" class="pmLinkBtn" type="button" data-i18n="peers.pick_all">All</button>
              <button id="peersPickNone" class="pmLinkBtn" type="button" data-i18n="peers.pick_none">None</button>
            </span>
          </div>
          <div id="peersPick" class="pmPick" role="group" aria-label="Items to send" data-i18n-aria-label="peers.items_to_send"></div>
          <div id="peersPickNote" class="pmNote"></div>
        </section>
      </div>
    </div>

    <div id="langBackdrop" class="modalBackdrop hidden" role="dialog" aria-modal="true">
      <div class="modal langModal">
        <div class="modalTop">
          <div class="modalTitle" data-i18n="tracks.audio_language">Audio Language</div>
          <div class="modalBtns">
            <button id="langCloseBtn" class="iconBtn sm" title="Close" aria-label="Close" data-i18n-title="common.close" data-i18n-aria-label="common.close">✕</button>
          </div>
        </div>
        <div id="langCurrent" class="hint" data-i18n="tracks.loading_audio_tracks">Loading audio tracks…</div>
        <div id="langList" class="langList"></div>
        <div id="langMsg" class="helperTxt"></div>
      </div>
    </div>

    <div id="subLangBackdrop" class="modalBackdrop hidden" role="dialog" aria-modal="true">
      <div class="modal langModal">
        <div class="modalTop">
          <div class="modalTitle" data-i18n="tracks.subtitle_language">Subtitle Language</div>
          <div class="modalBtns">
            <button id="subLangCloseBtn" class="iconBtn sm" title="Close" aria-label="Close" data-i18n-title="common.close" data-i18n-aria-label="common.close">✕</button>
          </div>
        </div>
        <div id="subLangCurrent" class="hint" data-i18n="tracks.loading_subtitle_tracks">Loading subtitle tracks…</div>
        <div id="subLangList" class="langList"></div>
        <div id="subLangMsg" class="helperTxt"></div>
      </div>
    </div>

    <div id="aboutBackdrop" class="modalBackdrop hidden" role="dialog" aria-modal="true">
      <div class="modal">
        <div class="modalTop">
          <div class="modalTitle" data-i18n="header.about_aria">About RelayTV</div>
          <div class="modalBtns">
            <button id="aboutCloseBtn" class="iconBtn sm" title="Close" aria-label="Close" data-i18n-title="common.close" data-i18n-aria-label="common.close">✕</button>
          </div>
        </div>
        <div class="settingsBody">
          <div class="hint" data-i18n="about.relaytv_is_a_local_first">RelayTV is a local-first TV playback and automation endpoint.</div>
          <div class="aboutMeta" aria-live="polite">
            <div class="aboutMetaRow">
              <div class="aboutMetaKey" data-i18n="about.version">Version</div>
              <div id="aboutVersionValue" class="aboutMetaVal" data-i18n="common.loading">Loading…</div>
            </div>
            <div class="aboutMetaRow">
              <div class="aboutMetaKey" data-i18n="about.revision">Revision</div>
              <div id="aboutRevisionValue" class="aboutMetaVal" data-i18n="common.loading">Loading…</div>
            </div>
            <div class="aboutMetaRow">
              <div class="aboutMetaKey" data-i18n="about.updated">Updated</div>
              <div id="aboutUpdateValue" class="aboutMetaVal aboutUpdate" data-i18n="about.checking">Checking…</div>
            </div>
          </div>
          <div class="aboutLinks">
            <a id="aboutGithubLink" class="aboutLink" href="https://github.com/mcgeezy/relaytv" target="_blank" rel="noopener noreferrer">
              <span>
                <strong data-i18n="about.github_repository">GitHub Repository</strong>
                <small data-i18n="about.source_code_issues_releases_and">Source code, issues, releases, and documentation.</small>
              </span>
              <span aria-hidden="true">↗</span>
            </a>
            <a id="aboutChangelogLink" class="aboutLink" href="https://github.com/mcgeezy/relaytv/blob/main/CHANGELOG.md" target="_blank" rel="noopener noreferrer">
              <span>
                <strong data-i18n="about.changelog">Changelog</strong>
                <small data-i18n="about.release_notes_generated_from_merged">Release notes generated from merged pull requests.</small>
              </span>
              <span aria-hidden="true">↗</span>
            </a>
            <a id="aboutReleaseLink" class="aboutLink" href="https://github.com/mcgeezy/relaytv/releases" target="_blank" rel="noopener noreferrer">
              <span>
                <strong data-i18n="about.latest_release">Latest Release</strong>
                <small id="aboutReleaseLinkSub" data-i18n="about.tags_release_notes_and_container">Tags, release notes, and container image history.</small>
              </span>
              <span aria-hidden="true">↗</span>
            </a>
            <a id="aboutSupportLink" class="aboutLink aboutSupportLink" href="https://buymeacoffee.com/relaytv" target="_blank" rel="noopener noreferrer" aria-label="Support RelayTV on Buy Me a Coffee" data-i18n-aria-label="about.support_relaytv_on_buy_me">
              <img class="aboutSupportImg" src="https://img.buymeacoffee.com/button-api/?text=Buy%20me%20a%20coffee&emoji=%E2%98%95&slug=relaytv&button_colour=FFDD00&font_colour=000000&font_family=Cookie&outline_colour=000000&coffee_colour=ffffff" alt="Buy Me a Coffee"/>
            </a>
          </div>
        </div>
      </div>
    </div>

    <div class="topgrid">
      <div class="nowCol">
      <section id="nowTopCard" class="card nowCard">
        <div class="nHead">
          <span class="nHeadTitle" data-i18n="remote.now_playing">Now Playing</span>
          <span id="nowStateDot" class="nStateDot" aria-hidden="true"></span>
          <span id="nowStateTag" class="nStateTag hidden" data-i18n="remote.paused">Paused</span>
          <button id="nowSkipBtn" class="nSkipBtn hidden" title="Stop current and play next up" aria-label="Play next up" data-i18n="remote.skip" data-i18n-title="remote.stop_current_and_play_next" data-i18n-aria-label="remote.play_next_up">Skip</button>
        </div>

        <div class="nHero">
          <div id="nHeroArt" class="nHeroArt" aria-hidden="true"></div>
          <div class="nHeroFade" aria-hidden="true"></div>
          <div class="nHeroBody">
            <div id="now" class="nTitle" data-i18n="remote.ready">Ready</div>
            <div class="nMetaRow">
              <span id="picon" class="providerIcon">🎞️</span>
              <div id="nowSub" class="nChan" style="min-width:0;"></div>
              <div class="nTrackBtns">
                <button id="nowLangBtn" class="nGhostBtn hidden" title="Audio language" aria-label="Audio language" data-i18n="remote.audio" data-i18n-title="remote.audio_language" data-i18n-aria-label="remote.audio_language">Audio</button>
                <button id="nowSubLangBtn" class="nGhostBtn hidden" title="Subtitle language" aria-label="Subtitle language" data-i18n="remote.subs" data-i18n-title="remote.subtitle_language" data-i18n-aria-label="remote.subtitle_language">Subs</button>
              </div>
            </div>
          </div>
        </div>

        <div class="nIdleMsg" aria-hidden="true" data-i18n="remote.nothing_playing_share_a_link">Nothing playing — share a link or pick from the queue</div>

        <div id="nowUpNext" class="nUpNext hidden">
          <span class="nUpNextLabel" data-i18n="remote.up_next">Up next</span>
          <div class="nUpNextItem">
            <span id="upNextThumb" class="nUpNextThumb" aria-hidden="true"></span>
            <span id="upNextTitle" class="nUpNextTitle"></span>
          </div>
          <button id="upNextPlayBtn" class="nUpNextPlay" title="Play next in queue" aria-label="Play next in queue" data-i18n="remote.play" data-i18n-title="remote.play_next_in_queue" data-i18n-aria-label="remote.play_next_in_queue">Play</button>
        </div>

        <div id="progress" class="progress" dir="ltr" title="Drag to seek (or tap)" data-i18n-title="remote.drag_to_seek_or_tap">
          <div id="progFill" class="progressFill"></div>
        </div>
        <div class="nTimeRow" dir="ltr"><span id="pos" dir="ltr">--:--</span><span id="dur" dir="ltr">--:--</span></div>
      </section>

      <section id="remoteCard" class="card remoteCard">
        <div class="rGrid">
          <button id="playPauseBtn" class="rTile rBig" onclick="post('/playback/toggle')" aria-label="Play or pause" data-i18n-aria-label="remote.play_or_pause">
            <span class="rRing">
              <svg class="rGlyph rGlyphPlay" viewBox="0 0 24 24" aria-hidden="true"><path d="M8.6 5.9v12.2a.9.9 0 0 0 1.37.77l9.6-6.1a.9.9 0 0 0 0-1.52l-9.6-6.1a.9.9 0 0 0-1.37.75z" fill="currentColor"/></svg>
              <svg class="rGlyph rGlyphPause" viewBox="0 0 24 24" aria-hidden="true"><rect x="7" y="5" width="3.6" height="14" rx="1.3" fill="currentColor"/><rect x="13.4" y="5" width="3.6" height="14" rx="1.3" fill="currentColor"/></svg>
            </span>
            <span class="rLabel" data-i18n="remote.play_pause">Play/Pause</span>
          </button>
          <button class="rTile rBig" onclick="post('/next')" aria-label="Play next" data-i18n-aria-label="remote.play_next">
            <span class="rRing">
              <svg class="rGlyph" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6.6v10.8a.85.85 0 0 0 1.3.72l8.2-5.4a.85.85 0 0 0 0-1.44L7.3 5.88A.85.85 0 0 0 6 6.6z" fill="currentColor"/><rect x="16.6" y="5.6" width="2.6" height="12.8" rx="1.1" fill="currentColor"/></svg>
            </span>
            <span class="rLabel" data-i18n="common.next">Next</span>
          </button>
          <button id="muteBtn" class="rTile rWide rMute" onclick="post('/mute')" aria-label="Toggle mute" data-i18n-aria-label="remote.toggle_mute">
            <span class="rRing">
              <svg class="rGlyph" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 9.6v4.8h3.1l4.6 4V5.6l-4.6 4H4z" fill="currentColor"/><path d="M15.6 9.9l4.2 4.2m0-4.2l-4.2 4.2" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"/></svg>
            </span>
            <span class="rLabel" data-i18n="remote.mute">Mute</span>
          </button>
          <button id="closeBtn" class="rTile rWide rClose" onclick="post('/close')" aria-label="Close playback" data-i18n-aria-label="remote.close_playback">
            <span class="rRing">
              <svg class="rGlyph" viewBox="0 0 24 24" aria-hidden="true"><path d="M7.2 7.2l9.6 9.6m0-9.6l-9.6 9.6" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/></svg>
            </span>
            <span class="rLabel" data-i18n="common.close">Close</span>
          </button>
          <button class="rTile rSeek" dir="ltr" onclick="post('/seek',{sec:-10})" aria-label="Back 10 seconds" data-i18n-aria-label="remote.back_10_seconds">
            <span class="rRing rRingSeek">
              <svg class="rGlyph rGlyphSeek" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.8a8.2 8.2 0 1 1-7.5 4.9" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/><path d="M4.9 3.2v5h5" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/><text x="12" y="15.4" text-anchor="middle" font-size="8.2" font-weight="700" fill="currentColor">10</text></svg>
            </span>
            <span class="rLabel">−10s</span>
          </button>
          <button class="rTile rSeek" dir="ltr" onclick="post('/seek',{sec:+30})" aria-label="Forward 30 seconds" data-i18n-aria-label="remote.forward_30_seconds">
            <span class="rRing rRingSeek">
              <svg class="rGlyph rGlyphSeek" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.8a8.2 8.2 0 1 0 7.5 4.9" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/><path d="M19.1 3.2v5h-5" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/><text x="12" y="15.4" text-anchor="middle" font-size="8.2" font-weight="700" fill="currentColor">30</text></svg>
            </span>
            <span class="rLabel">+30s</span>
          </button>
        </div>
        <div class="remoteVolumeRow">
          <span class="rVolIcon" aria-hidden="true">
            <svg viewBox="0 0 24 24"><path d="M4 9.6v4.8h3.1l4.6 4V5.6l-4.6 4H4z" fill="currentColor"/><path d="M15.3 9.2a4.4 4.4 0 0 1 0 5.6m2.5-8a8 8 0 0 1 0 10.4" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/></svg>
          </span>
          <input id="remoteVolSlider" class="remoteVolumeSlider" type="range" min="0" max="200" step="1" value="100" aria-label="Volume"  data-i18n-aria-label="remote.volume"/>
          <div id="remoteVolValue" class="remoteVolumeValue">--%</div>
        </div>
      </section>
    </div>

      <aside class="card queueCard">
        <div class="qHead">
          <span class="qHeadTitle" data-i18n="link.queue">Queue</span>
          <span id="queueCount" class="qCount">0</span>
          <button id="queueSendBtn" class="qSendBtn hidden" title="Send queue to another device" aria-label="Send queue to another device" data-i18n-title="queue.send_queue_to_another_device" data-i18n-aria-label="queue.send_queue_to_another_device">
            <svg class="qSendGlyph" viewBox="0 0 24 24" aria-hidden="true"><path d="M3.6 7.6V6.5a1.9 1.9 0 0 1 1.9-1.9h13a1.9 1.9 0 0 1 1.9 1.9v11a1.9 1.9 0 0 1-1.9 1.9h-5.9" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/><path d="M3.6 19.4h1.1m-1.1-4a4 4 0 0 1 4 4m-4-8a8 8 0 0 1 8 8" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>
            <span data-i18n="notify.send">Send</span>
          </button>
          <button id="queueClearBtn" class="qClearBtn hidden" title="Clear queue" onclick="post('/clear')" data-i18n="common.clear" data-i18n-title="queue.clear_queue">Clear</button>
        </div>
        <ol id="queue" class="queueList"></ol>
        <div class="footerRow">
          <span data-i18n="queue.tip_share_again_while_playing">Tip: Share again while playing to enqueue</span>
        </div>
      </aside>
    </div>

    <div id="iptvShell" class="iptvShell hidden" aria-hidden="true">
      <div class="iptvShellInner">
        <header class="iptvShellHead">
          <button id="iptvBackBtn" class="iptvBack" aria-label="Back to RelayTV" data-i18n-aria-label="browse.iptv.back_to_relaytv">← <span data-i18n="common.back">Back</span></button>
          <div class="iptvIdentity"><span class="iptvMark" aria-hidden="true">▦</span><div><small data-i18n="browse.iptv.live_channels">RelayTV live channels</small><strong>IPTV</strong></div></div>
          <div id="iptvStatus" class="iptvStatus" role="status" aria-live="polite" data-i18n="common.loading">Loading…</div>
        </header>
        <section id="iptvBrowsePanel" class="iptvPanel">
          <div class="iptvSubHead"><span class="iptvSubTitle" data-i18n="browse.iptv.my_channels">My Channels</span></div>
          <div class="iptvPageHead">
            <div class="iptvSearchRow">
              <input id="iptvSearch" class="input" type="search" placeholder="Search your channels…" aria-label="Search your IPTV channels" data-i18n-placeholder="browse.iptv.search_my_channels" data-i18n-aria-label="browse.iptv.search_my_channels_aria" />
            </div>
            <button class="iptvHeadBtn" type="button" data-iptv-goto="discover"><span aria-hidden="true">＋</span> <span data-i18n="browse.iptv.discover">Discover</span></button>
          </div>
          <div id="iptvChannelGrid" class="iptvChannelSections" aria-live="polite"></div>
          <button id="iptvMoreBtn" class="iptvMore hidden" type="button" data-i18n="browse.iptv.load_more">Load more</button>
          <div class="iptvListFoot"><button class="iptvLinkBtn" type="button" data-iptv-goto="discover" data-i18n="browse.iptv.discover_more_channels">Discover more channels →</button></div>
        </section>
        <section id="iptvDiscoverPanel" class="iptvPanel hidden">
          <div class="iptvSubHead"><button class="iptvBackLink" type="button" data-iptv-back><span aria-hidden="true">‹</span> <span data-i18n="common.back">Back</span></button><span class="iptvSubTitle" data-i18n="browse.iptv.discover_channels">Discover channels</span></div>
          <div class="iptvPageHead">
            <div class="iptvSearchRow">
              <input id="iptvDiscoverSearch" class="input" type="search" placeholder="Search all channels…" aria-label="Search discoverable channels" data-i18n-placeholder="browse.iptv.search_all_channels" data-i18n-aria-label="browse.iptv.search_discover_aria" />
            </div>
            <select id="iptvDiscoverGroup" class="input" aria-label="Filter by group" data-i18n-aria-label="browse.iptv.filter_by_group"><option value="" data-i18n="browse.iptv.all_groups">All groups</option></select>
            <button class="iptvHeadBtn" type="button" data-iptv-goto="sources" data-i18n="browse.iptv.sources">Sources</button>
            <button id="iptvDiscoverRefresh" class="iptvGhostBtn" type="button" title="Refresh channels from your sources" data-i18n-title="browse.iptv.refresh_from_sources">↻ <span data-i18n="common.refresh">Refresh</span></button>
          </div>
          <div id="iptvDiscoverGrid" class="iptvChannelGrid" aria-live="polite"></div>
          <button id="iptvDiscoverMoreBtn" class="iptvMore hidden" type="button" data-i18n="browse.iptv.load_more">Load more</button>
        </section>
        <section id="iptvSourcesPanel" class="iptvPanel hidden">
          <div class="iptvSubHead"><button class="iptvBackLink" type="button" data-iptv-back><span aria-hidden="true">‹</span> <span data-i18n="common.back">Back</span></button><span class="iptvSubTitle" data-i18n="browse.iptv.sources">Sources</span></div>
          <details id="iptvAddCard" class="iptvAddCard">
            <summary><span class="iptvAddTitle"><span aria-hidden="true">＋</span> <span data-i18n="browse.iptv.add_playlist">Add playlist</span></span><span class="iptvAddHint" data-i18n="browse.iptv.add_playlist_hint">M3U URL or pasted list</span></summary>
            <div class="iptvAddBody">
              <div class="iptvFormGrid">
                <input id="iptvSourceName" class="input" maxlength="120" placeholder="Source name" data-i18n-placeholder="browse.iptv.source_name" />
                <input id="iptvSourceUrl" class="input" type="url" dir="ltr" placeholder="https://example.com/channels.m3u" />
              </div>
              <details><summary data-i18n="browse.iptv.or_paste_m3u">Or paste an M3U playlist</summary><textarea id="iptvSourceContent" class="input" rows="5" placeholder="#EXTM3U…"></textarea></details>
              <div class="iptvFormActions"><button id="iptvAddSourceBtn" class="good" type="button" data-i18n="browse.iptv.add_and_refresh">Add and refresh</button><span id="iptvSourceMsg" aria-live="polite"></span></div>
            </div>
          </details>
          <div class="iptvSourcesSection">
            <div class="iptvSectionHead"><h2 data-i18n="browse.iptv.your_sources">Your sources</h2><button id="iptvRemoveUnavailableBtn" class="iptvGhostBtn danger" type="button" data-i18n="browse.iptv.remove_unavailable">Remove unavailable</button></div>
            <div id="iptvSourceList" class="iptvSourceList"></div>
          </div>
          <div class="iptvSourcesSection">
            <div class="iptvSectionHead"><h2 data-i18n="browse.iptv.free_provider_directory">Free provider directory</h2><input id="iptvDirectorySearch" class="input" type="search" placeholder="Search country, language, or category…" aria-label="Search provider directory" data-i18n-placeholder="browse.iptv.search_directory_placeholder" data-i18n-aria-label="browse.iptv.search_directory_aria" /></div>
            <p class="iptvSectionNote" data-i18n="browse.iptv.directory_note">Nothing is fetched until you choose Add. Availability and regional restrictions vary.</p>
            <div id="iptvDirectoryGrid" class="iptvDirectoryGrid"></div>
          </div>
        </section>
      </div>
    </div>

    <div id="jellyfinShell" class="jfShell jfModern hidden" aria-hidden="true">
      <div class="jfShellInner">
        <header class="jfShellHead">
          <button id="jfShellBackBtn" class="jfShellBack" aria-label="Back to RelayTV" data-i18n-aria-label="browse.jellyfin.back_to_relaytv"><span aria-hidden="true">←</span><span data-i18n="common.back">Back</span></button>
          <div class="jfShellIdentity">
            <span class="jfShellMark" aria-hidden="true">▶</span>
            <div>
              <div class="jfShellEyebrow" data-i18n="browse.jellyfin.relaytv_library">RelayTV library</div>
              <div class="jfShellTitle"><span class="jfBrand">Jellyfin</span></div>
            </div>
          </div>
          <div class="jfShellRight">
            <button id="jfSwitchToPlexBtn" class="browseProviderSwitch hidden" type="button" title="Switch to Plex library" data-i18n-title="browse.jellyfin.switch_to_plex">Plex ⇄</button>
            <div id="jfConnection" class="jfConnection hidden" role="status" aria-live="polite">
              <span class="jfConnectionDot" aria-hidden="true"></span>
              <span id="jfConnectionLabel" data-i18n="browse.jellyfin.checking">Checking…</span>
            </div>
          </div>
        </header>
        <div class="jfWorkspace">
          <nav class="jfTabs" role="tablist" aria-label="Jellyfin sections" data-i18n-aria-label="browse.jellyfin.sections_aria">
            <button class="jfTabBtn active" id="jfTabDashboardBtn" data-jf-tab="dashboard" role="tab" aria-selected="true" aria-controls="jellyfinCard" tabindex="0"><span class="jfTabIcon" aria-hidden="true">⌂</span><span data-i18n="browse.jellyfin.tab_home">Home</span></button>
            <button class="jfTabBtn" id="jfTabMoviesBtn" data-jf-tab="movies" role="tab" aria-selected="false" aria-controls="jellyfinCard" tabindex="-1"><span class="jfTabIcon" aria-hidden="true">▰</span><span data-i18n="browse.jellyfin.tab_movies">Movies</span></button>
            <button class="jfTabBtn" id="jfTabTvBtn" data-jf-tab="tv" role="tab" aria-selected="false" aria-controls="jellyfinCard" tabindex="-1"><span class="jfTabIcon" aria-hidden="true">▣</span><span data-i18n="browse.jellyfin.tab_tv">TV</span></button>
          </nav>
          <section id="jellyfinCard" class="card jellyfinCard" role="tabpanel">
            <div class="jfCardHead">
              <span class="jfCardHeadLabel" id="jfCardHeadLabel">JELLYFIN</span>
              <div class="jfCardSearchWrap">
                <span class="jfSearchIcon" aria-hidden="true">⌕</span>
                <input id="jfSearchInput" class="input jfCardSearch" placeholder="Search Jellyfin titles…" aria-label="Search Jellyfin" data-i18n-placeholder="browse.jellyfin.search_jellyfin_titles" data-i18n-aria-label="browse.jellyfin.search_jellyfin_aria" />
              </div>
              <select id="jfSortSelect" class="jfSort hiddenCtl" aria-label="Sort catalog" data-i18n-aria-label="browse.jellyfin.sort_catalog"></select>
            </div>
            <div class="jfTop">
              <span id="jfStatus" class="jfStatus" role="status" aria-live="polite" data-i18n="common.loading">Loading…</span>
              <div class="jfHint" data-i18n="browse.jellyfin.keyboard_hint">Arrows navigate • 1/2/3 switch tabs • Enter opens detail • P/N/L/R trigger Play/Next/Last/Resume</div>
              <div id="jfActionStatus" class="jfActionStatus" aria-live="polite"></div>
            </div>
            <div id="jfGrid" class="jfGrid">
              <div class="jfRowsPad">
                <div id="jfRows" class="jfRows"></div>
              </div>
              <div id="jfDetailBackdrop" class="jfDetailBackdrop" aria-hidden="true"></div>
              <aside id="jfDetail" class="jfDetail muted" role="dialog" aria-modal="true" aria-hidden="true" aria-labelledby="jfDetailTitle" data-i18n="browse.jellyfin.select_item_placeholder">Select an item to view details.</aside>
              <div id="jfAlphaIndicator" class="jfAlphaIndicator" aria-hidden="true">A</div>
            </div>
          </section>
        </div>
      </div>
    </div>

    <div id="seerrShell" class="seerrShell hidden" aria-hidden="true">
      <div class="seerrShellInner">
        <header class="seerrShellHead">
          <button id="seerrBackBtn" class="seerrBack" aria-label="Back to RelayTV" data-i18n-aria-label="browse.seerr.back_to_relaytv"><span aria-hidden="true">←</span><span data-i18n="common.back">Back</span></button>
          <div class="seerrIdentity"><span class="seerrMark" aria-hidden="true">✦</span><div><small data-i18n="browse.seerr.discover_and_request">Discover and request</small><strong id="seerrTitle">Seerr</strong></div></div>
          <button id="seerrConnection" class="seerrConnection hidden" type="button" aria-live="polite"></button>
        </header>
        <div class="seerrWorkspace">
          <nav class="seerrTabs" role="tablist" aria-label="Seerr sections" data-i18n-aria-label="browse.seerr.sections_aria">
            <button class="seerrTab active" data-seerr-section="trending" role="tab" aria-selected="true" data-i18n="browse.seerr.tab_discover">Discover</button>
            <button class="seerrTab" data-seerr-section="movies" role="tab" aria-selected="false" data-i18n="browse.seerr.tab_movies">Movies</button>
            <button class="seerrTab" data-seerr-section="tv" role="tab" aria-selected="false" data-i18n="browse.seerr.tab_series">Series</button>
            <button class="seerrTab" data-seerr-section="requests" role="tab" aria-selected="false" data-i18n="browse.seerr.tab_requests">Requests</button>
          </nav>
          <section class="seerrPanel" role="tabpanel">
            <div class="seerrTools">
              <label class="seerrSearchWrap"><span aria-hidden="true">⌕</span><input id="seerrSearchInput" class="input" type="search" maxlength="200" placeholder="Search movies and series…" aria-label="Search Seerr" data-i18n-placeholder="browse.seerr.search_placeholder" data-i18n-aria-label="browse.seerr.search_aria" /></label>
              <select id="seerrRequestFilter" class="input hidden" aria-label="Filter requests" data-i18n-aria-label="browse.seerr.filter_requests">
                <option value="all" data-i18n="browse.seerr.filter_all">All requests</option><option value="pending" data-i18n="browse.seerr.status_pending">Pending</option><option value="processing" data-i18n="browse.seerr.status_processing">Processing</option><option value="available" data-i18n="browse.seerr.status_available">Available</option><option value="failed" data-i18n="browse.seerr.status_failed">Failed</option>
              </select>
            </div>
            <div id="seerrBrowseStatus" class="seerrBrowseStatus" role="status" aria-live="polite"></div>
            <div id="seerrGrid" class="seerrGrid"></div>
            <button id="seerrMoreBtn" class="seerrMore hidden" type="button" data-i18n="browse.seerr.load_more">Load more</button>
          </section>
        </div>
        <div id="seerrDetailBackdrop" class="seerrDetailBackdrop hidden" aria-hidden="true"></div>
        <aside id="seerrDetail" class="seerrDetail hidden" role="dialog" aria-modal="true" aria-hidden="true" aria-labelledby="seerrDetailTitle"></aside>
        <div id="seerrConnectBackdrop" class="seerrConnectBackdrop hidden" aria-hidden="true">
          <section id="seerrConnectDialog" class="seerrConnectDialog" role="dialog" aria-modal="true" aria-labelledby="seerrConnectTitle">
            <button id="seerrConnectClose" class="seerrDetailClose" type="button" aria-label="Close Quick Connect" data-i18n-aria-label="browse.seerr.close_quick_connect">✕</button>
            <h2 id="seerrConnectTitle" data-i18n="browse.seerr.connect_title">Connect your Seerr account</h2>
            <p data-i18n="browse.seerr.quick_connect_instructions">Open Jellyfin’s Quick Connect screen and enter this code:</p>
            <div id="seerrConnectCode" class="seerrConnectCode" aria-live="polite">······</div>
            <div id="seerrConnectStatus" class="seerrRequestResult" role="status" aria-live="polite"></div>
            <button id="seerrConnectRetry" class="seerrRequestBtn hidden" type="button" data-i18n="browse.seerr.start_again">Start again</button>
          </section>
        </div>
      </div>
    </div>

    <div id="plexShell" class="plexShell hidden" aria-hidden="true">
      <div class="plexShellInner">
        <header class="plexShellHead">
          <button id="plexBackBtn" class="plexBack" aria-label="Back to RelayTV" data-i18n-aria-label="browse.plex.back_to_relaytv"><span aria-hidden="true">←</span><span data-i18n="common.back">Back</span></button>
          <div class="plexIdentity"><span class="plexMark" aria-hidden="true">›</span><div><small data-i18n="browse.plex.personal_media">Personal media</small><strong>Plex</strong></div></div>
          <div id="plexConnection" class="plexConnection" role="status" aria-live="polite" data-i18n="browse.plex.checking">Checking…</div>
        </header>
        <main class="plexWorkspace">
          <div class="plexToolbar">
            <nav class="plexTabs" role="tablist" aria-label="Plex sections" data-i18n-aria-label="browse.plex.sections_aria">
              <button class="plexTab active" data-plex-view="home" role="tab" aria-selected="true" data-i18n="browse.plex.tab_home">Home</button>
              <button class="plexTab" data-plex-view="libraries" role="tab" aria-selected="false" data-i18n="browse.plex.tab_libraries">Libraries</button>
              <button id="plexSwitchToJfBtn" class="browseProviderSwitch hidden" type="button" title="Switch library" data-i18n-title="browse.plex.switch_library"><span class="jfBrand">Jellyfin</span> ⇄</button>
            </nav>
            <label class="plexSearch"><span aria-hidden="true">⌕</span><input id="plexSearchInput" type="search" maxlength="200" placeholder="Search your Plex library…" aria-label="Search Plex" data-i18n-placeholder="browse.plex.search_placeholder" data-i18n-aria-label="browse.plex.search_aria" /></label>
          </div>
          <div id="plexBrowseStatus" class="plexBrowseStatus" role="status" aria-live="polite"></div>
          <div id="plexContent" class="plexContent"></div>
          <button id="plexMoreBtn" class="plexMore hidden" type="button" data-i18n="browse.plex.load_more">Load more</button>
        </main>
        <div id="plexDetailBackdrop" class="plexDetailBackdrop hidden" aria-hidden="true"></div>
        <aside id="plexDetail" class="plexDetail hidden" role="dialog" aria-modal="true" aria-hidden="true" aria-labelledby="plexDetailTitle"></aside>
      </div>
    </div>

    <!-- Settings modal -->
    <div id="settingsBackdrop" class="modalBackdrop hidden" role="dialog" aria-modal="true" aria-labelledby="settingsModalTitle">
      <div class="modal settingsModal">
        <div class="settingsStickyHead">
          <div class="modalTop">
            <div id="settingsModalTitle" class="modalTitle" data-i18n="header.settings">Settings</div>
            <div class="modalBtns">
              <button id="settingsCloseBtn" class="iconBtn sm" title="Close" aria-label="Close" data-i18n-title="common.close" data-i18n-aria-label="common.close">✕</button>
            </div>
          </div>

          <nav id="settingsTabs" class="settingsTabs" role="tablist" aria-label="Settings categories" data-i18n-aria-label="settings.settings_categories">
            <button type="button" class="settingsTabBtn active" data-settings-tab="device" role="tab" aria-selected="true" data-i18n="settings.device_tv">Device &amp; TV</button>
            <button type="button" class="settingsTabBtn" data-settings-tab="media" role="tab" aria-selected="false" data-i18n="settings.servers">Servers</button>
            <button type="button" class="settingsTabBtn" data-settings-tab="sources" role="tab" aria-selected="false" data-i18n="settings.sources">Sources</button>
            <button type="button" class="settingsTabBtn" data-settings-tab="all" role="tab" aria-selected="false" data-i18n="settings.all">All</button>
          </nav>
        </div>

        <details class="settingsGroup" id="setPlaybackGroup" data-settings-cat="device" open>
          <summary><span class="summaryTitle" data-i18n="settings.playback_device">Playback &amp; Device</span></summary>
          <div class="settingsBody">
            <div class="fieldRow">
              <label class="fieldLbl" for="setDeviceName" data-i18n="settings.device_name">Device name</label>
              <input id="setDeviceName" class="input" placeholder="RelayTV Living Room" maxlength="80"  data-i18n-placeholder="settings.relaytv_living_room"/>
              <div class="hint" data-i18n="settings.used_for_ui_branding_and">Used for UI branding and Jellyfin client/session identity.</div>
            </div>

            <div class="fieldRow">
              <label class="fieldLbl" for="setAudioDev" data-i18n="settings.audio_device">Audio device</label>
              <select id="setAudioDev" class="input"></select>
              <div class="hint" data-i18n="settings.auto_picks_the_hdmi_alsa">Auto picks the HDMI ALSA device that best matches the active connector.</div>
            </div>

            <div class="fieldGrid2">
              <div class="fieldRow">
                <label class="fieldLbl" for="setQuality" data-i18n="settings.quality_cap">Quality cap</label>
                <select id="setQuality" class="input">
                  <option value="" data-i18n="common.auto">Auto</option>
                  <option value="1080">≤1080p</option>
                  <option value="720">≤720p</option>
                  <option value="480">≤480p</option>
                  <option value="360">≤360p</option>
                  <option value="worst" data-i18n="settings.worst">Worst</option>
                </select>
                <div class="hint" data-i18n="settings.capped_modes_prefer_non_av1">Capped modes prefer non-AV1 formats with safe fallback.</div>
              </div>

              <div class="fieldRow">
                <label class="fieldLbl" for="setSubs" data-i18n="remote.subtitles">Subtitles</label>
                <select id="setSubs" class="input">
                  <option value="" data-i18n="common.off">Off</option>
                  <option value="en" data-i18n="settings.english">English</option>
                </select>
                <div class="hint" data-i18n="settings.default_subtitle_preference_for_direct">Default subtitle preference for direct streams.</div>
              </div>
            </div>

            <div class="fieldGrid2">
              <div class="fieldRow">
                <label class="fieldLbl" for="setUiLocale" data-i18n="settings.remote_language">Remote language (this browser)</label>
                <select id="setUiLocale" class="input"><option value="auto" data-i18n="settings.remote_language_auto">Auto (browser)</option></select>
                <div class="hint" data-i18n="settings.remote_language_hint">Changes only this phone or browser without affecting the TV.</div>
              </div>
              <div class="fieldRow">
                <label class="fieldLbl" for="setDeviceLocale" data-i18n="settings.tv_language">TV display language</label>
                <select id="setDeviceLocale" class="input"><option value="auto" data-i18n="settings.tv_language_auto">Auto (English)</option></select>
                <div class="hint" data-i18n="settings.tv_language_hint">Applies to the TV idle dashboard, weather, and on-screen notifications. CJK scripts require fonts in /data/fonts or RELAYTV_INSTALL_CJK_FONTS=1.</div>
              </div>
            </div>

            <div class="fieldRow">
              <label class="fieldLbl" for="setClockFormat" data-i18n="settings.tv_clock_format">TV clock format</label>
              <select id="setClockFormat" class="input">
                <option value="auto" data-i18n="settings.tv_clock_format_auto">Auto</option>
                <option value="12h" data-i18n="settings.tv_clock_format_12h">12-hour</option>
                <option value="24h" data-i18n="settings.tv_clock_format_24h">24-hour</option>
              </select>
            </div>
          </div>
        </details>

        <details class="settingsGroup" id="setTvControlGroup" data-settings-cat="device">
          <summary><span class="summaryTitle" data-i18n="settings.tv_control">TV Control</span> <span id="setCecStatus" class="sectionStatus unknown" data-i18n="common.unknown">Unknown</span></summary>
          <div class="settingsBody">
            <div id="setCecAvailabilityHint" class="hint" data-i18n="settings.checking_hdmi_cec_adapter_availability">Checking HDMI-CEC adapter availability.</div>
            <div class="toggleRow">
              <div class="toggleCopy">
                <div class="toggleTitle" data-i18n="settings.enable_hdmi_cec">Enable HDMI-CEC</div>
                <div class="toggleHint" data-i18n="settings.allow_relaytv_to_send_tv">Allow RelayTV to send TV power, input, and source commands through the host CEC adapter.</div>
              </div>
              <label class="toggleSwitch" for="setCecEnabled" title="Enable HDMI-CEC" data-i18n-title="settings.enable_hdmi_cec">
                <input type="checkbox" id="setCecEnabled" />
                <span class="toggleTrack" aria-hidden="true"></span>
              </label>
            </div>
            <div class="toggleRow">
              <div class="toggleCopy">
                <div class="toggleTitle" data-i18n="settings.switch_to_this_hdmi_input">Switch to this HDMI input on playback</div>
                <div class="toggleHint" data-i18n="settings.when_playback_starts_from_a">When playback starts from a share or play request, announce RelayTV as the active source.</div>
              </div>
              <label class="toggleSwitch" for="setTvTakeoverEnabled" title="Switch to this HDMI input on playback" data-i18n-title="settings.switch_to_this_hdmi_input">
                <input type="checkbox" id="setTvTakeoverEnabled" />
                <span class="toggleTrack" aria-hidden="true"></span>
              </label>
            </div>
            <div class="toggleRow">
              <div class="toggleCopy">
                <div class="toggleTitle" data-i18n="settings.pause_when_tv_leaves_this">Pause when TV leaves this input</div>
                <div class="toggleHint" data-i18n="settings.pause_playback_if_cec_reports">Pause playback if CEC reports a different active HDMI source.</div>
              </div>
              <label class="toggleSwitch" for="setTvPauseOnInputChange" title="Pause when TV leaves this input" data-i18n-title="settings.pause_when_tv_leaves_this">
                <input type="checkbox" id="setTvPauseOnInputChange" />
                <span class="toggleTrack" aria-hidden="true"></span>
              </label>
            </div>
            <div class="toggleRow">
              <div class="toggleCopy">
                <div class="toggleTitle" data-i18n="settings.resume_when_tv_returns">Resume when TV returns</div>
                <div class="toggleHint" data-i18n="settings.resume_playback_when_cec_reports">Resume playback when CEC reports this RelayTV input as active again.</div>
              </div>
              <label class="toggleSwitch" for="setTvAutoResumeOnReturn" title="Resume when TV returns" data-i18n-title="settings.resume_when_tv_returns">
                <input type="checkbox" id="setTvAutoResumeOnReturn" />
                <span class="toggleTrack" aria-hidden="true"></span>
              </label>
            </div>
          </div>
        </details>

        <details class="settingsGroup" id="setIdleGroup" data-settings-cat="device">
          <summary><span class="summaryTitle" data-i18n="settings.idle_dashboard_weather">Idle Dashboard &amp; Weather</span></summary>
          <div class="settingsBody">
            <div class="toggleRow">
              <div class="toggleCopy">
                <div class="toggleTitle" data-i18n="settings.show_idle_dashboard_between_plays">Show idle dashboard between plays</div>
                <div class="toggleHint" data-i18n="settings.turn_off_to_return_to">Turn off to return to the desktop while RelayTV stays ready for the next play.</div>
              </div>
              <label class="toggleSwitch" for="setIdleDashboardEnabled" title="Show idle dashboard between plays" data-i18n-title="settings.show_idle_dashboard_between_plays">
                <input type="checkbox" id="setIdleDashboardEnabled" />
                <span class="toggleTrack" aria-hidden="true"></span>
              </label>
            </div>
            <div class="toggleRow">
              <div class="toggleCopy">
                <div class="toggleTitle" data-i18n="settings.show_toast_notifications_while_idle">Show toast notifications while idle</div>
                <div class="toggleHint" data-i18n="settings.keep_a_lightweight_notification_surface">Keep a lightweight notification surface available when nothing is playing.</div>
              </div>
              <label class="toggleSwitch" for="setIdleNotificationsEnabled" title="Show toast notifications while idle" data-i18n-title="settings.show_toast_notifications_while_idle">
                <input type="checkbox" id="setIdleNotificationsEnabled" />
                <span class="toggleTrack" aria-hidden="true"></span>
              </label>
            </div>

            <div class="settingsSubSection">
              <div class="settingsSubHead" data-i18n="settings.qr_code_in_idle">QR Code in Idle</div>
              <div class="toggleRow">
                <div class="toggleCopy">
                  <div class="toggleTitle" data-i18n="settings.show_connect_qr_in_idle">Show connect QR in idle</div>
                  <div class="toggleHint" data-i18n="settings.display_a_scannable_code_for">Display a scannable code for the current RelayTV remote URL, with logo center.</div>
                </div>
                <label class="toggleSwitch" for="setIdleQrEnabled" title="Show connect QR in idle" data-i18n-title="settings.show_connect_qr_in_idle">
                  <input type="checkbox" id="setIdleQrEnabled" />
                  <span class="toggleTrack" aria-hidden="true"></span>
                </label>
              </div>
              <div class="fieldRow">
                <label class="fieldLbl" for="setIdleQrSize"><span data-i18n="settings.qr_size">QR size</span> <span id="setIdleQrSizeVal">168px</span></label>
                <input id="setIdleQrSize" class="input" type="range" min="96" max="280" step="4" value="168" />
                <div class="hint" data-i18n="settings.adjusts_idle_qr_size_for">Adjusts idle QR size for screen distance and room layout.</div>
              </div>
            </div>

            <div class="settingsSubSection">
              <div class="settingsSubHead" data-i18n="settings.weather">Weather</div>
              <div class="hint" data-i18n="settings.powered_by_open_meteo_choose">Powered by Open-Meteo. Choose your city and card layout for the idle screen.</div>
              <div id="setIdlePanels"></div>
              <div class="fieldRow">
                <label class="fieldLbl" for="setWeatherDays" data-i18n="settings.forecast_range">Forecast range</label>
                <select id="setWeatherDays" class="input">
                  <option value="1" data-i18n="settings.1_day">1 day</option>
                  <option value="3" data-i18n="settings.3_days">3 days</option>
                  <option value="7" data-i18n="settings.7_days">7 days</option>
                </select>
              </div>
              <div class="fieldRow">
                <label class="fieldLbl" for="setWeatherCity" data-i18n="settings.weather_location">Weather location</label>
                <div class="weatherLocStack">
                  <div class="weatherLocRow">
                    <input id="setWeatherCity" class="input" placeholder="City or postal code (e.g. Seattle, WA)" autocomplete="off"  data-i18n-placeholder="settings.city_or_postal_code_e"/>
                    <button type="button" id="setWeatherFindBtn" class="btn" data-i18n="settings.find_city">Find city</button>
                  </div>
                  <div id="setWeatherLocationMeta" class="weatherLocMeta"></div>
                </div>
              </div>
            </div>
          </div>
        </details>

        <details class="settingsGroup hidden" id="setBrowseServersGroup" data-settings-cat="media" open>
          <summary><span class="summaryTitle" data-i18n="settings.unified_browse_servers">Unified Browse Servers</span> <span id="setBrowseStatus" class="sectionStatus unknown" data-i18n="settings.0_connected">0 connected</span></summary>
          <div class="settingsBody">
            <div class="hint" data-i18n="settings.combine_multiple_jellyfin_emby_and">Combine multiple Jellyfin, Emby, and Plex servers into a single unified Browse library. Duplicate movies and shows are deduplicated automatically across servers.</div>
            <div class="inlineApplyRow">
              <button type="button" id="setBrowseProbeBtn" class="btn electricBlue" data-i18n="settings.probe_servers">Probe servers</button>
              <button type="button" id="setBrowseAddServerBtn" class="btn" data-i18n="settings.add_server">+ Add server</button>
              <div id="setBrowseActionMsg" class="inlineApplyMsg" aria-live="polite"></div>
            </div>
            <div id="setBrowseServerList" class="browseServerList"></div>
            <div id="setBrowseServerForm" class="browseServerForm hidden">
              <h3 id="setBrowseFormTitle" data-i18n="settings.add_media_server">Add media server</h3>
              <input type="hidden" id="setBrowseFormId" value="" />
              <div class="fieldGrid2">
                <div class="fieldRow">
                  <label class="fieldLbl" for="setBrowseFormType" data-i18n="settings.server_type">Server type</label>
                  <select id="setBrowseFormType" class="input">
                    <option value="jellyfin" data-i18n="settings.jellyfin">Jellyfin</option>
                    <option value="emby" data-i18n="settings.emby">Emby</option>
                    <option value="plex" data-i18n="settings.plex">Plex</option>
                  </select>
                </div>
                <div class="fieldRow">
                  <label class="fieldLbl" for="setBrowseFormName" data-i18n="settings.display_name">Display name</label>
                  <input id="setBrowseFormName" class="input" placeholder="e.g. NAS Jellyfin" maxlength="80"  data-i18n-placeholder="settings.e_g_nas_jellyfin"/>
                </div>
              </div>
              <div class="fieldRow">
                <label class="fieldLbl" for="setBrowseFormUrl" data-i18n="settings.server_url">Server URL</label>
                <input id="setBrowseFormUrl" class="input" type="url" dir="ltr" placeholder="http://10.0.55.2:8096" />
              </div>
              <div id="setBrowseFormJfFields">
                <div class="fieldGrid2">
                  <div class="fieldRow">
                    <label class="fieldLbl" for="setBrowseFormUsername" data-i18n="settings.username_optional_if_api_key">Username (optional if API key set)</label>
                    <input id="setBrowseFormUsername" class="input" placeholder="username"  data-i18n-placeholder="settings.username"/>
                  </div>
                  <div class="fieldRow">
                    <label class="fieldLbl" for="setBrowseFormPassword" data-i18n="settings.password">Password</label>
                    <input id="setBrowseFormPassword" class="input" type="password" autocomplete="new-password" placeholder="(leave blank to keep)"  data-i18n-placeholder="settings.leave_blank_to_keep"/>
                  </div>
                </div>
                <div class="fieldGrid2">
                  <div class="fieldRow">
                    <label class="fieldLbl" for="setBrowseFormApiKey" data-i18n="settings.api_key_optional">API key (optional)</label>
                    <input id="setBrowseFormApiKey" class="input" type="password" autocomplete="new-password" placeholder="(leave blank to keep)"  data-i18n-placeholder="settings.leave_blank_to_keep"/>
                  </div>
                  <div class="fieldRow">
                    <label class="fieldLbl" for="setBrowseFormUserId" data-i18n="settings.user_id_optional">User ID (optional)</label>
                    <input id="setBrowseFormUserId" class="input" placeholder="UUID (optional)"  data-i18n-placeholder="settings.uuid_optional"/>
                  </div>
                </div>
              </div>
              <div id="setBrowseFormPlexFields" class="hidden">
                <div class="fieldRow">
                  <label class="fieldLbl" for="setBrowseFormToken" data-i18n="settings.x_plex_token_optional_if">X-Plex-Token (optional if account linked)</label>
                  <input id="setBrowseFormToken" class="input" type="password" autocomplete="new-password" placeholder="(uses linked Plex account token if blank)"  data-i18n-placeholder="settings.uses_linked_plex_account_token"/>
                </div>
              </div>
              <div class="inlineApplyRow">
                <button type="button" id="setBrowseFormSaveBtn" class="btn primary electricBlue" data-i18n="settings.save_server">Save server</button>
                <button type="button" id="setBrowseFormCancelBtn" class="btn" data-i18n="common.cancel">Cancel</button>
              </div>
            </div>
          </div>
        </details>

        <details class="settingsGroup hidden" id="setJfGroup" data-settings-cat="media">
          <summary><span class="summaryTitle"><span class="jfBrand">Jellyfin / Emby</span> <span data-i18n="settings.integration_heading">Integration</span></span> <span id="setJfStatus" class="sectionStatus unknown" data-i18n="common.disabled">Disabled</span></summary>
          <div class="settingsBody">
            <div class="toggleRow">
              <div class="toggleCopy">
                <div class="toggleTitle"><span data-i18n="settings.enable_prefix">Enable</span> <span class="jfBrand">Jellyfin / Emby</span> <span data-i18n="settings.integration_lower">integration</span></div>
                <div class="toggleHint"><span data-i18n="settings.jf_toggle_hint_prefix">Show</span> <span class="jfBrand">Jellyfin / Emby</span> <span data-i18n="settings.jf_toggle_hint_suffix">browsing and playback controls when server settings are configured.</span></div>
              </div>
              <label class="toggleSwitch" for="setJfEnabled" title="Enable media server integration" data-i18n-title="settings.enable_media_server_integration">
                <input type="checkbox" id="setJfEnabled" />
                <span class="toggleTrack" aria-hidden="true"></span>
              </label>
            </div>

            <div class="fieldRow">
              <label class="fieldLbl" for="setJfServerUrl"><span class="jfBrand">Jellyfin / Emby</span> <span data-i18n="settings.server_suffix">server</span></label>
              <input id="setJfServerUrl" class="input" dir="ltr" placeholder="http://10.0.55.2:8096" />
              <div class="hint"><span data-i18n="settings.jf_server_url_hint_prefix">Use your local Jellyfin or Emby base URL, for example</span> <code>http://10.0.55.2:8096</code>. <span data-i18n="settings.jf_server_url_hint_suffix">The server type is detected automatically.</span></div>
            </div>

            <div id="setJfUserAuthFields" class="settingsSubSection" role="group" aria-labelledby="setJfClientHeading">
              <h3 id="setJfClientHeading" class="settingsSubHead" data-i18n="settings.client_login">Client login</h3>
              <div class="hint" data-i18n="settings.sign_in_for_relaytv_s">Sign in for RelayTV’s media browser, personal library, and resume points. Works alongside the shared cast target below.</div>
              <div class="hint statusBanner" id="setJfClientStatus" role="status"></div>
              <div class="fieldGrid2">
                <div class="fieldRow">
                  <label class="fieldLbl" for="setJfUsername" data-i18n="settings.username_2">Username</label>
                  <input id="setJfUsername" class="input" placeholder="server username"  data-i18n-placeholder="settings.server_username"/>
                </div>
                <div class="fieldRow">
                  <label class="fieldLbl" for="setJfPassword" data-i18n="settings.password">Password</label>
                  <input id="setJfPassword" class="input" type="password" autocomplete="new-password" placeholder="(leave blank to keep existing)"  data-i18n-placeholder="settings.leave_blank_to_keep_existing"/>
                </div>
              </div>
              <div class="secretFooterRow">
                <div class="hint secretState" id="setJfPasswordState"></div>
                <label class="secretClearToggle" for="setJfClearPassword" title="Clear stored password" data-i18n-title="settings.clear_stored_password">
                  <span data-i18n="settings.clear_stored_password">Clear stored password</span>
                  <span class="toggleSwitch sm">
                    <input type="checkbox" id="setJfClearPassword" />
                    <span class="toggleTrack" aria-hidden="true"></span>
                  </span>
                </label>
              </div>
              <div class="fieldRow">
                <label class="fieldLbl" for="setJfUserId" data-i18n="settings.preferred_user_id_optional">Preferred user ID (optional)</label>
                <input id="setJfUserId" class="input" placeholder="Server user Id (UUID)"  data-i18n-placeholder="settings.server_user_id_uuid"/>
                <div class="hint" data-i18n="settings.leave_blank_to_use_the">Leave blank to use the signed-in account. For API-key-only browsing, enter a server user ID.</div>
                <div class="hint" id="setJfUserIdState" role="status"></div>
              </div>
            </div>

            <div id="setJfSharedAuthFields" class="settingsSubSection" role="group" aria-labelledby="setJfCastHeading">
              <h3 id="setJfCastHeading" class="settingsSubHead" data-i18n="settings.shared_cast_target">Shared cast target</h3>
              <div class="toggleRow">
                <div class="toggleCopy">
                  <div class="toggleTitle" data-i18n="settings.share_this_cast_target_using">Share this cast target using an API key</div>
                  <div class="toggleHint" data-i18n="settings.let_permitted_jellyfin_users_cast">Let permitted Jellyfin users cast to this TV independently of the client login.</div>
                </div>
                <label class="toggleSwitch" for="setJfSharedCastEnabled" title="Enable shared cast target" data-i18n-title="settings.enable_shared_cast_target">
                  <input type="checkbox" id="setJfSharedCastEnabled" />
                  <span class="toggleTrack" aria-hidden="true"></span>
                </label>
              </div>
              <div class="hint" id="setJfAuthModeHint"></div>
              <div class="hint statusBanner" id="setJfCastStatus" role="status"></div>
              <div class="fieldRow">
                <label class="fieldLbl" for="setJfApiKey" data-i18n="settings.server_api_key">Server API key</label>
                <input id="setJfApiKey" class="input" type="password" autocomplete="new-password" placeholder="(leave blank to keep existing)"  data-i18n-placeholder="settings.leave_blank_to_keep_existing"/>
                <div class="hint" data-i18n="settings.create_a_key_in_jellyfin">Create a key in Jellyfin Dashboard → Advanced → API Keys. API keys are administrator-level secrets.</div>
                <div class="secretFooterRow">
                  <div class="hint secretState" id="setJfApiKeyState"></div>
                  <label class="secretClearToggle" for="setJfClearApiKey" title="Clear stored Jellyfin API key" data-i18n-title="settings.clear_stored_jellyfin_api_key">
                    <span data-i18n="settings.clear_stored_api_key">Clear stored API key</span>
                    <span class="toggleSwitch sm">
                      <input type="checkbox" id="setJfClearApiKey" />
                      <span class="toggleTrack" aria-hidden="true"></span>
                    </span>
                  </label>
                </div>
              </div>
            </div>

            <div class="fieldGrid2">
              <div class="fieldRow">
                <label class="fieldLbl" for="setJfAudioLang" data-i18n="settings.preferred_audio_language">Preferred audio language</label>
                <input id="setJfAudioLang" class="input" placeholder="e.g. en, pt-BR"  data-i18n-placeholder="settings.e_g_en_pt_br"/>
                <div class="hint" data-i18n="settings.used_when_selecting_server_audio">Used when selecting server audio tracks.</div>
              </div>
              <div class="fieldRow">
                <label class="fieldLbl" for="setJfSubLang" data-i18n="settings.preferred_subtitle_language">Preferred subtitle language</label>
                <input id="setJfSubLang" class="input" placeholder="e.g. en, pt-BR, or off"  data-i18n-placeholder="settings.e_g_en_pt_br_2"/>
                <div class="hint"><span data-i18n="settings.jf_sub_off_hint_prefix">Set</span> <code>off</code> <span data-i18n="settings.jf_sub_off_hint_suffix">to prefer no subtitles by default.</span></div>
              </div>
            </div>
            <div class="fieldRow">
              <label class="fieldLbl" for="setJfPlaybackMode" data-i18n="settings.playback_mode">Playback mode</label>
              <select id="setJfPlaybackMode" class="input">
                <option value="auto" data-i18n="settings.auto_direct_unless_compatibility_risk">Auto (direct unless compatibility risk)</option>
                <option value="direct" data-i18n="settings.direct_play_preferred">Direct play preferred</option>
                <option value="transcode" data-i18n="settings.always_transcode_to_compatibility_stream">Always transcode to compatibility stream</option>
              </select>
              <div class="hint" data-i18n="settings.auto_uses_host_decode_profile">Auto uses host decode profile and display cap to choose direct or transcode.</div>
            </div>
            <div class="inlineApplyRow">
              <button type="button" id="setJfApplyBtn" class="btn electricBlue"><span data-i18n="common.apply">Apply</span> <span class="jfBrand">Jellyfin / Emby</span></button>
              <button type="button" id="setJfCacheClearBtn" class="btn" data-i18n="settings.clear_catalog_cache">Clear Catalog Cache</button>
              <div id="setJfApplyResult" class="inlineApplyMsg"></div>
              <div id="setJfCacheClearResult" class="inlineApplyMsg"></div>
            </div>
            <details class="settingsDiag">
              <summary data-i18n="settings.sync_cache_diagnostics">Sync &amp; cache diagnostics</summary>
              <div id="setJfSyncDiag" class="hint"></div>
            </details>
          </div>
        </details>

        <details class="settingsGroup hidden" id="setPlexGroup" data-settings-cat="media">
          <summary><span class="summaryTitle" data-i18n="settings.plex_integration">Plex Integration</span> <span id="setPlexStatus" class="sectionStatus unknown" data-i18n="common.disabled">Disabled</span></summary>
          <div class="settingsBody">
            <div class="toggleRow">
              <div class="toggleCopy">
                <div class="toggleTitle" data-i18n="settings.enable_plex">Enable Plex</div>
                <div class="toggleHint" data-i18n="settings.use_the_linked_plex_account">Use the linked Plex account and selected server for RelayTV library access.</div>
              </div>
              <label class="toggleSwitch" for="setPlexEnabled" title="Enable Plex integration" data-i18n-title="settings.enable_plex_integration">
                <input type="checkbox" id="setPlexEnabled" />
                <span class="toggleTrack" aria-hidden="true"></span>
              </label>
            </div>

            <div class="settingsSubSection" role="group" aria-labelledby="setPlexAccountHeading">
              <h3 id="setPlexAccountHeading" class="settingsSubHead" data-i18n="settings.plex_account">Plex account</h3>
              <div class="hint" data-i18n="settings.link_on_plex_s_site">Link on Plex’s site. RelayTV never asks for or stores your Plex password.</div>
              <div id="setPlexAccountStatus" class="hint statusBanner" role="status" data-i18n="settings.no_account_linked">No account linked.</div>
              <div class="inlineApplyRow">
                <button type="button" id="setPlexLinkBtn" class="btn electricBlue" data-i18n="settings.link_plex_account">Link Plex account</button>
                <a id="setPlexLinkUrl" class="btn electricBlue hidden" href="#" target="_blank" rel="noopener noreferrer" data-i18n="settings.continue_on_plex">Continue on Plex</a>
                <button type="button" id="setPlexPollBtn" class="btn hidden" data-i18n="settings.check_link">Check link</button>
                <button type="button" id="setPlexCancelBtn" class="btn hidden" data-i18n="settings.cancel_link">Cancel link</button>
                <button type="button" id="setPlexUnlinkBtn" class="btn danger hidden" data-i18n="settings.unlink_account">Unlink account</button>
              </div>
            </div>

            <div class="fieldRow">
              <label class="fieldLbl" for="setPlexServer" data-i18n="settings.library_server">Library server</label>
              <select id="setPlexServer" class="input">
                <option value="" data-i18n="settings.link_an_account_to_load">Link an account to load servers</option>
              </select>
              <div class="hint" data-i18n="settings.local_connections_are_preferred_relay">Local connections are preferred. Relay connections are excluded.</div>
            </div>
            <div class="fieldGrid2">
              <div class="fieldRow">
                <label class="fieldLbl" for="setPlexPlaybackMode" data-i18n="settings.playback_mode">Playback mode</label>
                <select id="setPlexPlaybackMode" class="input">
                  <option value="auto" data-i18n="settings.automatic">Automatic</option>
                  <option value="direct" data-i18n="settings.direct_play">Direct play</option>
                  <option value="transcode" data-i18n="settings.always_transcode">Always transcode</option>
                </select>
                <div class="hint" data-i18n="settings.automatic_prefers_direct_play_and">Automatic prefers direct play and converts when needed.</div>
              </div>
              <div class="fieldRow">
                <label class="fieldLbl" for="setPlexMaxBitrate" data-i18n="settings.maximum_video_bitrate">Maximum video bitrate</label>
                <select id="setPlexMaxBitrate" class="input">
                  <option value="0" data-i18n="settings.original_quality">Original quality</option>
                  <option value="20000" data-i18n="settings.20_mbps">20 Mbps</option>
                  <option value="12000" data-i18n="settings.12_mbps">12 Mbps</option>
                  <option value="8000" data-i18n="settings.8_mbps">8 Mbps</option>
                  <option value="4000" data-i18n="settings.4_mbps">4 Mbps</option>
                </select>
                <div class="hint" data-i18n="settings.automatic_converts_files_above_this">Automatic converts files above this limit.</div>
              </div>
            </div>
            <div class="inlineApplyRow">
              <button type="button" id="setPlexApplyBtn" class="btn electricBlue" data-i18n="settings.apply_plex">Apply Plex</button>
              <button type="button" id="setPlexTestBtn" class="btn" data-i18n="settings.test_server">Test server</button>
              <div id="setPlexApplyResult" class="inlineApplyMsg" aria-live="polite"></div>
            </div>
            <div id="setPlexDiag" class="hint"></div>
          </div>
        </details>

        <details class="settingsGroup hidden" id="setYoutubeGroup" data-settings-cat="sources" open>
          <summary><span class="summaryTitle" data-i18n="settings.youtube">YouTube</span></summary>
          <div class="settingsBody">
            <div class="toggleRow">
              <div class="toggleCopy">
                <div class="toggleTitle" data-i18n="settings.keep_yt_dlp_up_to">Keep yt-dlp up to date</div>
                <div class="toggleHint" data-i18n="settings.check_for_yt_dlp_updates">Check for yt-dlp updates every 6 hours (and right away when enabled). Recommended to prevent YouTube playback failures.</div>
              </div>
              <label class="toggleSwitch" for="setYtdlpAutoUpdate" title="Keep yt-dlp up to date" data-i18n-title="settings.keep_yt_dlp_up_to">
                <input type="checkbox" id="setYtdlpAutoUpdate" />
                <span class="toggleTrack" aria-hidden="true"></span>
              </label>
            </div>
            <div class="toggleRow">
              <div class="toggleCopy">
                <div class="toggleTitle" data-i18n="settings.use_invidious_server_for_youtube">Use Invidious server for YouTube playback</div>
                <div class="toggleHint" data-i18n="settings.resolve_youtube_playback_through_the">Resolve YouTube playback through the configured Invidious base URL.</div>
              </div>
              <label class="toggleSwitch" for="setYtUseInvidious" title="Use Invidious server for YouTube playback" data-i18n-title="settings.use_invidious_server_for_youtube">
                <input type="checkbox" id="setYtUseInvidious" />
                <span class="toggleTrack" aria-hidden="true"></span>
              </label>
            </div>
            <div class="fieldRow">
              <label class="fieldLbl" for="setYtInvidiousBase" data-i18n="settings.invidious_server">Invidious server</label>
              <input id="setYtInvidiousBase" class="input" dir="ltr" placeholder="https://invidious.example.org" />
              <div class="hint" data-i18n="settings.used_when_invidious_mode_is">Used when Invidious mode is enabled. Enter base URL only.</div>
            </div>
            <div class="settingsSubSection">
              <div class="settingsSubHead" data-i18n="settings.direct_play_cookies_txt">Direct-play cookies.txt</div>
              <div class="fieldRow">
                <input id="setYtCookiesFile" class="input fileInput" type="file" accept=".txt,text/plain" aria-label="Direct-play cookies.txt"  data-i18n-aria-label="settings.direct_play_cookies_txt"/>
                <div class="hint" data-i18n="settings.upload_netscape_format_cookies_txt">Upload Netscape-format cookies.txt for yt-dlp (Deno EJS challenge flow).</div>
              </div>
              <div class="inlineApplyRow">
                <button type="button" id="setYtCookiesUploadBtn" class="btn electricBlue" data-i18n="settings.upload_cookies_txt">Upload cookies.txt</button>
                <button type="button" id="setYtCookiesClearBtn" class="btn" data-i18n="settings.clear_cookies_txt">Clear cookies.txt</button>
                <div id="setYtCookiesState" class="inlineApplyMsg"></div>
              </div>
            </div>
          </div>
        </details>

        <details class="settingsGroup hidden" id="setUploadsGroup" data-settings-cat="sources">
          <summary><span class="summaryTitle" data-i18n="settings.uploads">Uploads</span></summary>
          <div class="settingsBody">
            <div class="hint" data-i18n="settings.uploaded_videos_are_cleaned_up">Uploaded videos are cleaned up when either limit is reached first.</div>
            <div class="fieldGrid2">
              <div class="fieldRow">
                <label class="fieldLbl" for="setUploadMaxSize" data-i18n="settings.storage_max_size_gb">Storage max size (GB)</label>
                <input id="setUploadMaxSize" class="input" type="number" min="0.25" max="500" step="0.25" value="5" />
              </div>
              <div class="fieldRow">
                <label class="fieldLbl" for="setUploadRetentionHours" data-i18n="settings.retention_max_hours">Retention max hours</label>
                <input id="setUploadRetentionHours" class="input" type="number" min="1" max="2160" step="1" value="24" />
              </div>
            </div>
          </div>
        </details>

        <details class="settingsGroup hidden" id="setIptvGroup" data-settings-cat="sources">
          <summary><span class="summaryTitle" data-i18n="settings.iptv_integration">IPTV Integration</span> <span id="setIptvStatus" class="sectionStatus unknown" data-i18n="common.disabled">Disabled</span></summary>
          <div class="settingsBody">
            <div class="toggleRow">
              <div class="toggleCopy">
                <div class="toggleTitle" data-i18n="settings.enable_iptv">Enable IPTV</div>
                <div class="toggleHint" data-i18n="settings.show_searchable_live_channel_browsing">Show searchable live-channel browsing, favorites, visibility controls, and source discovery.</div>
              </div>
              <label class="toggleSwitch" for="setIptvEnabled" title="Enable IPTV integration" data-i18n-title="settings.enable_iptv_integration">
                <input type="checkbox" id="setIptvEnabled" />
                <span class="toggleTrack" aria-hidden="true"></span>
              </label>
            </div>
            <div class="hint"><span data-i18n="settings.iptv_storage_hint_prefix">Playlists and stream credentials are stored owner-only in</span> <code>/data/iptv.sqlite3</code><span data-i18n="settings.iptv_storage_hint_suffix">, but are not encrypted at rest. Free directory providers are opt-in.</span></div>
            <div class="inlineApplyRow">
              <button type="button" id="setIptvApplyBtn" class="btn electricBlue" data-i18n="settings.apply_iptv">Apply IPTV</button>
              <div id="setIptvApplyResult" class="inlineApplyMsg"></div>
            </div>
          </div>
        </details>

        <details class="settingsGroup hidden" id="setSeerrGroup" data-settings-cat="sources">
          <summary><span class="summaryTitle" data-i18n="settings.seerr_integration">Seerr Integration</span> <span id="setSeerrStatus" class="sectionStatus unknown" data-i18n="common.disabled">Disabled</span></summary>
          <div class="settingsBody">
            <div class="toggleRow">
              <div class="toggleCopy"><div class="toggleTitle" data-i18n="settings.enable_seerr">Enable Seerr</div><div class="toggleHint" data-i18n="settings.show_relaytv_discovery_search_and">Show RelayTV discovery, search, and request status backed by Seerr.</div></div>
              <label class="toggleSwitch" for="setSeerrEnabled" title="Enable Seerr integration" data-i18n-title="settings.enable_seerr_integration"><input type="checkbox" id="setSeerrEnabled" /><span class="toggleTrack" aria-hidden="true"></span></label>
            </div>
            <div class="fieldRow">
              <label class="fieldLbl" for="setSeerrServerUrl" data-i18n="settings.seerr_server">Seerr server</label>
              <input id="setSeerrServerUrl" class="input" type="url" dir="ltr" inputmode="url" autocomplete="off" spellcheck="false" placeholder="http://10.0.55.2:5055" />
              <div class="hint" data-i18n="settings.use_the_seerr_base_url">Use the Seerr base URL. An API key is required only for shared browsing and administrator requests.</div>
            </div>
            <div class="fieldRow">
              <label class="fieldLbl" for="setSeerrApiKey" data-i18n="settings.api_key">API key</label>
              <input id="setSeerrApiKey" class="input" type="password" autocomplete="new-password" spellcheck="false" placeholder="(leave blank to keep existing)"  data-i18n-placeholder="settings.leave_blank_to_keep_existing"/>
              <div class="secretFooterRow">
                <div id="setSeerrApiKeyState" class="hint secretState"></div>
                <label class="secretClearToggle" for="setSeerrClearApiKey" title="Clear stored Seerr API key" data-i18n-title="settings.clear_stored_seerr_api_key">
                  <span data-i18n="settings.clear_stored_api_key">Clear stored API key</span>
                  <span class="toggleSwitch sm">
                    <input type="checkbox" id="setSeerrClearApiKey" />
                    <span class="toggleTrack" aria-hidden="true"></span>
                  </span>
                </label>
              </div>
            </div>
            <div class="fieldRow">
              <label class="fieldLbl" for="setSeerrRequestMode" data-i18n="settings.request_identity">Request identity</label>
              <select id="setSeerrRequestMode" class="input">
                <option value="disabled" data-i18n="settings.requests_disabled">Requests disabled</option>
                <option value="shared_admin" data-i18n="settings.shared_administrator_api">Shared administrator API</option>
                <option value="caller_session" data-i18n="settings.caller_specific_sign_in">Caller-specific sign-in</option>
              </select>
              <div id="setSeerrRequestModeHint" class="hint" data-i18n="settings.choose_exactly_which_seerr_identity">Choose exactly which Seerr identity is allowed to create requests.</div>
            </div>
            <div id="setSeerrRequestUserRow" class="fieldRow hidden">
              <label class="fieldLbl" for="setSeerrRequestUser" data-i18n="settings.shared_request_attribution">Shared request attribution</label>
              <select id="setSeerrRequestUser" class="input"><option value="" data-i18n="settings.api_identity_default">API identity (default)</option></select>
              <div class="hint" data-i18n="settings.changes_attribution_only_the_administrat">Changes attribution only; the administrator API identity still controls permissions and auto-approval.</div>
            </div>
            <div class="inlineApplyRow">
              <button type="button" id="setSeerrApplyBtn" class="btn electricBlue" data-i18n="settings.apply_seerr">Apply Seerr</button>
              <button type="button" id="setSeerrTestBtn" class="btn" data-i18n="settings.test_connection">Test connection</button>
              <div id="setSeerrApplyResult" class="inlineApplyMsg" aria-live="polite"></div>
            </div>
            <div id="setSeerrDiag" class="hint"></div>
          </div>
        </details>

        <div class="modalBottom">
          <button type="button" id="settingsCancelBtn" class="btn" data-i18n="common.cancel">Cancel</button>
          <button id="settingsSaveBtn" class="btn primary electricBlue" data-i18n="settings.save_close">Save &amp; Close</button>
        </div>
      </div>
    </div>
  </div>

  <script>window.RELAYTV_IDLE_PANEL_CATALOG = __IDLE_PANEL_CATALOG__;</script>
  <script>window.RELAYTV_I18N = __UI_I18N__;</script>
  <script src="/static/ui/i18n.js?v=__UI_ASSET_V__" defer></script>
  <script src="/static/ui/realtime_transport.js?v=__UI_ASSET_V__" defer></script>
  <script src="/static/ui/playlist_queue.js?v=__UI_ASSET_V__" defer></script>
  <script src="/static/ui/app.js?v=__UI_ASSET_V__" defer></script>
  <script src="/static/ui/seerr.js?v=__UI_ASSET_V__" defer></script>
  <script src="/static/ui/jellyfin.js?v=__UI_ASSET_V__" defer></script>
  <script src="/static/ui/plex.js?v=__UI_ASSET_V__" defer></script>
  <script src="/static/ui/iptv.js?v=__UI_ASSET_V__" defer></script>
  <script src="/static/ui/peers.js?v=__UI_ASSET_V__" defer></script>
</body>
</html>


"""
    html = html.replace(
        "__IDLE_PANEL_CATALOG__",
        _inline_script_json(_idle_panel_catalog()),
    )
    asset_v = _ui_asset_version()
    html = html.replace("__UI_ASSET_V__", asset_v)
    settings_payload = state.get_settings() if hasattr(state, "get_settings") else {}
    if not isinstance(settings_payload, dict):
        settings_payload = {}
    if request is not None:
        ui_locale = i18n.resolve_ui_locale(
            query_lang=request.query_params.get("lang"),
            cookie_lang=request.cookies.get("relaytv_lang"),
            accept_language=request.headers.get("accept-language"),
            settings_payload=settings_payload,
        )
    else:
        ui_locale = i18n.DEFAULT_LOCALE
    i18n_payload = i18n.bootstrap_payload(
        ui_locale,
        clock_format=settings_payload.get("clock_format"),
        asset_version=asset_v,
    )
    # json.dumps output is embedded inside a <script> element, so neutralize
    # sequences that could terminate it or start an HTML comment.
    html = html.replace("__UI_I18N__", _inline_script_json(i18n_payload))
    html = html.replace("__UI_LANG__", _escape_html_attr(str(i18n_payload.get("locale") or "en")))
    html = html.replace("__UI_DIR__", _escape_html_attr(str(i18n_payload.get("dir") or "ltr")))
    # The shell must never be cached: it carries the asset version stamp that
    # busts the hour-long static UI asset cache after a deploy.
    return HTMLResponse(content=html, headers={"Cache-Control": "no-cache"})


def _ui_asset_version() -> str:
    stamp = 0
    for name in (
        "app.css",
        "jellyfin.css",
        "plex.css",
        "iptv.css",
        "seerr.css",
        "peers.css",
        "i18n.js",
        "realtime_transport.js",
        "playlist_queue.js",
        "app.js",
        "jellyfin.js",
        "plex.js",
        "iptv.js",
        "seerr.js",
        "peers.js",
    ):
        path = _resolve_static_asset("ui", name)
        try:
            if path:
                stamp = max(stamp, int(os.path.getmtime(path)))
        except OSError:
            pass
    locales_manifest = _resolve_static_asset("locales", "manifest.json")
    locales_dir = os.path.dirname(locales_manifest) if locales_manifest else ""
    if locales_dir and os.path.isdir(locales_dir):
        try:
            for entry in os.listdir(locales_dir):
                if not entry.endswith(".json"):
                    continue
                entry_path = os.path.join(locales_dir, entry)
                if os.path.isfile(entry_path):
                    stamp = max(stamp, int(os.path.getmtime(entry_path)))
        except OSError:
            pass
    return str(stamp or int(time.time()))
