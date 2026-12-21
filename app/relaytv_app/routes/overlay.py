# SPDX-License-Identifier: GPL-3.0-only
"""TV overlay, toast/notify endpoints, X11 overlay page, and surface lifecycle helpers."""

from __future__ import annotations

import ipaddress
import math
import os
import re
import socket
import threading
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, field_validator

from .. import api_auth, config, i18n, playback_service, player, public_media, state, url_boundary, video_profile, x11_overlay
from ..debug import debug_log
from ..realtime import OVERLAY_CHANNEL, realtime_hub
from ..thumb_cache import attach_local_thumbnail, ensure_cached_sync, local_rel_path, thumb_id
from ._shared import (
    _escape_html_attr,
    _host_urls,
    _inline_script_json,
    _public_host_urls,
    _read_static_text,
    _routes_seam,
    _tv_i18n_bootstrap,
    _tv_locale_settings,
)
from .capabilities import (
    _idle_dashboard_enabled_for_player,
    _idle_notifications_enabled_for_player,
    _idle_visual_surface_enabled_for_player,
    _notification_capabilities,
    _notification_strategy,
    _overlay_prefers_native_qt_toast,
    _qt_shell_runtime_running,
    _visual_runtime_mode,
    _x11_mode_notifications,
)
from .realtime import _x11_overlay_push, _x11_overlay_sse
from .ui import _ui_asset_version

router = APIRouter()


class OverlayReq(BaseModel):
    title: str | None = None
    text: str | None = None
    duration: float = Field(default=5.0, allow_inf_nan=False)
    position: str = "top-left"
    style: dict | None = None
    image_url: str | None = None
    level: str = "info"
    icon: str | None = None
    link_url: str | None = None
    link_text: str | None = None

    @field_validator("duration", mode="before")
    @classmethod
    def _validate_finite_duration(cls, v: object) -> object:
        if isinstance(v, float) and not math.isfinite(v):
            raise HTTPException(status_code=422, detail="Input must be a finite number")
        if isinstance(v, str) and v.strip().lower() in {
            "nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"
        }:
            raise HTTPException(status_code=422, detail="Input must be a finite number")
        return v


class OverlayClientStateReq(BaseModel):
    state: str
    reason: str | None = None
    client_event: str | None = None
    client_reason: str | None = None
    active_toasts: int | None = None


def _overlay_osd_debug_enabled() -> bool:
    val = (
        (os.getenv("RELAYTV_OVERLAY_OSD_DEBUG") or os.getenv("OVERLAY_OSD_DEBUG") or "")
        .strip()
        .lower()
    )
    return val in ("1", "true", "yes", "on")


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


def _ip_is_loopback(raw_addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(str(raw_addr or "").split("%", 1)[0])
        mapped = getattr(ip, "ipv4_mapped", None)
        return bool(ip.is_loopback or (mapped is not None and mapped.is_loopback))
    except ValueError:
        return False


def _toast_image_host_blocked(parsed: "url_boundary.ParsedUrl") -> bool:
    host = parsed.hostname
    if host in {"metadata.google.internal", "metadata"}:
        return True
    if url_boundary.is_forbidden_ip_literal(host):
        return True
    if url_boundary.has_forbidden_resolved_address(host):
        return True
    is_ip_literal = False
    loopback = host == "localhost" or host.endswith(".localhost")
    if not loopback:
        try:
            ipaddress.ip_address(host.split("%", 1)[0])
            is_ip_literal = True
            loopback = _ip_is_loopback(host)
        except ValueError:
            loopback = False
    if (
        not loopback
        and not is_ip_literal
        and not url_boundary.host_matches_any(host, url_boundary._RFC2606_TEST_DOMAINS)
    ):
        try:
            infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
            loopback = any(
                bool(sockaddr) and _ip_is_loopback(str(sockaddr[0]))
                for _fam, _stype, _proto, _canon, sockaddr in infos
            )
        except OSError:
            loopback = False
    if loopback:
        try:
            own_port = int(config.server_port())
        except Exception:
            own_port = 8787
        default_port = 443 if parsed.scheme == "https" else 80
        return (parsed.port or default_port) != own_port
    return False


def _native_qt_toast_image_url(image_url: str | None) -> str | None:
    text = str(image_url or "").strip()
    if not text or any(ch in text for ch in ("\r", "\n", "\x00")):
        return None
    lowered = text.lower()
    if lowered.startswith("data:image/"):
        return text
    if text.startswith("/") and not text.startswith("//"):
        return text
    parsed = url_boundary.parse_url(text)
    if (
        parsed is None
        or parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or _toast_image_host_blocked(parsed)
    ):
        return None
    prefers_native = _routes_seam(
        "_overlay_prefers_native_qt_toast", _overlay_prefers_native_qt_toast
    )
    if not prefers_native(text):
        # Web overlay: the TV browser fetches it; scheme/host filter already applied.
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
    # Never hand a rejected external URL to a renderer (SSRF boundary).
    return None


def _overlay_debug_bg_css() -> str:
    """Optional debug tint for diagnosing overlay visibility/z-order."""
    raw = (os.getenv("RELAYTV_OVERLAY_DEBUG_BG") or "").strip()
    if not raw:
        return "transparent"
    # Allow common CSS color syntaxes while blocking unsafe injection.
    if not re.fullmatch(r"[#(),.%\w\s-]{1,80}", raw):
        return "transparent"
    return raw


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
    allow_native_qt: bool = True,
) -> str:
    """Deliver a toast through the active notification runtime."""
    image_url = _routes_seam("_native_qt_toast_image_url", _native_qt_toast_image_url)(image_url)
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
    prefers_native = _routes_seam(
        "_overlay_prefers_native_qt_toast", _overlay_prefers_native_qt_toast
    )
    if allow_native_qt and prefers_native(image_url):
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
    try:
        if (
            realtime_hub.subscriber_count(OVERLAY_CHANNEL) <= 0
            and _routes_seam(
                "_idle_notifications_enabled_for_player", _idle_notifications_enabled_for_player
            )()
            and not _routes_seam(
                "_idle_dashboard_enabled_for_player", _idle_dashboard_enabled_for_player
            )()
            and not _routes_seam("_qt_shell_runtime_running", _qt_shell_runtime_running)()
        ):
            x11_overlay.start_overlay()
    except Exception:
        pass
    _routes_seam("_x11_overlay_push", _x11_overlay_push)(payload)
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


