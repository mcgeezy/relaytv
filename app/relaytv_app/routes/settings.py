# SPDX-License-Identifier: GPL-3.0-only
from contextlib import contextmanager
import os
import re
import tempfile
import threading

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, field_validator

from .. import (
    cec_automation,
    devices,
    discovery_mdns,
    drm_qt,
    i18n,
    player,
    public_media,
    state,
    upload_store,
    url_boundary,
    video_profile,
    ytdlp_update,
)
from ..cec_policy import REMOTE_ACTIONS, REMOTE_DEFAULT_MAPPING, TakeoverMode, poll_seconds
from ..config import (
    JELLYFIN_CAST_WATCH_ATTRIBUTION_MODES,
    SEERR_REQUEST_MODES,
    has_operator_audio_device_env,
    is_allowed_youtube_cookies_path as is_allowed_youtube_cookies_path,
    normalize_drm_connector,
    normalize_drm_mode,
    normalize_media_lang_list,
    normalize_video_mode,
    runtime_config,
    youtube_cookie_target_path as _youtube_cookie_target_path,
)
from ..debug import get_logger
from ..integrations import jellyfin_receiver, plex_auth, seerr_sessions
from ..integrations.seerr_client import normalize_server_url
from ..settings_registry import (
    DIRECT_STREAM_RESTART_KEYS as DIRECT_STREAM_RESTART_KEYS,
    JELLYFIN_CORE_AUTH_KEYS,
    JELLYFIN_PLAYBACK_RESTART_KEYS as JELLYFIN_PLAYBACK_RESTART_KEYS,
    PLEX_SETTING_KEYS as PLEX_SETTING_KEYS,
    RESTART_SENSITIVE_KEYS,
    UNIVERSAL_PLAYBACK_RESTART_KEYS as UNIVERSAL_PLAYBACK_RESTART_KEYS,
    redact_settings_for_client,
    settings_flag as _settings_flag,
    sync_runtime_config_from_settings,
)
from ._shared import _routes_seam
from .overlay import (
    _sync_idle_visual_surfaces_after_settings as _overlay_sync_idle_visual_surfaces_after_settings,
)


router = APIRouter()
logger = get_logger("routes.settings")
_SETTINGS_APPLY_LOCK = threading.RLock()
_NATIVE_IDLE_SETTINGS = frozenset({
    "device_name", "locale", "clock_format", "idle_qr_enabled", "idle_qr_size",
    "idle_panels", "weather",
})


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
    tv_takeover_mode: TakeoverMode | None = None
    tv_poll_interval_sec: int | None = Field(default=None, strict=True)
    tv_idle_standby_min: int | None = Field(default=None, strict=True, ge=0, le=240)
    tv_remote_enabled: str | None = Field(default=None, pattern="^[01]$")
    tv_remote_mapping: dict[str, str] | None = None
    tv_pause_on_input_change: str | None = None
    tv_auto_resume_on_return: str | None = None
    volume: float | None = Field(default=None, allow_inf_nan=False)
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

    @field_validator("tv_poll_interval_sec")
    @classmethod
    def valid_poll_interval(cls, value):
        if value is not None and poll_seconds(value) != value:
            raise ValueError("Use 0 to disable polling or 10 to 300 seconds.")
        return value

    @field_validator("tv_remote_mapping")
    @classmethod
    def valid_remote_mapping(cls, value):
        if value and any(
            key not in REMOTE_DEFAULT_MAPPING or action not in REMOTE_ACTIONS
            for key, action in value.items()
        ):
            raise ValueError("Unknown TV remote button or action.")
        return value


class YouTubeCookiesUploadReq(BaseModel):
    cookies_text: str
    filename: str | None = None


def _settings_for_client(raw: dict | None) -> dict:
    """Return a UI-safe settings view without exposing secret values."""
    return redact_settings_for_client(raw)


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
    with _SETTINGS_APPLY_LOCK:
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
        bus_clear = {
            "RELAYTV_JELLYFIN_USERNAME": "",
            "RELAYTV_JELLYFIN_PASSWORD": "",
            "RELAYTV_JELLYFIN_USER_ID": "",
        }
        if clear_api_key:
            bus_clear["RELAYTV_JELLYFIN_API_KEY"] = ""
        runtime_config.update_values(bus_clear)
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
    sync_fn = _routes_seam(
        "_sync_idle_visual_surfaces_after_settings",
        _overlay_sync_idle_visual_surfaces_after_settings,
    )
    sync_fn()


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

    with _SETTINGS_APPLY_LOCK:
        updated = (
            state.update_settings({"youtube_cookies_path": target})
            if hasattr(state, "update_settings")
            else {"youtube_cookies_path": target}
        )
        sync_runtime_config_from_settings(updated, keys={"youtube_cookies_path"})
    return {
        "ok": True,
        "settings": _settings_for_client(updated),
    }


