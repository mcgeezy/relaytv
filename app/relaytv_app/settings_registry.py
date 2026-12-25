# SPDX-License-Identifier: GPL-3.0-only
"""Declarative settings registry, normalizers, client redaction, and bus sync.

This module is the single source of truth for:
- allowed persisted settings keys and their normalizers (consumed by ``state.py``)
- secret redaction and client-facing normalization (consumed by ``routes/settings.py``)
- playback restart scopes and restart-sensitive key sets (consumed by ``routes/settings.py``)
- settings-to-``RuntimeConfig`` bus projection (consumed by both ``main.py`` at
  startup and ``routes/settings.py`` on ``POST /settings``)

Note: operator environment defaults for settings-bus variables stay in
``state.py`` / ``config.py`` so direct env reads remain within the modules
pinned by ``tests/test_env_inventory.py``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Set as AbstractSet
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from . import drm_qt, i18n, url_boundary, ytdlp_format_policy
from .cec_policy import normalize_remote_mapping, normalize_takeover_mode, poll_seconds, standby_minutes
from .config import (
    RuntimeConfig,
    SettingsSnapshot,
    has_usable_cookies_file,
    is_allowed_youtube_cookies_path,
    normalize_drm_connector,
    normalize_drm_mode,
    normalize_jellyfin_cast_watch_attribution,
    normalize_media_lang_list,
    normalize_optional_positive_int,
    normalize_seerr_request_mode,
    normalize_video_mode,
    runtime_config,
)


def _effective_video_mode(value: object) -> str:
    # The installer owns the KMS backend. Keep the saved desktop preference
    # intact so a return to a desktop mode restores it.
    return "drm" if drm_qt.enabled() else normalize_video_mode(value, strict=False)


def settings_flag(value: object, default: bool = False) -> bool:
    if value is None:
        return bool(default)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def normalize_flag_str_01(value: object, *, default: bool = False) -> str:
    """Canonicalize boolean-like setting flags to '1' or '0'."""
    if value is None:
        return "1" if default else "0"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        if isinstance(value, float) and value != value:
            return "1" if default else "0"
        return "1" if value != 0 else "0"
    raw = str(value).strip().lower()
    if not raw:
        return "1" if default else "0"
    if raw in ("1", "true", "yes", "on"):
        return "1"
    if raw in ("0", "false", "no", "off"):
        return "0"
    return "1" if default else "0"


def normalize_device_name(value: object) -> str:
    name = str(value or "").strip() or "RelayTV"
    if len(name) > 80:
        name = name[:80].strip() or "RelayTV"
    return name


def normalize_quality_mode(value: object) -> str:
    return ytdlp_format_policy.normalize_quality_mode(value)


def normalize_quality_cap(value: object) -> str:
    raw = str(value or "").strip().lower()
    if not raw or raw == "auto" or raw == "worst":
        return ""
    try:
        cap = int(float(raw))
    except Exception:
        return ""
    if cap not in (360, 480, 720, 1080, 1440, 2160):
        return ""
    return str(cap)


def normalize_jellyfin_playback_mode(value: object) -> str:
    s = str(value or "").strip().lower()
    if s in ("direct", "transcode", "auto"):
        return s
    return "auto"


def normalize_plex_playback_mode(value: object) -> str:
    s = str(value or "").strip().lower()
    if s in ("direct", "transcode", "auto"):
        return s
    return "auto"


def normalize_plex_max_bitrate(value: object) -> int:
    try:
        parsed = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed in {0, 4000, 8000, 12000, 20000} else 0


def normalize_jellyfin_auth_mode(value: object, *, api_key_configured: bool = False) -> str:
    s = str(value or "").strip().lower()
    if s in ("shared_api_key", "user_login"):
        return s
    return "shared_api_key" if api_key_configured else "user_login"


def normalize_jellyfin_server_type(value: object) -> str:
    s = str(value or "").strip().lower()
    if s in ("jellyfin", "emby"):
        return s
    return "jellyfin"


def normalize_invidious_base(value: object) -> str:
    s = str(value or "").strip()
    if not s:
        return ""
    s = s.rstrip("/")
    parsed = url_boundary.parse_url(s)
    if (
        parsed is None
        or parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or "@" in parsed.raw_netloc
        or parsed.query
        or parsed.fragment
        or url_boundary.is_forbidden_ip_literal(parsed.hostname)
    ):
        return ""
    path = parsed.path.rstrip("/")
    return f"{parsed.scheme}://{parsed.netloc}{path}"


def normalize_volume(value: object, default: float = 100.0) -> float:
    """Clamp persisted/default volume to mpv's expected 0-200 range."""
    try:
        out = float(value)
    except Exception:
        return float(default)
    if out < 0.0:
        return 0.0
    if out > 200.0:
        return 200.0
    return out


