# SPDX-License-Identifier: GPL-3.0-only
import os
import re
import tempfile

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .. import (
    devices,
    i18n,
    player,
    public_media,
    state,
    upload_store,
    url_boundary,
    video_profile,
    ytdlp_update,
)
from ..config import (
    JELLYFIN_CAST_WATCH_ATTRIBUTION_MODES,
    SEERR_REQUEST_MODES,
    normalize_drm_connector,
    normalize_drm_mode,
    normalize_jellyfin_cast_watch_attribution,
    normalize_media_lang_list,
    normalize_seerr_request_mode,
    normalize_video_mode,
    runtime_config,
)
from ..debug import get_logger
from ..integrations import jellyfin_receiver, plex_auth, seerr_sessions
from ..integrations.seerr_client import normalize_server_url


router = APIRouter()
logger = get_logger("routes.settings")


class SettingsReq(BaseModel):
    device_name: str | None = None
    locale: str | None = None
    clock_format: str | None = None
    video_mode: str | None = None
    drm_connector: str | None = None
    drm_mode: str | None = None
    audio_device: str | None = None
    quality_mode: str | None = None
    quality_cap: str | None = None
    ytdlp_format: str | None = None
    youtube_cookies_path: str | None = None
    youtube_use_invidious: bool | None = None
    youtube_invidious_base: str | None = None
    ytdlp_auto_update_enabled: bool | None = None
    audio_lang: str | None = None
    sub_lang: str | None = None
    cec_enabled: str | None = None
    tv_takeover_enabled: str | None = None
    tv_pause_on_input_change: str | None = None
    tv_auto_resume_on_return: str | None = None
    volume: float | None = None
    idle_dashboard_enabled: bool | None = None
    idle_notifications_enabled: bool | None = None
    idle_qr_enabled: bool | None = None
    idle_qr_size: int | None = None
    idle_panels: dict[str, dict] | None = None
    weather: dict | None = None
    uploads: dict | None = None
    iptv_enabled: bool | None = None
    jellyfin_enabled: bool | None = None
    jellyfin_server_url: str | None = None
    jellyfin_api_key: str | None = None
    jellyfin_auth_mode: str | None = None
    jellyfin_username: str | None = None
    jellyfin_password: str | None = None
    jellyfin_user_id: str | None = None
    jellyfin_audio_lang: str | None = None
    jellyfin_sub_lang: str | None = None
    jellyfin_playback_mode: str | None = None
    jellyfin_cast_watch_attribution: str | None = None
    jellyfin_server_type: str | None = None
    plex_enabled: bool | None = None
    plex_server_machine_id: str | None = None
    plex_playback_mode: str | None = None
    plex_max_bitrate: int | None = None
    seerr_enabled: bool | None = None
    seerr_server_url: str | None = None
    seerr_api_key: str | None = None
    seerr_api_key_clear: bool = False
    seerr_shared_requests_enabled: bool | None = None
    seerr_request_mode: str | None = None
    seerr_request_user_id: int | None = None
    apply_now: bool = False


class YouTubeCookiesUploadReq(BaseModel):
    cookies_text: str
    filename: str | None = None


def _settings_for_client(raw: dict | None) -> dict:
    """Return a UI-safe settings view without exposing secret values."""
    out = dict(raw or {})
    has_jf_pw = bool(str(out.get("jellyfin_password") or "").strip())
    has_seerr_key = bool(str(out.get("seerr_api_key") or "").strip())
    has_jf_api_key = bool(str(out.get("jellyfin_api_key") or "").strip())
    yt_cookie_path = str(out.get("youtube_cookies_path") or "").strip()
    has_yt_cookies = bool(yt_cookie_path) and os.path.exists(yt_cookie_path)
    out["jellyfin_password"] = ""
    out["jellyfin_api_key"] = ""
    out["jellyfin_password_configured"] = has_jf_pw
    out["seerr_api_key"] = ""
    out["seerr_api_key_configured"] = has_seerr_key
    out["jellyfin_api_key_configured"] = has_jf_api_key
    out["youtube_cookies_path"] = ""
    out["youtube_cookies_configured"] = has_yt_cookies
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
        shared_requests_enabled=out["seerr_shared_requests_enabled"],
    )
    out["seerr_request_mode"] = request_mode
    out["seerr_shared_requests_enabled"] = request_mode == "shared_admin"
    out["locale"] = i18n.normalize_locale_setting(out.get("locale"))
    out["clock_format"] = i18n.normalize_clock_format(out.get("clock_format"))
    out["video_mode"] = normalize_video_mode(out.get("video_mode"), strict=False)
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
    return out


def _settings_flag(value: object, default: bool = False) -> bool:
    if value is None:
        return bool(default)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _sync_upload_env_from_settings(updated: dict | None) -> None:
    payload = updated if isinstance(updated, dict) else {}
    uploads = payload.get("uploads") if isinstance(payload.get("uploads"), dict) else {}
    try:
        max_size_gb = float(uploads.get("max_size_gb", 5.0))
    except Exception:
        max_size_gb = 5.0
    try:
        retention_hours = int(uploads.get("retention_hours", 24))
    except Exception:
        retention_hours = 24
    runtime_config.set_value(
        "RELAYTV_UPLOAD_MAX_SIZE_GB", str(max(0.25, min(500.0, round(max_size_gb, 2))))
    )
    runtime_config.set_value(
        "RELAYTV_UPLOAD_RETENTION_HOURS", str(max(1, min(24 * 90, retention_hours)))
    )


def _youtube_cookie_target_path() -> str:
    explicit = str(
        os.getenv("RELAYTV_YTDLP_COOKIES_UPLOAD_PATH") or os.getenv("YTDLP_COOKIES") or ""
    ).strip()
    if explicit:
        return explicit
    state_dir = str(getattr(state, "STATE_DIR", "/data") or "/data").strip() or "/data"
    return os.path.join(state_dir, "cookies.txt")


