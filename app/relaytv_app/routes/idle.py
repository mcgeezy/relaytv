# SPDX-License-Identifier: GPL-3.0-only
"""TV idle dashboard, weather proxy, and QR connect routes."""

from __future__ import annotations

import datetime
import json as _json
import os
import re
import threading
import time
import urllib.request
from urllib.parse import urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from .. import api_auth, config, cursor_policy, state
from ._shared import (
    _best_connect_url,
    _escape_html_attr,
    _inline_script_json,
    _overlay_request_is_loopback,
    _read_static_text,
    _routes_seam,
    _tv_i18n_bootstrap,
    logger,
)
from .assets import _resolve_static_asset

router = APIRouter()

_WEATHER_CACHE_TTL_SEC = 300.0
_WEATHER_MAX_RESPONSE_BYTES = 256 * 1024
_WEATHER_CACHE_LOCK = threading.Lock()
_WEATHER_FETCH_LOCK = threading.Lock()
_WEATHER_CACHE: dict[str, tuple[float, object]] = {}
_QR_MAX_URL_LENGTH = 512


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


def _render_connect_qr_svg(url: str, include_logo: bool = True) -> str:
    resolve_asset = _routes_seam("_resolve_static_asset", _resolve_static_asset)

    def _inline_logo_svg(x: int, y: int, w: int, h: int) -> str:
        try:
            explicit = (os.getenv("RELAYTV_LOGO_PATH") or "").strip()
            logo_path = (
                explicit
                if explicit and os.path.exists(explicit)
                else resolve_asset("brand", "logo.svg")
            )
            if not logo_path or not os.path.exists(logo_path):
                return ""
            with open(logo_path, "r", encoding="utf-8", errors="ignore") as handle:
                raw = handle.read()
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
    tmpl = _read_static_text("idle", "idle.html").rstrip("\n")
    css = _read_static_text("idle", "idle.css").rstrip("\n")
    js = _read_static_text("idle", "idle.js").rstrip("\n")
    return tmpl.replace("__IDLE_CSS__", css).replace("__IDLE_JS__", js)


def _kiosk_host_allowed(request: Request) -> bool:
    # Compare literal authorities. A DNS name resolving to loopback could
    # belong to a remote origin, and duplicate Host fields are ambiguous.
    hosts = request.headers.getlist("host")
    if len(hosts) != 1:
        return False
    port = config.server_port()
    host = hosts[0].lower()
    return any(
        host == f"{name}:{port}" or (port == 80 and host == name)
        for name in ("127.0.0.1", "localhost", "[::1]")
    )


@router.get("/idle")
def idle_page(request: Request = None):  # type: ignore[assignment]
    token = ""
    if (
        request is not None
        and request.query_params.get("kiosk") == "1"
        and request.headers.get("sec-fetch-dest") == "document"
        and _overlay_request_is_loopback(request)
        and _kiosk_host_allowed(request)
    ):
        token = api_auth.current_dismiss_token("idle_browser")
    managed = bool(token)
    mode = cursor_policy.cursor_mode()
    dismiss_enabled = managed and cursor_policy.dismiss_button_enabled()
    html_lang, html_dir, i18n_payload = _routes_seam("_tv_i18n_bootstrap", _tv_i18n_bootstrap)()
    messages = (
        i18n_payload.get("messages") if isinstance(i18n_payload.get("messages"), dict) else {}
    )
    status_text = str(messages.get("tv.idle.status_idle") or "Idle")
    subtitle_text = str(messages.get("tv.idle.dashboard_subtitle") or "RelayTV Idle Dashboard")
    qr_alt_text = str(messages.get("tv.idle.scan_qr_alt") or "QR code to open RelayTV remote")
    dismiss_label = messages.get("tv.idle.dismiss_screen") or "Close and disable idle screen"
    html = _routes_seam("_idle_html", _idle_html)()
    html = html.replace("__IDLE_BODY_CLASS__", "cursor-hidden" if managed and mode != "visible" else "")
    html = html.replace("__IDLE_MANAGED_KIOSK__", _inline_script_json(managed))
    html = html.replace("__CURSOR_MODE__", _inline_script_json(mode))
    html = html.replace("__CURSOR_AUTOHIDE_MS__", str(cursor_policy.cursor_autohide_timeout_ms()))
    html = html.replace("__IDLE_DISMISS_ENABLED__", _inline_script_json(dismiss_enabled))
    html = html.replace("__IDLE_DISMISS_TOKEN__", _inline_script_json(token if dismiss_enabled else ""))
    html = html.replace("__IDLE_DISMISS_LABEL__", _escape_html_attr(dismiss_label))
    html = html.replace("__HTML_LANG__", _escape_html_attr(html_lang))
    html = html.replace("__HTML_DIR__", _escape_html_attr(html_dir))
    html = html.replace("__I18N_BOOTSTRAP__", _inline_script_json(i18n_payload))
    html = html.replace("__IDLE_STATUS_TEXT__", _escape_html_attr(status_text))
    html = html.replace("__IDLE_SUBTITLE_TEXT__", _escape_html_attr(subtitle_text))
    html = html.replace("__IDLE_QR_ALT__", _escape_html_attr(qr_alt_text))
    html = html.replace(
        "__IDLE_CATALOG__",
        _inline_script_json(_routes_seam("_idle_panel_catalog", _idle_panel_catalog)()),
    )
    now = datetime.datetime.now().astimezone()
    offset_minutes = int((now.utcoffset() or datetime.timedelta(0)).total_seconds() // 60)
    html = html.replace("__CLOCK_OFFSET_MINUTES__", str(offset_minutes))
    from .ui import _ui_asset_version

    html = html.replace("__SERVER_NOW_MS__", str(int(time.time() * 1000)))
    html = html.replace("__UI_ASSET_V__", _routes_seam("_ui_asset_version", _ui_asset_version)())
    return HTMLResponse(
        html,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
            **({"Content-Security-Policy": "frame-ancestors 'none'"} if managed else {}),
        },
    )