def normalize_idle_qr_size(value: object, default: int = 168) -> int:
    """Clamp idle QR code size (CSS pixels)."""
    try:
        out = int(float(value))
    except Exception:
        out = int(default)
    if out < 96:
        return 96
    if out > 280:
        return 280
    return out


def default_idle_panels() -> dict[str, dict[str, object]]:
    """Default idle dashboard panel configuration.

    Only currently implemented idle dashboard panels are exposed.
    """
    return {
        "weather": {"enabled": True, "layout": "split"},
    }


def normalize_idle_panels(value: object) -> dict[str, dict[str, object]]:
    defaults = default_idle_panels()
    if not isinstance(value, dict):
        return defaults
    out = default_idle_panels()
    for key, panel in value.items():
        if key not in out or not isinstance(panel, dict):
            continue
        enabled = panel.get("enabled")
        layout = panel.get("layout")
        out[key] = {
            "enabled": bool(enabled) if enabled is not None else bool(out[key].get("enabled")),
            "layout": str(layout or out[key].get("layout") or "default").strip() or "default",
        }
    return out


def default_weather_settings() -> dict[str, object]:
    return {
        "latitude": 40.7128,
        "longitude": -74.0060,
        "location_name": "New York, NY",
        "units": "imperial",  # imperial|metric
        "forecast_days": 7,  # 1|3|7
    }


def normalize_weather_settings(value: object) -> dict[str, object]:
    out = default_weather_settings()
    if not isinstance(value, dict):
        return out
    try:
        lat = float(value.get("latitude", out["latitude"]))
    except Exception:
        lat = float(out["latitude"])
    try:
        lon = float(value.get("longitude", out["longitude"]))
    except Exception:
        lon = float(out["longitude"])
    units = str(value.get("units", out["units"]) or out["units"]).strip().lower()
    if units not in ("imperial", "metric"):
        units = str(out["units"])
    location_name = str(
        value.get("location_name", out["location_name"]) or out["location_name"]
    ).strip()
    if len(location_name) > 120:
        location_name = location_name[:120].strip()
    if not location_name:
        location_name = str(out["location_name"])
    try:
        days = int(value.get("forecast_days", out["forecast_days"]))
    except Exception:
        days = int(out["forecast_days"])
    if days not in (1, 3, 7):
        days = int(out["forecast_days"])
    out.update(
        {
            "latitude": max(-90.0, min(90.0, lat)),
            "longitude": max(-180.0, min(180.0, lon)),
            "location_name": location_name,
            "units": units,
            "forecast_days": days,
        }
    )
    return out


def default_upload_settings() -> dict[str, object]:
    return {
        "max_size_gb": 5.0,
        "retention_hours": 24,
    }


def normalize_upload_settings(value: object) -> dict[str, object]:
    out = default_upload_settings()
    if not isinstance(value, dict):
        return out
    try:
        max_size_gb = float(value.get("max_size_gb", out["max_size_gb"]))
    except Exception:
        max_size_gb = float(out["max_size_gb"])
    try:
        retention_hours = int(value.get("retention_hours", out["retention_hours"]))
    except Exception:
        retention_hours = int(out["retention_hours"])
    out["max_size_gb"] = max(0.25, min(500.0, round(float(max_size_gb), 2)))
    out["retention_hours"] = max(1, min(24 * 90, int(retention_hours)))
    return out


def _strip_str(value: object) -> str:
    return str(value or "").strip()


def _bool_str_01(value: object) -> str:
    return "1" if bool(value) else "0"


def _project_single(
    env_key: str,
    formatter: Callable[[object], str | None],
) -> Callable[[object, Mapping[str, object], bool], Mapping[str, str]]:
    def _projector(value: object, _settings: Mapping[str, object], _is_startup: bool) -> Mapping[str, str]:
        if value is None:
            return {}
        formatted = formatter(value)
        if formatted is None:
            return {}
        return {env_key: formatted}

    return _projector


def _project_device_name(
    value: object, _settings: Mapping[str, object], _is_startup: bool
) -> Mapping[str, str]:
    if value is None:
        return {}
    clean_name = str(value or "RelayTV").strip() or "RelayTV"
    return {
        "RELAYTV_DEVICE_NAME": clean_name,
        "RELAYTV_JELLYFIN_DEVICE_NAME": clean_name,
        "RELAYTV_JELLYFIN_CLIENT_NAME": clean_name,
    }