def _push_queue_added_toast(item: object, fallback_label: str) -> None:
    wait_deadline = time.time() + _queue_toast_metadata_wait_sec(item)
    while time.time() < wait_deadline:
        if _queue_toast_metadata_ready(item, fallback_label):
            break
        time.sleep(0.05)
    if not _queue_toast_metadata_ready(item, fallback_label):
        return
    queue_label, thumb = _queue_toast_payload(item, fallback_label)
    toast_fn = _routes_seam("_push_overlay_toast", _push_overlay_toast)
    display_sec_fn = _routes_seam(
        "_playback_notification_display_sec", _playback_notification_display_sec
    )
    toast_fn(
        text=i18n.tv_t(
            "tv.toast.queue_added",
            settings_payload=_tv_locale_settings(),
            title=queue_label,
        ),
        duration=display_sec_fn(),
        level="info",
        icon="share",
        image_url=thumb,
    )


def _push_queue_added_toast_async(item: object, fallback_label: str) -> None:
    def _run() -> None:
        try:
            _routes_seam("_push_queue_added_toast", _push_queue_added_toast)(item, fallback_label)
        except Exception:
            pass

    try:
        threading.Thread(target=_run, daemon=True, name="relaytv-queue-toast").start()
    except Exception:
        _run()


def _ensure_notification_surface(*, wait_for_subscriber: bool = False) -> None:
    notifications_enabled_fn = _routes_seam(
        "_idle_notifications_enabled_for_player", _idle_notifications_enabled_for_player
    )
    if not notifications_enabled_fn():
        return
    try:
        qt_backend = bool(getattr(player, "_qt_shell_backend_enabled", lambda: False)())
        qt_running = bool(getattr(player, "_qt_shell_running", lambda: False)())
    except Exception:
        qt_backend = False
        qt_running = False
    dashboard_enabled_fn = _routes_seam(
        "_idle_dashboard_enabled_for_player", _idle_dashboard_enabled_for_player
    )
    if qt_running:
        try:
            x11_overlay.stop_overlay()
        except Exception:
            pass
    elif dashboard_enabled_fn() and qt_backend:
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
    dashboard_enabled_fn = _routes_seam(
        "_idle_dashboard_enabled_for_player", _idle_dashboard_enabled_for_player
    )
    if not dashboard_enabled_fn():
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


def _playback_busy_for_idle_sync() -> bool:
    for attr in ("is_playing", "playback_any_intent_loading", "playback_any_intent_active"):
        try:
            if bool(getattr(player, attr, lambda: False)()):
                return True
        except Exception:
            pass
    return False


def _stop_idle_surfaces_locked() -> None:
    lock = getattr(player, "MPV_LOCK", None)
    if lock is not None:
        with lock:
            if _playback_busy_for_idle_sync():
                return
            playback_service.stop_all(restart_splash=False)
        return
    if _playback_busy_for_idle_sync():
        return
    playback_service.stop_all(restart_splash=False)


def _sync_idle_visual_surfaces_after_settings() -> None:
    if _playback_busy_for_idle_sync():
        return
    notifications_enabled_fn = _routes_seam(
        "_idle_notifications_enabled_for_player", _idle_notifications_enabled_for_player
    )
    if not notifications_enabled_fn():
        try:
            x11_overlay.stop_overlay()
        except Exception:
            pass
    visual_surface_enabled_fn = _routes_seam(
        "_idle_visual_surface_enabled_for_player", _idle_visual_surface_enabled_for_player
    )
    if visual_surface_enabled_fn():
        dashboard_enabled_fn = _routes_seam(
            "_idle_dashboard_enabled_for_player", _idle_dashboard_enabled_for_player
        )
        try:
            if (
                not dashboard_enabled_fn()
                and bool(getattr(player, "_qt_shell_running", lambda: False)())
                and x11_overlay.overlay_enabled()
                and x11_overlay.x11_session()
            ):
                _stop_idle_surfaces_locked()
        except Exception:
            pass
        _routes_seam("_ensure_idle_dashboard_surface", _ensure_idle_dashboard_surface)()
        _routes_seam("_ensure_notification_surface", _ensure_notification_surface)(
            wait_for_subscriber=False
        )
    else:
        try:
            _stop_idle_surfaces_locked()
        except Exception:
            pass