@router.post("/settings/youtube/cookies/clear")
def clear_youtube_cookies():
    with _SETTINGS_APPLY_LOCK:
        target = _youtube_cookie_target_path()
        if target and is_allowed_youtube_cookies_path(target):
            try:
                os.unlink(target)
            except FileNotFoundError:
                pass
            except OSError as exc:
                try:
                    with open(target, "wb"):
                        pass
                except OSError:
                    logger.warning(
                        "youtube_cookies_clear_unlink_failed error=%s", type(exc).__name__
                    )
        updated = (
            state.update_settings({"youtube_cookies_path": ""})
            if hasattr(state, "update_settings")
            else {"youtube_cookies_path": ""}
        )
        sync_runtime_config_from_settings(updated, keys={"youtube_cookies_path"})
    return {
        "ok": True,
        "settings": _settings_for_client(updated),
    }


def _apply_live_audio_language(
    existing: dict | None,
    updated: dict,
    now: dict | None,
    *,
    keep_explicit_track: bool,
) -> None:
    """Apply a changed audio preference to the item that is playing now.

    ``keep_explicit_track`` leaves a Jellyfin audio stream chosen for this play alone;
    the source-specific override replaces it instead.
    """
    now = now if isinstance(now, dict) else {}
    provider = str(now.get("provider") or "").strip().lower()
    effective = player.apply_live_audio_preference(
        {**(existing or {}), **updated}, provider=provider
    )
    if provider not in {"jellyfin", "emby"} or not effective:
        return
    if keep_explicit_track and str(now.get("jellyfin_audio_stream_index") or "").strip():
        return
    try:
        from ..integrations import jellyfin_service

        jellyfin_service.try_set_mpv_audio_track(language=effective)
    except Exception:
        pass


def _apply_live_subtitle_language(
    existing: dict | None,
    updated: dict,
    now: dict | None,
    *,
    keep_explicit_track: bool,
) -> None:
    """Apply a changed subtitle preference to the item that is playing now.

    ``keep_explicit_track`` leaves a Jellyfin subtitle stream chosen for this play
    alone; the source-specific override replaces it instead.
    """
    now = now if isinstance(now, dict) else {}
    provider = str(now.get("provider") or "").strip().lower()
    effective, restored = player.apply_live_subtitle_preference(
        {**(existing or {}), **updated},
        provider=provider,
        previous_settings=existing,
    )
    if provider not in {"jellyfin", "emby"}:
        return
    stream_index = str(now.get("jellyfin_subtitle_stream_index") or "").strip()
    track: dict[str, object] | None = None
    if stream_index and (keep_explicit_track or not effective):
        # Leaving "off" hands selection back to mpv, so put the chosen stream back.
        # Conversions renumber streams, and "-1" may only record the old "off".
        converted = str(now.get("jellyfin_stream_mode") or "").lower() in {"transcode", "remux"}
        if restored and stream_index.isdecimal() and not converted:
            track = {"preferred_stream_index": int(stream_index)}
    elif effective == "off":
        track = {"language": "", "off": True}
    elif effective:
        track = {"language": effective, "off": False}
    if track is None:
        return
    try:
        from ..integrations import jellyfin_service

        jellyfin_service.try_set_mpv_subtitle_track(**track)
    except Exception:
        pass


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