def _project_audio_device(
    value: object, _settings: Mapping[str, object], is_startup: bool
) -> Mapping[str, str]:
    if value is None:
        return {}
    configured = str(value or "").strip()
    # At startup, an empty default ("") preserves an operator-provided
    # MPV_AUDIO_DEVICE container env var; an explicit sink or explicit "auto"
    # override replaces it. During POST /settings, even "" updates the bus.
    if is_startup and not configured:
        return {}
    return {"MPV_AUDIO_DEVICE": configured}


def _project_cec_enabled(
    value: object, _settings: Mapping[str, object], _is_startup: bool
) -> Mapping[str, str]:
    if value is None:
        return {}
    flag = "1" if settings_flag(value) else "0"
    return {"RELAYTV_CEC": flag, "RELAYTV_CEC_ENABLED": flag}


def _project_idle_qr_size(
    value: object, _settings: Mapping[str, object], _is_startup: bool
) -> Mapping[str, str]:
    if value is None:
        return {}
    try:
        return {"RELAYTV_IDLE_QR_SIZE": str(int(value))}
    except Exception:
        return {}


def _project_youtube_cookies_path(
    value: object, _settings: Mapping[str, object], _is_startup: bool
) -> Mapping[str, str]:
    if value is None:
        return {}
    cookie_path = str(value or "").strip()
    if not is_allowed_youtube_cookies_path(cookie_path):
        cookie_path = ""
    return {"RELAYTV_YTDLP_COOKIES": cookie_path}


def _project_uploads(
    value: object, _settings: Mapping[str, object], _is_startup: bool
) -> Mapping[str, str]:
    normalized = normalize_upload_settings(value)
    return {
        "RELAYTV_UPLOAD_MAX_SIZE_GB": str(normalized["max_size_gb"]),
        "RELAYTV_UPLOAD_RETENTION_HOURS": str(normalized["retention_hours"]),
    }


def _project_seerr_request_mode(
    value: object, settings: Mapping[str, object], _is_startup: bool
) -> Mapping[str, str]:
    mode = normalize_seerr_request_mode(
        value,
        shared_requests_enabled=bool(settings.get("seerr_shared_requests_enabled")),
    )
    return {"RELAYTV_SEERR_REQUEST_MODE": mode}


def _project_seerr_request_user_id(
    value: object, _settings: Mapping[str, object], _is_startup: bool
) -> Mapping[str, str]:
    return {"RELAYTV_SEERR_REQUEST_USER_ID": str(value or "").strip()}


def _project_strip_always(
    env_key: str,
) -> Callable[[object, Mapping[str, object], bool], Mapping[str, str]]:
    def _projector(value: object, _settings: Mapping[str, object], _is_startup: bool) -> Mapping[str, str]:
        return {env_key: str(value or "").strip()}

    return _projector


def _project_bool_always(
    env_key: str, *, true_val: str = "1", false_val: str = "0"
) -> Callable[[object, Mapping[str, object], bool], Mapping[str, str]]:
    def _projector(value: object, _settings: Mapping[str, object], _is_startup: bool) -> Mapping[str, str]:
        return {env_key: true_val if bool(value) else false_val}

    return _projector


@dataclass(frozen=True)
class SettingSpec:
    """Declarative metadata for one persisted RelayTV setting."""

    key: str
    normalizer: Callable[[object], Any] | None = None
    bus_projector: Callable[[object, Mapping[str, object], bool], Mapping[str, str]] | None = None
    secret: bool = False
    configured_flag: str | None = None
    restart_scope: str = "none"  # "none" | "universal" | "plex" | "jellyfin" | "direct"
    restart_sensitive: bool = False