@router.get("/idle/weather")
def get_idle_weather():
    settings = state.get_settings() if hasattr(state, "get_settings") else {}
    idle_panels = settings.get("idle_panels") if isinstance(settings, dict) else {}
    weather_panel = idle_panels.get("weather") if isinstance(idle_panels, dict) else {}
    if not (isinstance(weather_panel, dict) and weather_panel.get("enabled")):
        raise HTTPException(status_code=404, detail="weather panel disabled")
    proxy_url_fn = _routes_seam("_idle_weather_proxy_url", _idle_weather_proxy_url)
    proxy_url = proxy_url_fn(settings)
    now_mono = time.monotonic()
    with _WEATHER_CACHE_LOCK:
        cached = _WEATHER_CACHE.get(proxy_url)
        if cached is not None and (now_mono - cached[0]) < _WEATHER_CACHE_TTL_SEC:
            return JSONResponse(cached[1])
    with _WEATHER_FETCH_LOCK:
        now_mono = time.monotonic()
        with _WEATHER_CACHE_LOCK:
            cached = _WEATHER_CACHE.get(proxy_url)
            if cached is not None and (now_mono - cached[0]) < _WEATHER_CACHE_TTL_SEC:
                return JSONResponse(cached[1])
        req = urllib.request.Request(proxy_url, headers={"User-Agent": "RelayTV/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                raw = response.read(_WEATHER_MAX_RESPONSE_BYTES + 1)
                if len(raw) > _WEATHER_MAX_RESPONSE_BYTES:
                    raise ValueError("weather response exceeded maximum size")
                payload = _json.loads(raw.decode("utf-8", errors="replace"))
        except Exception as exc:
            logger.warning("idle_weather_proxy_failed error=%s", exc)
            raise HTTPException(status_code=502, detail="weather fetch failed") from exc
        with _WEATHER_CACHE_LOCK:
            _WEATHER_CACHE.clear()
            _WEATHER_CACHE[proxy_url] = (time.monotonic(), payload)
    return JSONResponse(payload)


@router.get("/qr/connect.svg")
def qr_connect_svg(request: Request, u: str | None = None, logo: int = 1):
    target = str(u or "").strip()
    if not target:
        target = _routes_seam("_best_connect_url", _best_connect_url)(request)
    if len(target) > _QR_MAX_URL_LENGTH:
        raise HTTPException(status_code=400, detail="QR target URL is too long")
    try:
        parsed = urlsplit(target)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid QR target URL") from None
    scheme = (parsed.scheme or "").strip().lower()
    if scheme not in {"http", "https"} or not parsed.netloc:
        raise HTTPException(status_code=400, detail="QR target URL must use http or https")
    # Normalize to a UI endpoint so scans always land on the remote UI.
    if not parsed.path or parsed.path == "/":
        target = urlunsplit((scheme, parsed.netloc, "/ui", "", ""))
    render_fn = _routes_seam("_render_connect_qr_svg", _render_connect_qr_svg)
    try:
        svg = render_fn(target, include_logo=(int(logo) != 0))
    except Exception as exc:
        if type(exc).__name__ == "DataOverflowError":
            raise HTTPException(
                status_code=400, detail="QR target URL exceeds QR capacity"
            ) from None
        raise
    return Response(
        svg,
        media_type="image/svg+xml",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
    )