# Settings that share credentials, validation or live state must be applied in
# submission order even when two requests change different fields.
_RECEIVER_FIELDS = JELLYFIN_CORE_AUTH_KEYS | {"device_name", "jellyfin_server_type", "jellyfin_user_id"}
_EFFECT_GROUPS = (
    _RECEIVER_FIELDS,
    {"seerr_enabled", "seerr_server_url", "seerr_api_key", "seerr_api_key_clear",
     "seerr_request_mode", "seerr_shared_requests_enabled", "seerr_request_user_id"},
    {"youtube_invidious_base", "youtube_use_invidious"},
    {"audio_device", "drm_connector"},  # Auto sink detection uses the connector.
    {"audio_lang", "jellyfin_audio_lang"},
    {"sub_lang", "jellyfin_sub_lang"},
    {"quality_mode", "quality_cap", "ytdlp_format"},
    {"idle_dashboard_enabled", "idle_notifications_enabled"},
    {"idle_qr_enabled", "idle_qr_size"},
)
_effects_changed = threading.Condition(_SETTINGS_APPLY_LOCK)
_pending_effects: dict[object, set[str]] = {}


@contextmanager
def ordered_settings_effects(fields: set[str]):
    """Order conflicting writers before they read, persist and apply.

    Register all dependencies at once to avoid deadlocks between multi-key
    saves. Waiting releases the lock. No command or probe runs under it.
    """
    keys = fields - {"apply_now"}
    for group in _EFFECT_GROUPS:
        if not keys.isdisjoint(group):
            keys.update(group)
    ticket = object()

    def finish(*completed: str) -> None:
        with _effects_changed:
            if keys.isdisjoint(completed):
                return
            keys.difference_update(completed)
            _effects_changed.notify_all()

    try:
        with _effects_changed:
            earlier = tuple(_pending_effects.values())
            _pending_effects[ticket] = keys
            _effects_changed.wait_for(lambda: all(keys.isdisjoint(other) for other in earlier))
        yield finish
    finally:
        with _effects_changed:
            # Later requests retain a reference until their predecessors finish.
            keys.clear()
            _pending_effects.pop(ticket, None)
            _effects_changed.notify_all()


@router.post("/settings")
def update_settings(req: SettingsReq):
    fields = set(req.model_fields_set)
    if req.apply_now:
        fields.update({"restart", "volume", "audio_device"})
    with ordered_settings_effects(fields) as finish:
        existing, patch, requested_keys, apply_now = _prepare_settings(req)
        with _SETTINGS_APPLY_LOCK:
            updated, changed_keys, was_ytdlp_auto_update_on = _commit_settings_locked(
                existing, patch, requested_keys
            )
        # These fields have no further ordered work. A newer save can
        # notify Qt even if this one is still waiting for mpv or Jellyfin.
        finish("locale", "clock_format", "weather", "idle_panels")
        result = _apply_live_settings(
            existing, updated, patch, requested_keys, changed_keys, apply_now,
            was_ytdlp_auto_update_on, finish,
        )
    # The notification carries no snapshot. A delayed GET reads the latest save.
    if changed_keys.intersection(_NATIVE_IDLE_SETTINGS):
        player.notify_native_idle_settings_changed()
    return result