_SPECS_LIST: tuple[SettingSpec, ...] = (
    SettingSpec(
        "device_name",
        normalizer=normalize_device_name,
        bus_projector=_project_device_name,
    ),
    SettingSpec(
        "locale",
        normalizer=i18n.normalize_locale_setting,
        bus_projector=_project_single("RELAYTV_LOCALE", i18n.normalize_locale_setting),
    ),
    SettingSpec(
        "clock_format",
        normalizer=i18n.normalize_clock_format,
        bus_projector=_project_single("RELAYTV_CLOCK_FORMAT", i18n.normalize_clock_format),
    ),
    SettingSpec(
        "video_mode",
        normalizer=lambda v: normalize_video_mode(v, strict=False),
        bus_projector=_project_single("RELAYTV_VIDEO_MODE", _effective_video_mode),
        restart_scope="universal",
        restart_sensitive=True,
    ),
    SettingSpec(
        "drm_connector",
        normalizer=lambda v: normalize_drm_connector(v, strict=False),
        bus_projector=_project_single(
            "RELAYTV_DRM_CONNECTOR", lambda v: normalize_drm_connector(v, strict=False)
        ),
        restart_scope="universal",
        restart_sensitive=True,
    ),
    SettingSpec(
        "drm_mode",
        normalizer=lambda v: normalize_drm_mode(v, strict=False),
        bus_projector=_project_single(
            "RELAYTV_DRM_MODE", lambda v: normalize_drm_mode(v, strict=False)
        ),
        restart_scope="universal",
        restart_sensitive=True,
    ),
    SettingSpec(
        "audio_device",
        normalizer=_strip_str,
        bus_projector=_project_audio_device,
        restart_scope="universal",
    ),
    SettingSpec(
        "quality_mode",
        normalizer=normalize_quality_mode,
        bus_projector=_project_single("RELAYTV_QUALITY_MODE", _strip_str),
        restart_scope="universal",
    ),
    SettingSpec(
        "quality_cap",
        normalizer=normalize_quality_cap,
        bus_projector=_project_single("RELAYTV_QUALITY_CAP", _strip_str),
        restart_scope="universal",
    ),
    SettingSpec(
        "ytdlp_format",
        normalizer=None,  # Uses state._normalize_ytdlp_format (depends on YTDLP_FORMAT env default)
        bus_projector=None,  # Projected jointly with quality_mode below
        restart_scope="universal",
    ),
    SettingSpec(
        "youtube_cookies_path",
        normalizer=_strip_str,
        bus_projector=_project_youtube_cookies_path,
        secret=True,
        configured_flag="youtube_cookies_configured",
        restart_scope="direct",
    ),
    SettingSpec(
        "youtube_use_invidious",
        normalizer=bool,
        bus_projector=_project_bool_always("USE_INVIDIOUS", true_val="true", false_val="false"),
        restart_scope="direct",
    ),
    SettingSpec(
        "youtube_invidious_base",
        normalizer=normalize_invidious_base,
        bus_projector=_project_strip_always("INVIDIOUS_BASE"),
        restart_scope="direct",
    ),
    SettingSpec(
        "ytdlp_auto_update_enabled",
        normalizer=bool,
        bus_projector=_project_single("RELAYTV_YTDLP_AUTO_UPDATE", _bool_str_01),
    ),
    SettingSpec(
        "audio_lang",
        normalizer=lambda v: normalize_media_lang_list(v, allow_off=False),
        bus_projector=_project_single(
            "RELAYTV_AUDIO_LANG", lambda v: normalize_media_lang_list(v, allow_off=False)
        ),
        restart_scope="universal",
    ),
    SettingSpec(
        "sub_lang",
        normalizer=lambda v: normalize_media_lang_list(v, allow_off=True),
        bus_projector=_project_single(
            "RELAYTV_SUB_LANG", lambda v: normalize_media_lang_list(v, allow_off=True)
        ),
        restart_scope="universal",
    ),
    SettingSpec(
        "cec_enabled",
        normalizer=lambda v: normalize_flag_str_01(v, default=False),
        bus_projector=_project_cec_enabled,
    ),
    SettingSpec(
        "tv_takeover_enabled",
        normalizer=lambda v: normalize_flag_str_01(v, default=True),
    ),
    SettingSpec("tv_takeover_mode", normalizer=normalize_takeover_mode),
    SettingSpec("tv_poll_interval_sec", normalizer=poll_seconds),
    SettingSpec("tv_idle_standby_min", normalizer=standby_minutes),
    SettingSpec("tv_remote_enabled", normalizer=normalize_flag_str_01),
    SettingSpec("tv_remote_mapping", normalizer=normalize_remote_mapping),
    SettingSpec(
        "tv_pause_on_input_change",
        normalizer=lambda v: normalize_flag_str_01(v, default=True),
    ),
    SettingSpec(
        "tv_auto_resume_on_return",
        normalizer=lambda v: normalize_flag_str_01(v, default=False),
    ),
    SettingSpec(
        "volume",
        normalizer=lambda v: normalize_volume(v, 100.0),
        restart_scope="universal",
    ),
    SettingSpec(
        "idle_dashboard_enabled",
        normalizer=bool,
        bus_projector=_project_single("RELAYTV_IDLE_DASHBOARD_ENABLED", _bool_str_01),
    ),
    SettingSpec(
        "idle_notifications_enabled",
        normalizer=bool,
        bus_projector=_project_single("RELAYTV_IDLE_NOTIFICATIONS_ENABLED", _bool_str_01),
    ),
    SettingSpec(
        "idle_qr_enabled",
        normalizer=bool,
        bus_projector=_project_single("RELAYTV_IDLE_QR_ENABLED", _bool_str_01),
    ),
    SettingSpec(
        "idle_qr_size",
        normalizer=lambda v: normalize_idle_qr_size(v, 168),
        bus_projector=_project_idle_qr_size,
    ),
    SettingSpec("idle_panels", normalizer=normalize_idle_panels),
    SettingSpec("weather", normalizer=normalize_weather_settings),
    SettingSpec(
        "uploads",
        normalizer=normalize_upload_settings,
        bus_projector=_project_uploads,
    ),
    SettingSpec(
        "jellyfin_enabled",
        normalizer=bool,
        bus_projector=_project_single("RELAYTV_JELLYFIN_ENABLED", _bool_str_01),
        restart_scope="jellyfin",
    ),
    SettingSpec(
        "jellyfin_server_url",
        normalizer=_strip_str,
        bus_projector=_project_single("RELAYTV_JELLYFIN_SERVER_URL", _strip_str),
        restart_scope="jellyfin",
    ),
    SettingSpec(
        "jellyfin_api_key",
        normalizer=_strip_str,
        bus_projector=_project_single("RELAYTV_JELLYFIN_API_KEY", _strip_str),
        secret=True,
        configured_flag="jellyfin_api_key_configured",
        restart_scope="jellyfin",
    ),
    SettingSpec(
        "jellyfin_auth_mode",
        normalizer=None,  # Normalized with api_key_configured context
        restart_scope="jellyfin",
    ),
    SettingSpec(
        "jellyfin_auth_enabled",
        normalizer=bool,
        bus_projector=_project_single("RELAYTV_JELLYFIN_AUTH_ENABLED", _bool_str_01),
    ),
    SettingSpec(
        "jellyfin_username",
        normalizer=_strip_str,
        bus_projector=_project_single("RELAYTV_JELLYFIN_USERNAME", _strip_str),
        restart_scope="jellyfin",
    ),
    SettingSpec(
        "jellyfin_password",
        normalizer=_strip_str,
        bus_projector=_project_single("RELAYTV_JELLYFIN_PASSWORD", _strip_str),
        secret=True,
        configured_flag="jellyfin_password_configured",
        restart_scope="jellyfin",
    ),
    SettingSpec(
        "jellyfin_user_id",
        normalizer=_strip_str,
        bus_projector=_project_single("RELAYTV_JELLYFIN_USER_ID", _strip_str),
    ),
    SettingSpec(
        "jellyfin_audio_lang",
        normalizer=lambda v: normalize_media_lang_list(v, allow_off=False),
        bus_projector=_project_single(
            "RELAYTV_JELLYFIN_AUDIO_LANG", lambda v: normalize_media_lang_list(v, allow_off=False)
        ),
        restart_scope="jellyfin",
    ),
    SettingSpec(
        "jellyfin_sub_lang",
        normalizer=lambda v: normalize_media_lang_list(v, allow_off=True),
        bus_projector=_project_single(
            "RELAYTV_JELLYFIN_SUB_LANG", lambda v: normalize_media_lang_list(v, allow_off=True)
        ),
        restart_scope="jellyfin",
    ),
    SettingSpec(
        "jellyfin_playback_mode",
        normalizer=normalize_jellyfin_playback_mode,
        bus_projector=_project_single(
            "RELAYTV_JELLYFIN_PLAYBACK_MODE", lambda v: str(v or "auto").strip().lower()
        ),
        restart_scope="jellyfin",
    ),
    SettingSpec(
        "jellyfin_cast_watch_attribution",
        normalizer=normalize_jellyfin_cast_watch_attribution,
        bus_projector=_project_single(
            "RELAYTV_JELLYFIN_CAST_WATCH_ATTRIBUTION", normalize_jellyfin_cast_watch_attribution
        ),
    ),
    SettingSpec(
        "jellyfin_server_type",
        normalizer=normalize_jellyfin_server_type,
        bus_projector=_project_single(
            "RELAYTV_JELLYFIN_SERVER_TYPE",
            lambda v: str(v or "jellyfin").strip().lower() or "jellyfin",
        ),
    ),
    SettingSpec(
        "iptv_enabled",
        normalizer=bool,
        bus_projector=_project_single("RELAYTV_IPTV_ENABLED", _bool_str_01),
    ),
    SettingSpec("plex_enabled", normalizer=bool, restart_scope="plex"),
    SettingSpec(
        "plex_server_machine_id",
        normalizer=lambda v: str(v or "").strip()[:128],
        restart_scope="plex",
    ),
    SettingSpec(
        "plex_playback_mode",
        normalizer=normalize_plex_playback_mode,
        restart_scope="plex",
    ),
    SettingSpec(
        "plex_max_bitrate",
        normalizer=normalize_plex_max_bitrate,
        restart_scope="plex",
    ),
    SettingSpec(
        "seerr_enabled",
        normalizer=bool,
        bus_projector=_project_single("RELAYTV_SEERR_ENABLED", _bool_str_01),
    ),
    SettingSpec(
        "seerr_server_url",
        normalizer=_strip_str,
        bus_projector=_project_strip_always("RELAYTV_SEERR_SERVER_URL"),
    ),
    SettingSpec(
        "seerr_api_key",
        normalizer=_strip_str,
        bus_projector=_project_strip_always("RELAYTV_SEERR_API_KEY"),
        secret=True,
        configured_flag="seerr_api_key_configured",
    ),
    SettingSpec(
        "seerr_shared_requests_enabled",
        normalizer=bool,
        bus_projector=_project_bool_always("RELAYTV_SEERR_SHARED_REQUESTS_ENABLED"),
    ),
    SettingSpec(
        "seerr_request_mode",
        normalizer=None,  # Normalized with seerr_shared_requests_enabled context
        bus_projector=_project_seerr_request_mode,
    ),
    SettingSpec(
        "seerr_request_user_id",
        normalizer=normalize_optional_positive_int,
        bus_projector=_project_seerr_request_user_id,
    ),
)