def is_allowed_youtube_cookies_path(value: object) -> bool:
    raw = str(value or "").strip()
    if not raw:
        return True
    if "\x00" in raw or "\n" in raw or "\r" in raw:
        return False
    norm = os.path.normpath(raw)
    if not os.path.isabs(norm):
        return False
    if ".." in raw.replace("\\", "/").split("/"):
        return False
    allowed_files: set[str] = set()
    for candidate in (
        _youtube_cookie_target_path(),
        os.getenv("RELAYTV_YTDLP_COOKIES_UPLOAD_PATH") or "",
        os.getenv("YTDLP_COOKIES") or "",
        "/data/cookies.txt",
    ):
        cand = str(candidate or "").strip()
        if cand:
            allowed_files.add(os.path.abspath(cand))
            allowed_files.add(os.path.realpath(cand))
    abs_raw = os.path.abspath(raw)
    real_raw = os.path.realpath(raw)
    if abs_raw in allowed_files and real_raw in allowed_files:
        return True
    if not real_raw.lower().endswith((".txt", ".cookies")):
        return False
    allowed_roots = [
        os.path.realpath(str(getattr(state, "STATE_DIR", "/data") or "/data")),
        os.path.realpath("/data"),
    ]
    for root in allowed_roots:
        if not root:
            continue
        try:
            if os.path.commonpath([real_raw, root]) == root and real_raw != root:
                return True
        except ValueError:
            continue
    return False


def _validate_netscape_cookies_text(normalized: str) -> None:
    if "\x00" in normalized:
        raise HTTPException(status_code=400, detail="cookies_text contains invalid null bytes")
    cookie_rows = 0
    for raw_line in normalized.split("\n"):
        stripped = raw_line.strip()
        if not stripped:
            continue
        line = raw_line
        if stripped.startswith("#HttpOnly_"):
            line = stripped[len("#HttpOnly_") :]
        elif stripped.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) != 7:
            raise HTTPException(
                status_code=400,
                detail="cookies.txt must be in Netscape format (7 tab-separated columns per row)",
            )
        domain, include_subdomains, path_val, secure_flag, expiry, name, _value = parts
        if (
            not domain.strip()
            or any(ch.isspace() for ch in domain.strip())
            or include_subdomains.strip().upper() not in {"TRUE", "FALSE"}
            or not path_val.startswith("/")
            or secure_flag.strip().upper() not in {"TRUE", "FALSE"}
            or not name.strip()
        ):
            raise HTTPException(
                status_code=400,
                detail="cookies.txt must be in Netscape format (invalid cookie row fields)",
            )
        try:
            if int(expiry.strip()) < 0:
                raise ValueError("negative expiry")
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail="cookies.txt must be in Netscape format (invalid cookie expiration)",
            ) from None
        cookie_rows += 1
    if cookie_rows == 0:
        raise HTTPException(
            status_code=400,
            detail="cookies.txt must contain at least one Netscape cookie row",
        )


def _server_origin(value: object) -> tuple[str, str, int] | None:
    parsed = url_boundary.parse_url(value)
    if parsed is None or parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
    return parsed.scheme, parsed.hostname, port


def clear_repointed_receiver_credentials(
    new_server_url: str, *, clear_api_key: bool = True
) -> bool:
    """Clear stored receiver credentials when repointed to a different server origin."""
    settings_snapshot: dict[str, object] = {}
    try:
        raw_settings = state.get_settings() if hasattr(state, "get_settings") else {}
        if isinstance(raw_settings, dict):
            settings_snapshot = raw_settings
    except Exception:
        settings_snapshot = {}
    try:
        prev_status_url = str((jellyfin_receiver.status() or {}).get("server_url") or "").strip()
    except Exception:
        prev_status_url = ""
    prev_url = (
        prev_status_url
        or str(settings_snapshot.get("jellyfin_server_url") or "").strip()
        or str(runtime_config.snapshot().raw("RELAYTV_JELLYFIN_SERVER_URL") or "").strip()
    )
    if not prev_url or _server_origin(prev_url) == _server_origin(new_server_url):
        return False
    runtime_config.set_value("RELAYTV_JELLYFIN_USERNAME", "")
    runtime_config.set_value("RELAYTV_JELLYFIN_PASSWORD", "")
    runtime_config.set_value("RELAYTV_JELLYFIN_USER_ID", "")
    if clear_api_key:
        runtime_config.set_value("RELAYTV_JELLYFIN_API_KEY", "")
    if hasattr(state, "update_settings"):
        try:
            clear_patch: dict[str, object] = {
                "jellyfin_username": "",
                "jellyfin_password": "",
                "jellyfin_user_id": "",
            }
            if clear_api_key:
                clear_patch["jellyfin_api_key"] = ""
            state.update_settings(clear_patch)
        except Exception:
            pass
    return True