def _prepare_settings(req: SettingsReq):
    if hasattr(req, "model_dump"):
        patch = req.model_dump(exclude_unset=True)
    else:
        patch = req.dict(exclude_unset=True)
    apply_now = bool(patch.pop("apply_now", False))
    if drm_qt.enabled() and "video_mode" in patch:
        if patch.pop("video_mode") != "drm":
            raise HTTPException(status_code=400, detail="drm-qt requires video_mode=drm")
    existing = state.get_settings() if hasattr(state, "get_settings") else {}
    if patch.get("tv_remote_mapping"):
        patch["tv_remote_mapping"] = {
            **(existing.get("tv_remote_mapping") or {}),
            **patch["tv_remote_mapping"],
        }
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

    def needs_url_check(url_key: str, enabled_key: str) -> bool:
        return (
            url_key in patch and patch[url_key] != existing.get(url_key)
        ) or bool(patch.get(enabled_key) and not existing.get(enabled_key))

    if needs_url_check("jellyfin_server_url", "jellyfin_enabled"):
        normalized_jf_url = _validate_configured_server_url(
            patch.get("jellyfin_server_url", existing.get("jellyfin_server_url")),
            label="Jellyfin server URL",
        )
        if "jellyfin_server_url" in requested_keys:
            patch["jellyfin_server_url"] = normalized_jf_url
        old_jf_url = str(existing.get("jellyfin_server_url") or "").strip()
        if old_jf_url and _server_origin(old_jf_url) != _server_origin(normalized_jf_url):
            for cred_key in (
                "jellyfin_api_key",
                "jellyfin_password",
                "jellyfin_username",
                "jellyfin_user_id",
            ):
                if cred_key not in requested_keys and (existing or {}).get(cred_key):
                    patch[cred_key] = ""
                    requested_keys.add(cred_key)
    if needs_url_check("seerr_server_url", "seerr_enabled"):
        try:
            normalized_seerr_url = normalize_server_url(
                patch.get("seerr_server_url", existing.get("seerr_server_url"))
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        if normalized_seerr_url:
            _validate_configured_server_url(normalized_seerr_url, label="Seerr server URL")
        if "seerr_server_url" in requested_keys:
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
    candidate_invidious_base = patch.get(
        "youtube_invidious_base", existing.get("youtube_invidious_base", "")
    )
    if needs_url_check("youtube_invidious_base", "youtube_use_invidious"):
        candidate_invidious_base = _normalize_invidious_base(candidate_invidious_base)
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
    if "audio_device" in requested_keys and patch.get("audio_device") is not None:
        raw_audio_device = str(patch.get("audio_device") or "").strip()
        prev_audio_device = str((existing or {}).get("audio_device") or "").strip()
        if raw_audio_device.lower() == "auto":
            patch["audio_device"] = "auto"
        elif not raw_audio_device:
            if has_operator_audio_device_env():
                if prev_audio_device and prev_audio_device.lower() != "auto":
                    # User explicitly cleared a previously pinned sink back to Auto
                    # while an operator MPV_AUDIO_DEVICE env var is set.
                    patch["audio_device"] = "auto"
                elif prev_audio_device.lower() == "auto":
                    # Preserve an existing explicit Auto override across full-form
                    # UI saves (the dropdown serializes "auto" as "").
                    patch["audio_device"] = "auto"
                    requested_keys.discard("audio_device")
                else:
                    # Unchanged default "" form round-trip: preserve operator
                    # MPV_AUDIO_DEVICE both live and across restarts.
                    patch["audio_device"] = ""
                    requested_keys.discard("audio_device")
            else:
                patch["audio_device"] = ""
        else:
            patch["audio_device"] = raw_audio_device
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

    return existing, patch, requested_keys, apply_now


def _commit_settings_locked(existing, patch, requested_keys):
    # Hold PLEX_LIFECYCLE_LOCK strictly around the active-playback guard and
    # settings persistence when Plex settings are present, never across
    # unrelated DNS checks, upload cleanup, Jellyfin reconnects, or playback restarts.
    if requested_keys.intersection(PLEX_SETTING_KEYS):
        with plex_auth.PLEX_LIFECYCLE_LOCK:
            if patch.get("plex_enabled") is False and plex_auth.playback_active():
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "plex_playback_active",
                        "message": "Stop Plex playback before disabling Plex",
                    },
                )
            updated = state.update_settings(patch) if hasattr(state, "update_settings") else patch
    else:
        updated = state.update_settings(patch) if hasattr(state, "update_settings") else patch

    # Keep explicit runtime overrides and apply_now semantics, but avoid
    # repeating expensive side effects for unchanged full-form fields.
    changed_keys = {key for key in requested_keys if updated.get(key) != existing.get(key)}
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
    if any(k.startswith("seerr_") for k in requested_keys) and (
        previous_seerr_identity != updated_seerr_identity
    ):
        seerr_sessions.retire_all()

    was_ytdlp_auto_update_on = (
        ytdlp_update.enabled()
        if (
            "ytdlp_auto_update_enabled" in requested_keys
            and updated.get("ytdlp_auto_update_enabled") is not None
        )
        else False
    )

    sync_runtime_config_from_settings(updated, keys=requested_keys)
    return updated, changed_keys, was_ytdlp_auto_update_on