SETTING_SPECS: Mapping[str, SettingSpec] = MappingProxyType({spec.key: spec for spec in _SPECS_LIST})
ALLOWED_SETTING_KEYS: frozenset[str] = frozenset(SETTING_SPECS.keys())

PLEX_SETTING_KEYS: frozenset[str] = frozenset(
    spec.key for spec in _SPECS_LIST if spec.restart_scope == "plex"
)
UNIVERSAL_PLAYBACK_RESTART_KEYS: frozenset[str] = frozenset(
    spec.key for spec in _SPECS_LIST if spec.restart_scope == "universal"
)
JELLYFIN_PLAYBACK_RESTART_KEYS: frozenset[str] = frozenset(
    spec.key for spec in _SPECS_LIST if spec.restart_scope == "jellyfin"
)
DIRECT_STREAM_RESTART_KEYS: frozenset[str] = frozenset(
    spec.key for spec in _SPECS_LIST if spec.restart_scope == "direct"
)
RESTART_SENSITIVE_KEYS: frozenset[str] = frozenset(
    spec.key for spec in _SPECS_LIST if spec.restart_sensitive
)
JELLYFIN_CORE_AUTH_KEYS: frozenset[str] = frozenset(
    {
        "jellyfin_enabled",
        "jellyfin_server_url",
        "jellyfin_api_key",
        "jellyfin_auth_mode",
        "jellyfin_username",
        "jellyfin_password",
    }
)