def _validate_configured_server_url(value: object, *, label: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    parsed = url_boundary.parse_url(raw)
    if parsed is None or parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise HTTPException(status_code=400, detail=f"{label} must be a valid http or https URL")
    if parsed.username or parsed.password:
        raise HTTPException(status_code=400, detail=f"{label} must not contain credentials")
    if parsed.query or parsed.fragment:
        raise HTTPException(
            status_code=400, detail=f"{label} must not contain a query or fragment"
        )
    if url_boundary.is_forbidden_ip_literal(
        parsed.hostname
    ) or url_boundary.has_forbidden_resolved_address(parsed.hostname):
        raise HTTPException(status_code=400, detail=f"{label} targets a forbidden address")
    path = parsed.path.rstrip("/")
    return f"{parsed.scheme}://{parsed.netloc}{path}"


def _normalize_invidious_base(value: object) -> str:
    base = str(value or "").strip()
    if not base:
        return ""
    base = base.rstrip("/")
    if not re.match(r"^https?://", base, flags=re.IGNORECASE):
        return ""
    parsed = url_boundary.parse_url(base)
    if (
        parsed is None
        or parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or url_boundary.is_forbidden_ip_literal(parsed.hostname)
        or url_boundary.has_forbidden_resolved_address(parsed.hostname)
    ):
        return ""
    path = parsed.path.rstrip("/")
    return f"{parsed.scheme}://{parsed.netloc}{path}"


def _sync_idle_visual_surfaces_after_settings() -> None:
    from . import (
        _sync_idle_visual_surfaces_after_settings as sync_idle_visual_surfaces_after_settings,
    )

    sync_idle_visual_surfaces_after_settings()


@router.get("/settings")
def get_settings():
    raw = state.get_settings() if hasattr(state, "get_settings") else {}
    return _settings_for_client(raw)


@router.post("/settings/youtube/cookies")
def upload_youtube_cookies(req: YouTubeCookiesUploadReq):
    text = str(req.cookies_text or "")
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        raise HTTPException(status_code=400, detail="cookies_text is empty")
    if len(normalized.encode("utf-8")) > (3 * 1024 * 1024):
        raise HTTPException(status_code=400, detail="cookies_text too large (max 3MB)")

    _validate_netscape_cookies_text(normalized)

    target = _youtube_cookie_target_path()
    if not target or not is_allowed_youtube_cookies_path(target):
        raise HTTPException(status_code=400, detail="No youtube cookies target path configured")
    tmp_path = ""
    try:
        parent = os.path.dirname(target) or "."
        os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".cookies-", suffix=".tmp", dir=parent)
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(normalized)
            if not normalized.endswith("\n"):
                f.write("\n")
        os.replace(tmp_path, target)
        tmp_path = ""
    except OSError as exc:
        logger.warning("youtube_cookies_write_failed error=%s", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Failed writing cookies file") from None
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    updated = (
        state.update_settings({"youtube_cookies_path": target})
        if hasattr(state, "update_settings")
        else {"youtube_cookies_path": target}
    )
    runtime_config.set_value("RELAYTV_YTDLP_COOKIES", target)
    return {
        "ok": True,
        "settings": _settings_for_client(updated),
    }


@router.post("/settings/youtube/cookies/clear")
def clear_youtube_cookies():
    target = _youtube_cookie_target_path()
    if target and is_allowed_youtube_cookies_path(target):
        try:
            os.unlink(target)
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning("youtube_cookies_clear_unlink_failed error=%s", type(exc).__name__)
    updated = (
        state.update_settings({"youtube_cookies_path": ""})
        if hasattr(state, "update_settings")
        else {"youtube_cookies_path": ""}
    )
    runtime_config.set_value("RELAYTV_YTDLP_COOKIES", "")
    return {
        "ok": True,
        "settings": _settings_for_client(updated),
    }


PLEX_SETTING_KEYS = {
    "plex_enabled",
    "plex_server_machine_id",
    "plex_playback_mode",
    "plex_max_bitrate",
}

UNIVERSAL_PLAYBACK_RESTART_KEYS = {
    "video_mode",
    "drm_connector",
    "drm_mode",
    "volume",
    "audio_device",
    "audio_lang",
    "sub_lang",
    "quality_mode",
    "quality_cap",
    "ytdlp_format",
}

JELLYFIN_PLAYBACK_RESTART_KEYS = {
    "jellyfin_enabled",
    "jellyfin_server_url",
    "jellyfin_api_key",
    "jellyfin_auth_mode",
    "jellyfin_username",
    "jellyfin_password",
    "jellyfin_playback_mode",
    "jellyfin_audio_lang",
    "jellyfin_sub_lang",
}

DIRECT_STREAM_RESTART_KEYS = {
    "youtube_use_invidious",
    "youtube_invidious_base",
    "youtube_cookies_path",
}


def _should_restart_active_playback(
    requested_keys: set[str],
    *,
    apply_now: bool,
    sess_state: str,
    now_playing: object,
) -> bool:
    if (
        not apply_now
        or sess_state not in ("playing", "paused")
        or not isinstance(now_playing, dict)
        or not requested_keys
    ):
        return False
    active_provider = str(now_playing.get("provider") or "").strip().lower()
    if requested_keys.intersection(UNIVERSAL_PLAYBACK_RESTART_KEYS):
        return True
    if active_provider == "plex" and requested_keys.intersection(PLEX_SETTING_KEYS):
        return True
    if active_provider in {"jellyfin", "emby"} and requested_keys.intersection(
        JELLYFIN_PLAYBACK_RESTART_KEYS
    ):
        return True
    if active_provider not in {
        "jellyfin",
        "emby",
        "plex",
        "iptv",
        "upload",
    } and requested_keys.intersection(DIRECT_STREAM_RESTART_KEYS):
        return True
    return False


@router.post("/settings")
def update_settings(req: SettingsReq):
    requested_fields = getattr(req, "model_fields_set", None)
    if requested_fields is None:
        requested_fields = getattr(req, "__fields_set__", set())
    requested = set(requested_fields)
    if requested.intersection(PLEX_SETTING_KEYS):
        with plex_auth.PLEX_LIFECYCLE_LOCK:
            if req.plex_enabled is False and plex_auth.playback_active():
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "plex_playback_active",
                        "message": "Stop Plex playback before disabling Plex",
                    },
                )
            return _update_settings(req)
    return _update_settings(req)