def _apply_audio_device(updated: dict) -> None:
    raw_audio = str(runtime_config.snapshot().raw("MPV_AUDIO_DEVICE") or "").strip()
    cur_audio = (
        ""
        if raw_audio.lower() == "auto"
        else devices.normalize_audio_device_for_mpv(raw_audio)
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


def _apply_live_settings(
    existing, updated, patch, requested_keys, changed_keys, apply_now,
    was_ytdlp_auto_update_on, finish,
):
    if (
        "ytdlp_auto_update_enabled" in requested_keys
        and updated.get("ytdlp_auto_update_enabled") is not None
    ):
        auto_update_on = bool(updated.get("ytdlp_auto_update_enabled"))
        if auto_update_on and not was_ytdlp_auto_update_on:
            try:
                ytdlp_update.kick_async(force=True)
            except Exception as exc:
                logger.warning("ytdlp_auto_update_kick_failed error=%s", exc)
    if "uploads" in changed_keys:
        upload_store.cleanup_uploads(updated)
    if "drm_connector" in requested_keys or "drm_mode" in requested_keys:
        for mod in (video_profile, devices):
            try:
                mod.invalidate_cache()
            except Exception:
                pass
    if requested_keys.intersection({"tv_poll_interval_sec", "tv_idle_standby_min", "cec_enabled"}):
        cec_automation.worker.reset()
    if "cec_enabled" in requested_keys and updated.get("cec_enabled") is not None:
        cec_on = _settings_flag(updated.get("cec_enabled"))
        try:
            if cec_on:
                player.start_cec_monitor()
            else:
                player.stop_cec_monitor()
        except Exception as exc:
            logger.warning("cec_monitor_settings_apply_failed error=%s", exc)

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
        # A volume-only POST need not wait for the next audio-device command.
        finish("volume")
        try:
            if "audio_device" in requested_keys and updated.get("audio_device") is not None:
                # The UI always includes the device. Preserve explicit reapply
                # and single-field retries even for an unchanged sink.
                if (
                    changed_keys.intersection({"audio_device", "drm_connector"})
                    or apply_now
                    or len(requested_keys) == 1
                ):
                    _apply_audio_device(updated)
                live_applied.append("audio_device")
        except Exception:
            live_apply_failed.append("audio_device")
    if not apply_restart_allowed:
        finish("audio_device", "drm_connector", "volume")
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
        # A full form includes both preferences. Only an actual change to
        # the provider override should replace a per-item track selection.
        jf_sub_changed = is_jf_now and "jellyfin_sub_lang" in requested_keys and (
            effective_jf_sub_override
            != normalize_media_lang_list((existing or {}).get("jellyfin_sub_lang"), allow_off=True)
        )
        try:
            if "audio_lang" in requested_keys and updated.get("audio_lang") is not None:
                if not (is_jf_now and effective_jf_audio_override):
                    _apply_live_audio_language(
                        existing, updated, cur_now, keep_explicit_track=True
                    )
                live_applied.append("audio_lang")
        except Exception:
            live_apply_failed.append("audio_lang")
        try:
            if "sub_lang" in requested_keys and updated.get("sub_lang") is not None:
                if (
                    not jf_sub_changed
                    and not (is_jf_now and effective_jf_sub_override)
                    and normalize_media_lang_list(updated["sub_lang"], allow_off=True)
                    != normalize_media_lang_list((existing or {}).get("sub_lang"), allow_off=True)
                ):
                    _apply_live_subtitle_language(
                        existing, updated, cur_now, keep_explicit_track=True
                    )
                live_applied.append("sub_lang")
        except Exception:
            live_apply_failed.append("sub_lang")
        try:
            if (
                "jellyfin_audio_lang" in requested_keys
                and updated.get("jellyfin_audio_lang") is not None
            ):
                if is_jf_now:
                    _apply_live_audio_language(
                        existing, updated, cur_now, keep_explicit_track=False
                    )
                live_applied.append("jellyfin_audio_lang")
        except Exception:
            live_apply_failed.append("jellyfin_audio_lang")
        try:
            if (
                "jellyfin_sub_lang" in requested_keys
                and updated.get("jellyfin_sub_lang") is not None
            ):
                if jf_sub_changed:
                    _apply_live_subtitle_language(
                        existing, updated, cur_now, keep_explicit_track=False
                    )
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
                invalidate_ytdl = getattr(player, "invalidate_synced_ytdl_format", None)
                if callable(invalidate_ytdl):
                    invalidate_ytdl()
                live_applied.append("ytdlp_format")
        except Exception:
            live_apply_failed.append("ytdlp_format")
    if "device_name" in changed_keys and updated.get("device_name") is not None:
        new_device_name = str(updated.get("device_name") or "RelayTV").strip() or "RelayTV"
        prev_device_name = str((existing or {}).get("device_name") or "").strip()
        try:
            jellyfin_receiver.set_device_identity(new_device_name)
            live_applied.append("device_name")
        except Exception:
            live_apply_failed.append("device_name")
        if prev_device_name != new_device_name:
            try:
                discovery_mdns.refresh_advertise_async()
            except Exception as exc:
                logger.warning("mdns_refresh_after_rename_failed error=%s", exc)
    if "jellyfin_server_type" in changed_keys and updated.get("jellyfin_server_type") is not None:
        try:
            server_type = str(updated.get("jellyfin_server_type") or "jellyfin").strip().lower()
            jellyfin_receiver.set_server_type(server_type)
            live_applied.append("jellyfin_server_type")
        except Exception:
            live_apply_failed.append("jellyfin_server_type")
    auth_keys = sorted(requested_keys.intersection(JELLYFIN_CORE_AUTH_KEYS))
    if auth_keys:
        try:
            jf_enabled = bool(updated.get("jellyfin_enabled"))
            # Both UI forms omit stored secrets. Retyping one explicitly
            # retries authentication even when the stored value is identical.
            retry_auth = jf_enabled and any(
                str(patch.get(key) or "").strip()
                for key in ("jellyfin_api_key", "jellyfin_password")
            )
            reconcile = retry_auth or not changed_keys.isdisjoint(JELLYFIN_CORE_AUTH_KEYS)
            if not reconcile:
                status = jellyfin_receiver.status()
                reconcile = (
                    status.get("enabled") != jf_enabled or status.get("running") != jf_enabled
                )
            applied = True
            if reconcile and not jf_enabled:
                jellyfin_receiver.disconnect()
            elif reconcile:
                jf_server = str(updated.get("jellyfin_server_url") or "").strip()
                jf_api_key = str(updated.get("jellyfin_api_key") or "").strip()
                jf_auth_mode = str(updated.get("jellyfin_auth_mode") or "user_login").strip()
                jf_user = str(updated.get("jellyfin_username") or "").strip()
                jf_pw = str(updated.get("jellyfin_password") or "").strip()
                credentials_ready = (
                    bool(jf_api_key) if jf_auth_mode == "shared_api_key" else bool(jf_user and jf_pw)
                )
                if jf_server and credentials_ready:
                    jellyfin_receiver.connect(
                        server_url=jf_server,
                        api_key=jf_api_key,
                        auth_mode=jf_auth_mode,
                        device_name=str(updated.get("device_name") or "RelayTV"),
                    )
                else:
                    jellyfin_receiver.disconnect()
                    jellyfin_receiver.mark_error(
                        "jellyfin_server_url_required" if not jf_server
                        else "jellyfin_credentials_required"
                    )
                    applied = False
        except Exception:
            applied = False
        (live_applied if applied else live_apply_failed).extend(auth_keys)
    if "jellyfin_user_id" in changed_keys:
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
    idle_keys = sorted(
        changed_keys.intersection({"idle_dashboard_enabled", "idle_notifications_enabled"})
    )
    if idle_keys:
        try:
            _sync_idle_visual_surfaces_after_settings()
            live_applied.extend(k for k in idle_keys if k not in live_applied)
        except Exception:
            live_apply_failed.extend(k for k in idle_keys if k not in live_apply_failed)
    qr_keys = sorted(changed_keys.intersection({"idle_qr_enabled", "idle_qr_size"}))
    if qr_keys:
        try:
            player.refresh_drm_idle_qr()
            live_applied.extend(qr_keys)
        except Exception:
            live_apply_failed.extend(qr_keys)
    if (
        "cec_enabled" in requested_keys
        and "cec_enabled" not in live_apply_failed
        and "cec_enabled" not in live_applied
    ):
        live_applied.append("cec_enabled")
    for key in (
        "tv_takeover_mode", "tv_takeover_enabled", "tv_pause_on_input_change",
        "tv_auto_resume_on_return", "tv_poll_interval_sec", "tv_idle_standby_min",
        "tv_remote_enabled", "tv_remote_mapping",
    ):
        if key in requested_keys and key not in live_applied:
            live_applied.append(key)

    now = None
    apply_performed = False
    apply_succeeded = False
    if apply_restart_allowed:
        if hasattr(player, "restart_current"):
            apply_performed = True
            now = player.restart_current()
            apply_succeeded = now is not None

    restart_sensitive_pending = (
        [] if apply_performed else sorted(k for k in requested_keys if k in RESTART_SENSITIVE_KEYS)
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