def normalize_settings_values(
    values: Mapping[str, object],
    *,
    existing: Mapping[str, object] | None = None,
    ytdlp_format_normalizer: Callable[[str | None], str] | None = None,
    volume_default: float = 100.0,
) -> dict[str, object]:
    """Normalize a settings dict or partial patch using the declarative registry."""
    base: Mapping[str, object] = existing if isinstance(existing, Mapping) else {}
    clean: dict[str, object] = {k: v for k, v in (values or {}).items() if k in ALLOWED_SETTING_KEYS}
    for key in list(clean.keys()):
        spec = SETTING_SPECS[key]
        if key == "ytdlp_format" and ytdlp_format_normalizer is not None:
            clean[key] = ytdlp_format_normalizer(clean.get(key))  # type: ignore[arg-type]
        elif key == "volume":
            clean[key] = normalize_volume(clean.get(key), volume_default)
        elif spec.normalizer is not None:
            clean[key] = spec.normalizer(clean.get(key))

    merged_view: dict[str, object] = {**base, **clean}

    if "seerr_shared_requests_enabled" in clean:
        clean["seerr_shared_requests_enabled"] = bool(clean.get("seerr_shared_requests_enabled"))
        merged_view["seerr_shared_requests_enabled"] = clean["seerr_shared_requests_enabled"]
        if "seerr_request_mode" not in clean:
            clean["seerr_request_mode"] = (
                "shared_admin" if clean["seerr_shared_requests_enabled"] else "disabled"
            )
            merged_view["seerr_request_mode"] = clean["seerr_request_mode"]
    if "seerr_request_mode" in clean:
        clean["seerr_request_mode"] = normalize_seerr_request_mode(
            clean.get("seerr_request_mode"),
            shared_requests_enabled=bool(merged_view.get("seerr_shared_requests_enabled")),
        )
        clean["seerr_shared_requests_enabled"] = clean["seerr_request_mode"] == "shared_admin"
        merged_view["seerr_request_mode"] = clean["seerr_request_mode"]
        merged_view["seerr_shared_requests_enabled"] = clean["seerr_shared_requests_enabled"]

    if "jellyfin_auth_mode" in clean:
        clean["jellyfin_auth_mode"] = normalize_jellyfin_auth_mode(
            clean.get("jellyfin_auth_mode"),
            api_key_configured=bool(str(merged_view.get("jellyfin_api_key") or "").strip()),
        )
    return clean