def _x11_overlay_html() -> str:
    tmpl = _read_static_text("overlay", "x11_overlay.html").rstrip("\n")
    js = _read_static_text("overlay", "x11_overlay.js").rstrip("\n")
    return tmpl.replace("__OVERLAY_JS__", js)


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
    _routes_seam("_ensure_notification_surface", _ensure_notification_surface)(
        wait_for_subscriber=True
    )
    # In visual runtimes we use overlay toasts only.
    # In headless runtime, notifications are unavailable.
    x11_overlay_mode = _routes_seam("_x11_mode_notifications", _x11_mode_notifications)()
    qt_overlay_mode = _routes_seam("_qt_shell_runtime_running", _qt_shell_runtime_running)()
    caps = _routes_seam("_notification_capabilities", _notification_capabilities)()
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
    image_url = _routes_seam("_native_qt_toast_image_url", _native_qt_toast_image_url)(
        req.image_url
    )
    native_qt_toast = _routes_seam(
        "_overlay_prefers_native_qt_toast", _overlay_prefers_native_qt_toast
    )(image_url)
    push_toast_fn = _routes_seam("_push_overlay_toast", _push_overlay_toast)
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
                push_toast_fn(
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
                    allow_native_qt=False,
                )
                delivery_mode = "overlay_fallback"
        else:
            push_toast_fn(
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
            push_toast_fn(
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
                allow_native_qt=False,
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
    return _routes_seam("overlay", overlay)(req)


@router.post("/notify")
def notify(req: OverlayReq):
    """Alias for /overlay to map cleanly to Home Assistant relaytv.notify services."""
    return _routes_seam("overlay", overlay)(req)


_LOOPBACK_OVERLAY_HOSTS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost"})


def _overlay_request_is_loopback(request: Request | None) -> bool:
    if request is None:
        return False
    client = getattr(request, "client", None)
    host = str(getattr(client, "host", "") or "").strip().lower()
    if host in _LOOPBACK_OVERLAY_HOSTS:
        return True
    app_state = getattr(getattr(request, "app", None), "state", None)
    return host == "testclient" and bool(getattr(app_state, "testing", False))


@router.get("/x11/overlay")
def x11_overlay_page(request: Request = None):  # type: ignore[assignment]
    """Transparent X11 overlay page (hidden while playing; toast-capable)."""
    html_lang, html_dir, i18n_payload = _routes_seam("_tv_i18n_bootstrap", _tv_i18n_bootstrap)()
    html = _x11_overlay_html()
    html = html.replace("__HTML_LANG__", _escape_html_attr(html_lang))
    html = html.replace("__HTML_DIR__", _escape_html_attr(html_dir))
    html = html.replace("__I18N_BOOTSTRAP__", _inline_script_json(i18n_payload))
    fade_ms = _routes_seam("_playback_notification_fade_ms", _playback_notification_fade_ms)()
    display_sec = _routes_seam(
        "_playback_notification_display_sec", _playback_notification_display_sec
    )()
    html = html.replace("__PLAYBACK_NOTIFY_FADE_MS__", str(fade_ms))
    html = html.replace("__PLAYBACK_NOTIFY_DISPLAY_SEC__", str(display_sec))
    html = html.replace("__OVERLAY_DEBUG_BG__", _overlay_debug_bg_css())
    allow_images = _routes_seam("_overlay_allow_images", _overlay_allow_images)()
    html = html.replace("__OVERLAY_ALLOW_IMAGES__", "true" if allow_images else "false")
    overlay_token = (
        api_auth.overlay_client_token() if _overlay_request_is_loopback(request) else ""
    )
    html = html.replace("__OVERLAY_CLIENT_TOKEN__", overlay_token)
    html = html.replace("__IDLE_CACHE_BUSTER__", str(int(time.time() * 1000)))
    html = html.replace("__UI_ASSET_V__", _routes_seam("_ui_asset_version", _ui_asset_version)())
    return HTMLResponse(
        html,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@router.get("/x11/overlay/events")
async def x11_overlay_events(request: Request):
    return await _routes_seam("_x11_overlay_sse", _x11_overlay_sse)(request)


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
    urls = _routes_seam("_host_urls", _host_urls)()
    public = _routes_seam("_public_host_urls", _public_host_urls)()
    return {
        "urls": urls,
        "public_urls": public,
        "primary": (public[0] if public else (urls[0] if urls else None)),
    }
