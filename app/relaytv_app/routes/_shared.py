# SPDX-License-Identifier: GPL-3.0-only
"""Shared low-level route helpers and monkeypatch-compatible seam lookup."""

from __future__ import annotations

import json as _json
import os
import socket
import sys
from typing import TypeVar

from fastapi import HTTPException, Request

from .. import config, i18n, playback_service, public_media, state, upload_store
from ..config import env_choice
from ..debug import get_logger
from ..thumb_cache import sync_local_thumbnail
from ..integrations import jellyfin_service
from .assets import _resolve_static_asset

logger = get_logger("routes")

_T = TypeVar("_T")
_MISSING = object()
_STATIC_TEXT_CACHE: dict[str, tuple[int, str]] = {}
_BUNDLED_STATIC_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "static"))


def _routes_seam(name: str, default: _T) -> _T:
    """Resolve ``name`` through ``relaytv_app.routes`` so legacy monkeypatches hold."""
    routes_mod = sys.modules.get("relaytv_app.routes")
    if routes_mod is not None:
        candidate = getattr(routes_mod, name, _MISSING)
        if candidate is not _MISSING:
            return candidate  # type: ignore[return-value]
    return default


def _bundled_static_path(*parts: str) -> str | None:
    candidate = os.path.join(_BUNDLED_STATIC_ROOT, *parts)
    return candidate if os.path.isfile(candidate) else None


def _read_static_text(*parts: str) -> str:
    """Read a static text asset with mtime-keyed in-memory caching."""
    resolve_asset = _routes_seam("_resolve_static_asset", _resolve_static_asset)
    path = resolve_asset(*parts) or _bundled_static_path(*parts)
    if not path:
        raise FileNotFoundError(f"Static asset not found: {'/'.join(parts)}")
    st = os.stat(path)
    cached = _STATIC_TEXT_CACHE.get(path)
    if cached is not None and cached[0] == st.st_mtime_ns:
        return cached[1]
    with open(path, "r", encoding="utf-8") as handle:
        content = handle.read()
    _STATIC_TEXT_CACHE[path] = (st.st_mtime_ns, content)
    return content


def _env_choice(name: str) -> bool | None:
    return env_choice(name, extended=True)


def _env_flag(name: str, *, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return bool(default)
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _first_nonempty_str(values: list[object]) -> str:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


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
    from .ui import _ui_asset_version as default_ui_asset_version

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

    asset_version = _routes_seam("_ui_asset_version", default_ui_asset_version)()
    payload = i18n.bootstrap_payload(
        effective_locale,
        clock_format=clock_format,
        asset_version=asset_version,
        allow_pseudo=pseudo_ok,
    )
    catalog_locale = str(payload.get("locale") or i18n.DEFAULT_LOCALE)
    direction = "rtl" if i18n.is_rtl(effective_locale) else "ltr"
    payload["catalog_locale"] = catalog_locale
    payload["locale"] = effective_locale
    payload["dir"] = direction
    return effective_locale, direction, payload


def _annotate_upload_item(item: object) -> object:
    annotated = upload_store.annotate_item(item)
    if isinstance(annotated, dict):
        annotated = sync_local_thumbnail(dict(annotated))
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
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        sock.close()
        if ip and not ip.startswith("127."):
            ips.add(ip)
    except Exception:
        pass

    for ip in sorted(ips):
        out.append(f"http://{ip}:{port}/ui")
    seen: set[str] = set()
    deduped: list[str] = []
    for url in out:
        if url not in seen:
            deduped.append(url)
            seen.add(url)
    return deduped


def _public_host_urls() -> list[str]:
    out: list[str] = []
    for url in _routes_seam("_host_urls", _host_urls)():
        low = url.lower()
        if "127.0.0.1" in low or "localhost" in low:
            continue
        out.append(url)
    return out


def _best_connect_url(req: Request | None = None) -> str:
    urls = _routes_seam("_public_host_urls", _public_host_urls)()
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
    host_urls = _routes_seam("_host_urls", _host_urls)()
    for url in host_urls:
        if "127.0.0.1" in url or "localhost" in url:
            continue
        return url
    return host_urls[0]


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


# Compatibility names for existing route imports and receiver commands.
_seek_transition_hold_sec = playback_service._seek_transition_hold_sec
_seek_relative_result = playback_service.seek_relative
_seek_absolute_result = playback_service.seek_absolute
_seek_to_live_result = playback_service.seek_to_live
_seek_live_cache_result = playback_service._seek_live_cache_result
_qt_runtime_seek_via_time_pos = playback_service._qt_runtime_seek_via_time_pos


# Shared service aliases consumed by sibling routers without importing routes/__init__.py.
_smart_item_from_url = jellyfin_service.smart_item_from_url
_canonical_jellyfin_item_id = jellyfin_service.canonical_item_id
_canonical_jellyfin_url_key = jellyfin_service.canonical_url_key
_jellyfin_emit_stopped_hint = jellyfin_service.emit_stopped_hint
_can_preserve_closed_session = playback_service.can_preserve_closed_session
_discard_temporary_playback = playback_service.discard_temporary_playback
_discard_interrupted_playback_state = playback_service.discard_interrupted_playback_state
_capture_current_playback_state = playback_service.capture_current_playback_state
_restore_playback_state = playback_service.restore_playback_state
_complete_temporary_playback = playback_service.complete_temporary_playback
_temporary_watchdog = playback_service.temporary_watchdog