def redact_settings_for_client(raw: Mapping[str, object] | None) -> dict[str, object]:
    """Return a UI-safe settings view without exposing secret values."""
    out: dict[str, object] = dict(raw or {})
    for spec in _SPECS_LIST:
        if not spec.secret:
            continue
        raw_val = str(out.get(spec.key) or "").strip()
        if spec.key == "youtube_cookies_path":
            configured = bool(raw_val) and has_usable_cookies_file(raw_val)
        else:
            configured = bool(raw_val)
        out[spec.key] = ""
        if spec.configured_flag:
            out[spec.configured_flag] = configured

    out["youtube_use_invidious"] = bool(out.get("youtube_use_invidious"))
    out["youtube_invidious_base"] = str(out.get("youtube_invidious_base") or "").strip()
    out["ytdlp_auto_update_enabled"] = bool(out.get("ytdlp_auto_update_enabled"))
    out["idle_dashboard_enabled"] = bool(out.get("idle_dashboard_enabled", True))
    out["idle_notifications_enabled"] = bool(out.get("idle_notifications_enabled", True))
    out["iptv_enabled"] = bool(out.get("iptv_enabled", False))
    out["plex_enabled"] = bool(out.get("plex_enabled", False))
    out["plex_playback_mode"] = str(out.get("plex_playback_mode") or "auto")
    out["plex_max_bitrate"] = int(out.get("plex_max_bitrate") or 0)
    out["seerr_enabled"] = bool(out.get("seerr_enabled", False))
    out["seerr_shared_requests_enabled"] = bool(out.get("seerr_shared_requests_enabled", False))
    request_mode = normalize_seerr_request_mode(
        out.get("seerr_request_mode"),
        shared_requests_enabled=bool(out["seerr_shared_requests_enabled"]),
    )
    out["seerr_request_mode"] = request_mode
    out["seerr_shared_requests_enabled"] = request_mode == "shared_admin"
    out["locale"] = i18n.normalize_locale_setting(out.get("locale"))
    out["clock_format"] = i18n.normalize_clock_format(out.get("clock_format"))
    out["video_mode"] = _effective_video_mode(out.get("video_mode"))
    out["drm_connector"] = normalize_drm_connector(out.get("drm_connector"), strict=False)
    out["drm_mode"] = normalize_drm_mode(out.get("drm_mode"), strict=False)
    out["audio_lang"] = normalize_media_lang_list(out.get("audio_lang"), allow_off=False)
    out["sub_lang"] = normalize_media_lang_list(out.get("sub_lang"), allow_off=True)
    out["jellyfin_audio_lang"] = normalize_media_lang_list(
        out.get("jellyfin_audio_lang"), allow_off=False
    )
    out["jellyfin_sub_lang"] = normalize_media_lang_list(
        out.get("jellyfin_sub_lang"), allow_off=True
    )
    out["jellyfin_cast_watch_attribution"] = normalize_jellyfin_cast_watch_attribution(
        out.get("jellyfin_cast_watch_attribution")
    )
    for flag_key, flag_default in (
        ("cec_enabled", False),
        ("tv_takeover_enabled", True),
        ("tv_remote_enabled", False),
        ("tv_pause_on_input_change", True),
        ("tv_auto_resume_on_return", False),
    ):
        if flag_key in out:
            out[flag_key] = normalize_flag_str_01(out.get(flag_key), default=flag_default)
    return out