def _update_settings(req: SettingsReq):
    if hasattr(req, "model_dump"):
        patch = req.model_dump(exclude_unset=True)
    else:
        patch = req.dict(exclude_unset=True)
    apply_now = bool(patch.pop("apply_now", False))
    existing = state.get_settings() if hasattr(state, "get_settings") else {}
    clear_seerr_key = bool(patch.pop("seerr_api_key_clear", False))
    if "seerr_api_key" in patch:
        seerr_key = str(patch.get("seerr_api_key") or "").strip()
        if seerr_key:
            patch["seerr_api_key"] = seerr_key
        elif clear_seerr_key:
            patch["seerr_api_key"] = ""
        else:
            patch.pop("seerr_api_key", None)
    elif clear_seerr_key:
        patch["seerr_api_key"] = ""
    requested_keys = set(patch.keys())
    # Backward compatibility for API clients written before the explicit mode:
    # submitting a non-empty API key historically meant shared cast behavior.
    if "jellyfin_api_key" in requested_keys and "jellyfin_auth_mode" not in requested_keys:
        if str(patch.get("jellyfin_api_key") or "").strip():
            patch["jellyfin_auth_mode"] = "shared_api_key"
            requested_keys.add("jellyfin_auth_mode")
    if "jellyfin_auth_mode" in requested_keys:
        auth_mode = str(patch.get("jellyfin_auth_mode") or "").strip().lower()
        if auth_mode not in {"shared_api_key", "user_login"}:
            raise HTTPException(status_code=400, detail="Invalid Jellyfin authentication mode")
        patch["jellyfin_auth_mode"] = auth_mode
    if "jellyfin_cast_watch_attribution" in requested_keys:
        attr_mode = str(patch.get("jellyfin_cast_watch_attribution") or "").strip().lower()
        if attr_mode not in JELLYFIN_CAST_WATCH_ATTRIBUTION_MODES:
            raise HTTPException(
                status_code=400, detail="Invalid Jellyfin cast watch attribution mode"
            )
        patch["jellyfin_cast_watch_attribution"] = attr_mode
    if "youtube_cookies_path" in requested_keys:
        candidate_cookie_path = str(patch.get("youtube_cookies_path") or "").strip()
        if not is_allowed_youtube_cookies_path(candidate_cookie_path):
            raise HTTPException(status_code=400, detail="Invalid youtube_cookies_path")
        patch["youtube_cookies_path"] = candidate_cookie_path
    if "jellyfin_server_url" in requested_keys:
        patch["jellyfin_server_url"] = _validate_configured_server_url(
            patch.get("jellyfin_server_url"),
            label="Jellyfin server URL",
        )
        old_jf_url = str((existing or {}).get("jellyfin_server_url") or "").strip()
        if old_jf_url and _server_origin(old_jf_url) != _server_origin(
            patch["jellyfin_server_url"]
        ):
            if "jellyfin_api_key" not in requested_keys and (existing or {}).get(
                "jellyfin_api_key"
            ):
                patch["jellyfin_api_key"] = ""
                requested_keys.add("jellyfin_api_key")
            if "jellyfin_password" not in requested_keys and (existing or {}).get(
                "jellyfin_password"
            ):
                patch["jellyfin_password"] = ""
                requested_keys.add("jellyfin_password")
    if "seerr_server_url" in requested_keys:
        try:
            normalized_seerr_url = normalize_server_url(patch.get("seerr_server_url"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        if normalized_seerr_url:
            _validate_configured_server_url(normalized_seerr_url, label="Seerr server URL")
        patch["seerr_server_url"] = normalized_seerr_url
        old_seerr_url = str((existing or {}).get("seerr_server_url") or "").strip()
        if old_seerr_url and _server_origin(old_seerr_url) != _server_origin(normalized_seerr_url):
            if "seerr_api_key" not in requested_keys and (existing or {}).get("seerr_api_key"):
                patch["seerr_api_key"] = ""
                requested_keys.add("seerr_api_key")
    candidate_seerr_enabled = bool(
        patch.get("seerr_enabled", (existing or {}).get("seerr_enabled", False))
    )
    candidate_seerr_url = str(
        patch.get("seerr_server_url", (existing or {}).get("seerr_server_url", "")) or ""
    ).strip()
    if candidate_seerr_enabled and not candidate_seerr_url:
        raise HTTPException(
            status_code=400,
            detail="Seerr server URL is required when the integration is enabled",
        )
    if "seerr_request_user_id" in requested_keys:
        user_id = patch.get("seerr_request_user_id")
        if user_id is not None and int(user_id) <= 0:
            raise HTTPException(status_code=400, detail="Seerr request user must be positive")
    if "seerr_request_mode" in requested_keys:
        request_mode = str(patch.get("seerr_request_mode") or "").strip().lower()
        if request_mode not in SEERR_REQUEST_MODES:
            raise HTTPException(status_code=400, detail="Invalid Seerr request identity mode")
        patch["seerr_request_mode"] = request_mode
        patch["seerr_shared_requests_enabled"] = request_mode == "shared_admin"
        requested_keys.add("seerr_shared_requests_enabled")
    elif "seerr_shared_requests_enabled" in requested_keys:
        patch["seerr_request_mode"] = (
            "shared_admin" if bool(patch.get("seerr_shared_requests_enabled")) else "disabled"
        )
        requested_keys.add("seerr_request_mode")
    candidate_invidious_base = _normalize_invidious_base(
        patch.get("youtube_invidious_base", (existing or {}).get("youtube_invidious_base", ""))
    )
    if "youtube_invidious_base" in requested_keys:
        patch["youtube_invidious_base"] = candidate_invidious_base
    candidate_use_invidious = bool(
        patch.get("youtube_use_invidious", (existing or {}).get("youtube_use_invidious"))
    )
    if candidate_use_invidious and not candidate_invidious_base:
        raise HTTPException(
            status_code=400,
            detail="YouTube Invidious server is required when Invidious mode is enabled",
        )
    if "locale" in requested_keys:
        patch["locale"] = i18n.normalize_locale_setting(patch.get("locale"))
    if "clock_format" in requested_keys:
        patch["clock_format"] = i18n.normalize_clock_format(patch.get("clock_format"))
    if "video_mode" in requested_keys and patch.get("video_mode") is not None:
        try:
            patch["video_mode"] = normalize_video_mode(patch.get("video_mode"), strict=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
    if "drm_connector" in requested_keys and patch.get("drm_connector") is not None:
        try:
            patch["drm_connector"] = normalize_drm_connector(
                patch.get("drm_connector"), strict=True
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
    if "drm_mode" in requested_keys and patch.get("drm_mode") is not None:
        try:
            patch["drm_mode"] = normalize_drm_mode(patch.get("drm_mode"), strict=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
    if "audio_lang" in requested_keys:
        patch["audio_lang"] = normalize_media_lang_list(patch.get("audio_lang"), allow_off=False)
    if "sub_lang" in requested_keys:
        patch["sub_lang"] = normalize_media_lang_list(patch.get("sub_lang"), allow_off=True)
    if "jellyfin_audio_lang" in requested_keys:
        patch["jellyfin_audio_lang"] = normalize_media_lang_list(
            patch.get("jellyfin_audio_lang"), allow_off=False
        )
    if "jellyfin_sub_lang" in requested_keys:
        patch["jellyfin_sub_lang"] = normalize_media_lang_list(
            patch.get("jellyfin_sub_lang"), allow_off=True
        )

    updated = state.update_settings(patch) if hasattr(state, "update_settings") else patch
    previous_seerr_identity = (
        bool((existing or {}).get("seerr_enabled")),
        str((existing or {}).get("seerr_server_url") or "").strip(),
        str((existing or {}).get("seerr_request_mode") or "disabled").strip(),
    )
    updated_seerr_identity = (
        bool(updated.get("seerr_enabled")),
        str(updated.get("seerr_server_url") or "").strip(),
        str(updated.get("seerr_request_mode") or "disabled").strip(),
    )
    if previous_seerr_identity != updated_seerr_identity:
        seerr_sessions.retire_all()
    if "quality_mode" in requested_keys and updated.get("quality_mode") is not None:
        runtime_config.set_value(
            "RELAYTV_QUALITY_MODE", str(updated.get("quality_mode") or "").strip()
        )
    if "quality_cap" in requested_keys and updated.get("quality_cap") is not None:
        runtime_config.set_value(
            "RELAYTV_QUALITY_CAP", str(updated.get("quality_cap") or "").strip()
        )
    if requested_keys.intersection({"ytdlp_format", "quality_mode"}):
        if "quality_mode" in requested_keys:
            qmode = str(updated.get("quality_mode") or "").strip().lower()
        elif "ytdlp_format" in requested_keys:
            qmode = "manual"
        else:
            qmode = (
                str(
                    updated.get("quality_mode")
                    or runtime_config.snapshot().raw("RELAYTV_QUALITY_MODE")
                    or ""
                )
                .strip()
                .lower()
            )
        if qmode in ("auto", "auto_profile", "profile"):
            runtime_config.set_value("YTDLP_FORMAT", "")
        elif updated.get("ytdlp_format") is not None:
            runtime_config.set_value("YTDLP_FORMAT", str(updated.get("ytdlp_format") or ""))
    if "youtube_cookies_path" in requested_keys and updated.get("youtube_cookies_path") is not None:
        runtime_config.set_value(
            "RELAYTV_YTDLP_COOKIES", str(updated.get("youtube_cookies_path") or "").strip()
        )
    if requested_keys.intersection({"youtube_use_invidious", "youtube_invidious_base"}):
        use_invid = bool(updated.get("youtube_use_invidious"))
        invid_base = str(updated.get("youtube_invidious_base") or "").strip()
        runtime_config.set_value("USE_INVIDIOUS", "true" if use_invid else "false")
        runtime_config.set_value("INVIDIOUS_BASE", invid_base)
    if (
        "ytdlp_auto_update_enabled" in requested_keys
        and updated.get("ytdlp_auto_update_enabled") is not None
    ):
        auto_update_on = bool(updated.get("ytdlp_auto_update_enabled"))
        was_on = ytdlp_update.enabled()
        runtime_config.set_value("RELAYTV_YTDLP_AUTO_UPDATE", "1" if auto_update_on else "0")
        if auto_update_on and not was_on:
            try:
                ytdlp_update.kick_async(force=True)
            except Exception as exc:
                logger.warning("ytdlp_auto_update_kick_failed error=%s", exc)
    if "uploads" in requested_keys:
        _sync_upload_env_from_settings(updated)
        upload_store.cleanup_uploads(updated)
    if "audio_device" in requested_keys and updated.get("audio_device") is not None:
        configured_audio = str(updated.get("audio_device") or "").strip()
        if not configured_audio:
            runtime_config.set_value("MPV_AUDIO_DEVICE", "")
        else:
            runtime_config.set_value("MPV_AUDIO_DEVICE", configured_audio)
    if "video_mode" in requested_keys and updated.get("video_mode") is not None:
        runtime_config.set_value(
            "RELAYTV_VIDEO_MODE", normalize_video_mode(updated.get("video_mode"), strict=False)
        )
    if "device_name" in requested_keys and updated.get("device_name") is not None:
        clean_name = str(updated.get("device_name") or "RelayTV")
        runtime_config.set_value("RELAYTV_DEVICE_NAME", clean_name)
        runtime_config.set_value("RELAYTV_JELLYFIN_DEVICE_NAME", clean_name)
        runtime_config.set_value("RELAYTV_JELLYFIN_CLIENT_NAME", clean_name)
    if "locale" in requested_keys and updated.get("locale") is not None:
        runtime_config.set_value(
            "RELAYTV_LOCALE", i18n.normalize_locale_setting(updated.get("locale"))
        )
    if "clock_format" in requested_keys and updated.get("clock_format") is not None:
        runtime_config.set_value(
            "RELAYTV_CLOCK_FORMAT", i18n.normalize_clock_format(updated.get("clock_format"))
        )
    if "drm_connector" in requested_keys and updated.get("drm_connector") is not None:
        runtime_config.set_value(
            "RELAYTV_DRM_CONNECTOR",
            normalize_drm_connector(updated.get("drm_connector"), strict=False),
        )
    if "drm_mode" in requested_keys and updated.get("drm_mode") is not None:
        runtime_config.set_value(
            "RELAYTV_DRM_MODE",
            normalize_drm_mode(updated.get("drm_mode"), strict=False),
        )
    if "drm_connector" in requested_keys or "drm_mode" in requested_keys:
        for mod in (video_profile, devices):
            inv = getattr(mod, "invalidate_cache", None)
            if callable(inv):
                try:
                    inv()
                except Exception:
                    pass
        if not callable(getattr(video_profile, "invalidate_cache", None)) and hasattr(
            video_profile, "_CACHE_LOCK"
        ):
            try:
                with video_profile._CACHE_LOCK:
                    video_profile._CACHE_PROFILE = None
                    video_profile._CACHE_TS = 0.0
            except Exception:
                pass
    if "audio_lang" in requested_keys and updated.get("audio_lang") is not None:
        runtime_config.set_value(
            "RELAYTV_AUDIO_LANG",
            normalize_media_lang_list(updated.get("audio_lang"), allow_off=False),
        )
    if "sub_lang" in requested_keys and updated.get("sub_lang") is not None:
        runtime_config.set_value(
            "RELAYTV_SUB_LANG",
            normalize_media_lang_list(updated.get("sub_lang"), allow_off=True),
        )
    if "cec_enabled" in requested_keys and updated.get("cec_enabled") is not None:
        cec_on = _settings_flag(updated.get("cec_enabled"))
        runtime_config.set_value("RELAYTV_CEC", "1" if cec_on else "0")
        runtime_config.set_value("RELAYTV_CEC_ENABLED", "1" if cec_on else "0")
        try:
            if cec_on:
                player.start_cec_monitor()
            else:
                player.stop_cec_monitor()
        except Exception as exc:
            logger.warning("cec_monitor_settings_apply_failed error=%s", exc)
    if (
        "idle_dashboard_enabled" in requested_keys
        and updated.get("idle_dashboard_enabled") is not None
    ):
        runtime_config.set_value(
            "RELAYTV_IDLE_DASHBOARD_ENABLED",
            "1" if bool(updated.get("idle_dashboard_enabled")) else "0",
        )
    if (
        "idle_notifications_enabled" in requested_keys
        and updated.get("idle_notifications_enabled") is not None
    ):
        runtime_config.set_value(
            "RELAYTV_IDLE_NOTIFICATIONS_ENABLED",
            "1" if bool(updated.get("idle_notifications_enabled")) else "0",
        )
    if "idle_qr_enabled" in requested_keys and updated.get("idle_qr_enabled") is not None:
        runtime_config.set_value(
            "RELAYTV_IDLE_QR_ENABLED", "1" if bool(updated.get("idle_qr_enabled")) else "0"
        )
    if "idle_qr_size" in requested_keys and updated.get("idle_qr_size") is not None:
        runtime_config.set_value("RELAYTV_IDLE_QR_SIZE", str(int(updated.get("idle_qr_size"))))
    if "jellyfin_enabled" in requested_keys and updated.get("jellyfin_enabled") is not None:
        runtime_config.set_value(
            "RELAYTV_JELLYFIN_ENABLED", "1" if bool(updated.get("jellyfin_enabled")) else "0"
        )
    if "iptv_enabled" in requested_keys and updated.get("iptv_enabled") is not None:
        runtime_config.set_value(
            "RELAYTV_IPTV_ENABLED", "1" if bool(updated.get("iptv_enabled")) else "0"
        )
    if "seerr_enabled" in requested_keys and updated.get("seerr_enabled") is not None:
        runtime_config.set_value(
            "RELAYTV_SEERR_ENABLED", "1" if bool(updated.get("seerr_enabled")) else "0"
        )
    if "seerr_server_url" in requested_keys:
        runtime_config.set_value(
            "RELAYTV_SEERR_SERVER_URL", str(updated.get("seerr_server_url") or "").strip()
        )
    if "seerr_api_key" in requested_keys:
        runtime_config.set_value(
            "RELAYTV_SEERR_API_KEY", str(updated.get("seerr_api_key") or "").strip()
        )
    if "seerr_shared_requests_enabled" in requested_keys:
        runtime_config.set_value(
            "RELAYTV_SEERR_SHARED_REQUESTS_ENABLED",
            "1" if bool(updated.get("seerr_shared_requests_enabled")) else "0",
        )
    if "seerr_request_mode" in requested_keys:
        runtime_config.set_value(
            "RELAYTV_SEERR_REQUEST_MODE",
            str(updated.get("seerr_request_mode") or "disabled").strip(),
        )
    if "seerr_request_user_id" in requested_keys:
        runtime_config.set_value(
            "RELAYTV_SEERR_REQUEST_USER_ID",
            str(updated.get("seerr_request_user_id") or "").strip(),
        )
    if "jellyfin_server_url" in requested_keys and updated.get("jellyfin_server_url") is not None:
        runtime_config.set_value(
            "RELAYTV_JELLYFIN_SERVER_URL", str(updated.get("jellyfin_server_url") or "").strip()
        )
    if "jellyfin_api_key" in requested_keys and updated.get("jellyfin_api_key") is not None:
        runtime_config.set_value(
            "RELAYTV_JELLYFIN_API_KEY", str(updated.get("jellyfin_api_key") or "").strip()
        )
    if "jellyfin_username" in requested_keys and updated.get("jellyfin_username") is not None:
        runtime_config.set_value(
            "RELAYTV_JELLYFIN_USERNAME", str(updated.get("jellyfin_username") or "").strip()
        )
    if "jellyfin_password" in requested_keys and updated.get("jellyfin_password") is not None:
        runtime_config.set_value(
            "RELAYTV_JELLYFIN_PASSWORD", str(updated.get("jellyfin_password") or "").strip()
        )
    if "jellyfin_user_id" in requested_keys and updated.get("jellyfin_user_id") is not None:
        runtime_config.set_value(
            "RELAYTV_JELLYFIN_USER_ID", str(updated.get("jellyfin_user_id") or "").strip()
        )
    if "jellyfin_audio_lang" in requested_keys and updated.get("jellyfin_audio_lang") is not None:
        runtime_config.set_value(
            "RELAYTV_JELLYFIN_AUDIO_LANG",
            normalize_media_lang_list(updated.get("jellyfin_audio_lang"), allow_off=False),
        )
    if "jellyfin_sub_lang" in requested_keys and updated.get("jellyfin_sub_lang") is not None:
        runtime_config.set_value(
            "RELAYTV_JELLYFIN_SUB_LANG",
            normalize_media_lang_list(updated.get("jellyfin_sub_lang"), allow_off=True),
        )
    if (
        "jellyfin_playback_mode" in requested_keys
        and updated.get("jellyfin_playback_mode") is not None
    ):
        runtime_config.set_value(
            "RELAYTV_JELLYFIN_PLAYBACK_MODE",
            str(updated.get("jellyfin_playback_mode") or "auto").strip().lower(),
        )
    if (
        "jellyfin_cast_watch_attribution" in requested_keys
        and updated.get("jellyfin_cast_watch_attribution") is not None
    ):
        runtime_config.set_value(
            "RELAYTV_JELLYFIN_CAST_WATCH_ATTRIBUTION",
            normalize_jellyfin_cast_watch_attribution(
                updated.get("jellyfin_cast_watch_attribution")
            ),
        )
    if "jellyfin_server_type" in requested_keys and updated.get("jellyfin_server_type") is not None:
        runtime_config.set_value(
            "RELAYTV_JELLYFIN_SERVER_TYPE",
            str(updated.get("jellyfin_server_type") or "jellyfin").strip().lower(),
        )
    if requested_keys.intersection(
        {
            "jellyfin_enabled",
            "jellyfin_server_url",
            "jellyfin_api_key",
            "jellyfin_auth_mode",
            "jellyfin_username",
            "jellyfin_password",
        }
    ):
        runtime_config.set_value("RELAYTV_JELLYFIN_AUTH_ENABLED", "1")

    live_applied: list[str] = []
    live_apply_failed: list[str] = []
    if "iptv_enabled" in requested_keys:
        live_applied.append("iptv_enabled")
    if "locale" in requested_keys:
        live_applied.append("locale")
    if "clock_format" in requested_keys:
        live_applied.append("clock_format")
    if "jellyfin_cast_watch_attribution" in requested_keys:
        live_applied.append("jellyfin_cast_watch_attribution")
    live_applied.extend(
        key
        for key in sorted(
            requested_keys.intersection(
                {
                    "seerr_enabled",
                    "seerr_server_url",
                    "seerr_api_key",
                    "seerr_shared_requests_enabled",
                    "seerr_request_mode",
                    "seerr_request_user_id",
                }
            )
        )
        if key not in live_applied
    )
    playing_now = bool(player.is_playing())
    sess_for_apply = str(getattr(state, "SESSION_STATE", "idle") or "idle").strip().lower()
    apply_restart_allowed = _should_restart_active_playback(
        requested_keys,
        apply_now=apply_now,
        sess_state=sess_for_apply,
        now_playing=getattr(state, "NOW_PLAYING", None),
    )
    live_runtime_ready = playing_now or bool(
        getattr(player, "can_apply_live_runtime_settings", lambda: False)()
    )
    if (not apply_restart_allowed) and live_runtime_ready:
        try:
            if "volume" in requested_keys and updated.get("volume") is not None:
                v = max(0.0, min(200.0, float(updated.get("volume"))))
                player.mpv_set("volume", v)
                getattr(player, "note_settings_volume_synced", lambda _v: None)(v)
                live_applied.append("volume")
        except Exception:
            live_apply_failed.append("volume")
        try:
            if "audio_device" in requested_keys and updated.get("audio_device") is not None:
                cur_audio = devices.normalize_audio_device_for_mpv(
                    str(runtime_config.snapshot().raw("MPV_AUDIO_DEVICE") or "").strip()
                )
                if not cur_audio:
                    try:
                        cur_audio = str(
                            getattr(player, "_effective_audio_device", lambda s=None: "")() or ""
                        ).strip()
                    except Exception:
                        cur_audio = ""
                player.mpv_set("audio-device", (cur_audio or "auto"))
                getattr(player, "note_settings_audio_synced", lambda _s=None, _d="": None)(
                    updated, (cur_audio or "auto")
                )
                live_applied.append("audio_device")
        except Exception:
            live_apply_failed.append("audio_device")
    if (not apply_restart_allowed) and playing_now:
        cur_now = getattr(state, "NOW_PLAYING", None)
        is_jf_now = isinstance(cur_now, dict) and str(
            cur_now.get("provider") or ""
        ).strip().lower() in {"jellyfin", "emby"}
        effective_jf_audio_override = normalize_media_lang_list(
            updated.get("jellyfin_audio_lang")
            if "jellyfin_audio_lang" in updated
            else (existing or {}).get("jellyfin_audio_lang"),
            allow_off=False,
        )
        effective_jf_sub_override = normalize_media_lang_list(
            updated.get("jellyfin_sub_lang")
            if "jellyfin_sub_lang" in updated
            else (existing or {}).get("jellyfin_sub_lang"),
            allow_off=True,
        )
        has_explicit_jf_audio = bool(
            is_jf_now
            and str((cur_now or {}).get("jellyfin_audio_stream_index") or "").strip() != ""
        )
        has_explicit_jf_sub = bool(
            is_jf_now
            and str((cur_now or {}).get("jellyfin_subtitle_stream_index") or "").strip() != ""
        )
        try:
            if "audio_lang" in requested_keys and updated.get("audio_lang") is not None:
                cur_audio = normalize_media_lang_list(updated.get("audio_lang"), allow_off=False)
                if not (is_jf_now and effective_jf_audio_override):
                    formatted_audio = getattr(player, "_format_mpv_lang_list", lambda x: x)(
                        cur_audio
                    )
                    player.mpv_set("alang", formatted_audio)
                    if is_jf_now and cur_audio and not has_explicit_jf_audio:
                        try:
                            from ..integrations import jellyfin_service

                            jellyfin_service.try_set_mpv_audio_track(language=cur_audio)
                        except Exception:
                            pass
                live_applied.append("audio_lang")
        except Exception:
            live_apply_failed.append("audio_lang")
        try:
            if "sub_lang" in requested_keys and updated.get("sub_lang") is not None:
                cur_sub = normalize_media_lang_list(updated.get("sub_lang"), allow_off=True)
                if not (is_jf_now and effective_jf_sub_override):
                    sub_off = cur_sub == "off"
                    if sub_off:
                        player.mpv_set("sub-auto", "no")
                        player.mpv_set("slang", "")
                        player.mpv_set("sid", "no")
                    elif not cur_sub:
                        player.mpv_set("slang", "")
                    else:
                        formatted_sub = getattr(player, "_format_mpv_lang_list", lambda x: x)(
                            cur_sub
                        )
                        player.mpv_set("sub-auto", "fuzzy")
                        player.mpv_set("slang", formatted_sub)
                    if is_jf_now and (sub_off or cur_sub) and not has_explicit_jf_sub:
                        try:
                            from ..integrations import jellyfin_service

                            jellyfin_service.try_set_mpv_subtitle_track(
                                language="" if sub_off else cur_sub,
                                off=sub_off,
                            )
                        except Exception:
                            pass
                live_applied.append("sub_lang")
        except Exception:
            live_apply_failed.append("sub_lang")
        try:
            if (
                "jellyfin_audio_lang" in requested_keys
                and updated.get("jellyfin_audio_lang") is not None
            ):
                cur_audio = normalize_media_lang_list(
                    updated.get("jellyfin_audio_lang"), allow_off=False
                )
                if is_jf_now:
                    effective_audio = cur_audio or normalize_media_lang_list(
                        updated.get("audio_lang")
                        if "audio_lang" in updated
                        else (existing or {}).get("audio_lang"),
                        allow_off=False,
                    )
                    formatted_audio = getattr(player, "_format_mpv_lang_list", lambda x: x)(
                        effective_audio
                    )
                    player.mpv_set("alang", formatted_audio)
                    if effective_audio:
                        try:
                            from ..integrations import jellyfin_service

                            jellyfin_service.try_set_mpv_audio_track(language=effective_audio)
                        except Exception:
                            pass
                live_applied.append("jellyfin_audio_lang")
        except Exception:
            live_apply_failed.append("jellyfin_audio_lang")
        try:
            if (
                "jellyfin_sub_lang" in requested_keys
                and updated.get("jellyfin_sub_lang") is not None
            ):
                cur_sub = normalize_media_lang_list(
                    updated.get("jellyfin_sub_lang"), allow_off=True
                )
                if is_jf_now:
                    effective_sub = cur_sub or normalize_media_lang_list(
                        updated.get("sub_lang")
                        if "sub_lang" in updated
                        else (existing or {}).get("sub_lang"),
                        allow_off=True,
                    )
                    sub_off = effective_sub == "off"
                    if sub_off:
                        player.mpv_set("sub-auto", "no")
                        player.mpv_set("slang", "")
                        player.mpv_set("sid", "no")
                    elif effective_sub:
                        formatted_sub = getattr(player, "_format_mpv_lang_list", lambda x: x)(
                            effective_sub
                        )
                        if formatted_sub:
                            player.mpv_set("sub-auto", "fuzzy")
                            player.mpv_set("slang", formatted_sub)
                    if sub_off or effective_sub:
                        try:
                            from ..integrations import jellyfin_service

                            jellyfin_service.try_set_mpv_subtitle_track(
                                language="" if sub_off else effective_sub,
                                off=sub_off,
                            )
                        except Exception:
                            pass
                live_applied.append("jellyfin_sub_lang")
        except Exception:
            live_apply_failed.append("jellyfin_sub_lang")
        try:
            if requested_keys.intersection({"ytdlp_format", "quality_mode", "quality_cap"}):
                fmt_settings = dict(updated or {})
                if "quality_mode" not in fmt_settings and ("ytdlp_format" in requested_keys):
                    fmt_settings["quality_mode"] = "manual"
                cur_fmt = str(
                    getattr(player, "_effective_ytdl_format", lambda s=None: "")(fmt_settings) or ""
                ).strip()
                player.mpv_set("options/ytdl-format", cur_fmt)
                live_applied.append("ytdlp_format")
        except Exception:
            live_apply_failed.append("ytdlp_format")
    if "device_name" in requested_keys and updated.get("device_name") is not None:
        try:
            jellyfin_receiver.set_device_identity(str(updated.get("device_name") or "RelayTV"))
            live_applied.append("device_name")
        except Exception:
            live_apply_failed.append("device_name")
    if "jellyfin_server_type" in requested_keys and updated.get("jellyfin_server_type") is not None:
        try:
            server_type = str(updated.get("jellyfin_server_type") or "jellyfin").strip().lower()
            jellyfin_receiver.set_server_type(server_type)
            live_applied.append("jellyfin_server_type")
        except Exception:
            live_apply_failed.append("jellyfin_server_type")
    jellyfin_setting_keys = {
        "jellyfin_enabled",
        "jellyfin_server_url",
        "jellyfin_api_key",
        "jellyfin_auth_mode",
        "jellyfin_username",
        "jellyfin_password",
    }
    if requested_keys.intersection(jellyfin_setting_keys):
        try:
            jf_enabled = bool(updated.get("jellyfin_enabled"))
            jf_server = str(updated.get("jellyfin_server_url") or "").strip()
            jf_api_key = str(updated.get("jellyfin_api_key") or "").strip()
            jf_auth_mode = str(updated.get("jellyfin_auth_mode") or "user_login").strip()
            jf_user = str(updated.get("jellyfin_username") or "").strip()
            jf_pw = str(updated.get("jellyfin_password") or "").strip()
            jf_device_name = str(updated.get("device_name") or "RelayTV")
            credentials_ready = (
                bool(jf_api_key) if jf_auth_mode == "shared_api_key" else bool(jf_user and jf_pw)
            )
            if jf_enabled and jf_server and credentials_ready:
                jellyfin_receiver.connect(
                    server_url=jf_server,
                    api_key=jf_api_key,
                    auth_mode=jf_auth_mode,
                    device_name=jf_device_name,
                )
                live_applied.extend(
                    k
                    for k in sorted(requested_keys.intersection(jellyfin_setting_keys))
                    if k not in live_applied
                )
            elif jf_enabled and not jf_server:
                jellyfin_receiver.disconnect()
                live_apply_failed.extend(
                    k
                    for k in sorted(requested_keys.intersection(jellyfin_setting_keys))
                    if k not in live_apply_failed
                )
                jellyfin_receiver.mark_error("jellyfin_server_url_required")
            elif jf_enabled and not credentials_ready:
                jellyfin_receiver.disconnect()
                live_apply_failed.extend(
                    k
                    for k in sorted(requested_keys.intersection(jellyfin_setting_keys))
                    if k not in live_apply_failed
                )
                jellyfin_receiver.mark_error("jellyfin_credentials_required")
            else:
                jellyfin_receiver.disconnect()
                live_applied.extend(
                    k
                    for k in sorted(requested_keys.intersection(jellyfin_setting_keys))
                    if k not in live_applied
                )
        except Exception:
            live_apply_failed.extend(
                k
                for k in sorted(requested_keys.intersection(jellyfin_setting_keys))
                if k not in live_apply_failed
            )
    if "jellyfin_user_id" in requested_keys:
        try:
            jellyfin_receiver.refresh_catalog_profile()
            if "jellyfin_user_id" not in live_applied:
                live_applied.append("jellyfin_user_id")
        except Exception:
            if "jellyfin_user_id" not in live_apply_failed:
                live_apply_failed.append("jellyfin_user_id")
    if "jellyfin_playback_mode" in requested_keys and "jellyfin_playback_mode" not in live_applied:
        live_applied.append("jellyfin_playback_mode")
    if (
        "ytdlp_auto_update_enabled" in requested_keys
        and "ytdlp_auto_update_enabled" not in live_applied
    ):
        live_applied.append("ytdlp_auto_update_enabled")
    if requested_keys.intersection({"idle_dashboard_enabled", "idle_notifications_enabled"}):
        idle_keys = sorted(
            requested_keys.intersection({"idle_dashboard_enabled", "idle_notifications_enabled"})
        )
        try:
            _sync_idle_visual_surfaces_after_settings()
            live_applied.extend(k for k in idle_keys if k not in live_applied)
        except Exception:
            live_apply_failed.extend(k for k in idle_keys if k not in live_apply_failed)
    if (
        "cec_enabled" in requested_keys
        and "cec_enabled" not in live_apply_failed
        and "cec_enabled" not in live_applied
    ):
        live_applied.append("cec_enabled")

    now = None
    apply_performed = False
    apply_succeeded = False
    if apply_restart_allowed:
        if hasattr(player, "restart_current"):
            apply_performed = True
            now = player.restart_current()
            apply_succeeded = now is not None

    restart_sensitive_keys = {"video_mode", "drm_connector", "drm_mode"}
    restart_sensitive_pending = (
        [] if apply_performed else sorted(k for k in requested_keys if k in restart_sensitive_keys)
    )
    restart_recommended = (not apply_performed) and playing_now and bool(restart_sensitive_pending)

    return {
        "ok": True,
        "playing": playing_now,
        "apply_now": apply_now,
        "apply_performed": apply_performed,
        "apply_succeeded": apply_succeeded,
        "settings": _settings_for_client(updated),
        "now_playing": public_media.public_media_item(upload_store.annotate_item(now)),
        "live_applied": live_applied,
        "live_apply_failed": live_apply_failed,
        "restart_sensitive_pending": restart_sensitive_pending,
        "restart_recommended": restart_recommended,
    }