def build_runtime_config_updates(
    settings: Mapping[str, object],
    *,
    keys: AbstractSet[str] | None = None,
    current_snapshot: SettingsSnapshot | None = None,
) -> dict[str, str]:
    """Build the settings-bus key/value updates for startup or ``POST /settings``.

    When ``keys is None`` (startup sync), every setting present in ``settings``
    with a bus projector is projected. When ``keys`` is provided (runtime
    ``POST /settings``), only the requested keys and their coupled bus fields
    are projected.
    """
    if not isinstance(settings, Mapping):
        return {}
    is_startup = keys is None
    snap = current_snapshot if current_snapshot is not None else runtime_config.snapshot()
    updates: dict[str, str] = {}

    if is_startup:
        active_keys = set(settings.keys())
        # Always sanitize cookie path on startup so an unsafe env/persisted value cannot survive.
        if "youtube_cookies_path" not in active_keys:
            existing_cookie = str(snap.raw("RELAYTV_YTDLP_COOKIES") or "").strip()
            if not existing_cookie or not is_allowed_youtube_cookies_path(existing_cookie):
                updates["RELAYTV_YTDLP_COOKIES"] = ""
    else:
        active_keys = set(keys)

    for key in active_keys:
        spec = SETTING_SPECS.get(key)
        if spec is None or spec.bus_projector is None:
            continue
        updates.update(spec.bus_projector(settings.get(key), settings, is_startup))

    # Coupled projections spanning multiple settings keys:
    # 1. Invidious toggle + base URL always update as a pair during runtime apply.
    if (not is_startup) and active_keys.intersection(
        {"youtube_use_invidious", "youtube_invidious_base"}
    ):
        updates["USE_INVIDIOUS"] = "true" if bool(settings.get("youtube_use_invidious")) else "false"
        updates["INVIDIOUS_BASE"] = str(settings.get("youtube_invidious_base") or "").strip()

    # 2. quality_mode + ytdlp_format -> YTDLP_FORMAT
    if is_startup:
        has_ytdlp_fmt = "ytdlp_format" in settings and settings.get("ytdlp_format") is not None
        has_qmode = "quality_mode" in settings and settings.get("quality_mode") is not None
        if has_ytdlp_fmt or has_qmode:
            qmode = str(settings.get("quality_mode") or "").strip().lower()
            if qmode in ("auto", "auto_profile", "profile"):
                if not (snap.raw("YTDLP_FORMAT") or "").strip():
                    updates["YTDLP_FORMAT"] = ""
            elif has_ytdlp_fmt:
                updates["YTDLP_FORMAT"] = str(settings.get("ytdlp_format") or "").strip()
    elif active_keys.intersection({"ytdlp_format", "quality_mode"}):
        if "quality_mode" in active_keys:
            qmode = str(settings.get("quality_mode") or "").strip().lower()
        elif "ytdlp_format" in active_keys:
            qmode = "manual"
        else:
            qmode = (
                str(settings.get("quality_mode") or snap.raw("RELAYTV_QUALITY_MODE") or "")
                .strip()
                .lower()
            )
        if qmode in ("auto", "auto_profile", "profile"):
            updates["YTDLP_FORMAT"] = ""
        elif settings.get("ytdlp_format") is not None:
            updates["YTDLP_FORMAT"] = str(settings.get("ytdlp_format") or "").strip()

    # 3. Seerr request mode stays consistent with seerr_shared_requests_enabled.
    if is_startup and "seerr_shared_requests_enabled" in active_keys and "seerr_request_mode" not in active_keys:
        updates["RELAYTV_SEERR_REQUEST_MODE"] = normalize_seerr_request_mode(
            settings.get("seerr_request_mode"),
            shared_requests_enabled=bool(settings.get("seerr_shared_requests_enabled")),
        )

    # 4. Touching any core Jellyfin key during runtime apply enables auth mode.
    if (not is_startup) and active_keys.intersection(JELLYFIN_CORE_AUTH_KEYS):
        updates["RELAYTV_JELLYFIN_AUTH_ENABLED"] = "1"

    return updates


def sync_runtime_config_from_settings(
    settings: Mapping[str, object],
    *,
    keys: AbstractSet[str] | None = None,
    config_store: RuntimeConfig | None = None,
) -> dict[str, str]:
    """Project persisted settings onto ``RuntimeConfig`` in one atomic batch."""
    target = config_store if config_store is not None else runtime_config
    updates = build_runtime_config_updates(
        settings,
        keys=keys,
        current_snapshot=target.snapshot(),
    )
    if updates:
        target.update_values(updates)
    return updates
