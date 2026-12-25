# SPDX-License-Identifier: GPL-3.0-only
"""Primary /ui remote controller shell and static asset version stamp."""

from __future__ import annotations

import os
import time

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import i18n, state
from ._shared import _escape_html_attr, _inline_script_json, _read_static_text, _routes_seam
from .assets import _resolve_static_asset
from .idle import _idle_panel_catalog

router = APIRouter()

_UI_HASH_ASSETS: tuple[tuple[str, str], ...] = (
    ("ui", "index.html"),
    ("ui", "app.css"),
    ("ui", "jellyfin.css"),
    ("ui", "plex.css"),
    ("ui", "iptv.css"),
    ("ui", "seerr.css"),
    ("ui", "peers.css"),
    ("ui", "i18n.js"),
    ("ui", "realtime_transport.js"),
    ("ui", "playlist_queue.js"),
    ("ui", "api_client.js"),
    ("ui", "tv_remote_state.js"),
    ("ui", "tv_remote.js"),
    ("ui", "app.js"),
    ("ui", "jellyfin.js"),
    ("ui", "plex.js"),
    ("ui", "iptv.js"),
    ("ui", "seerr.js"),
    ("ui", "peers.js"),
    ("idle", "idle.html"),
    ("idle", "idle.css"),
    ("idle", "idle.js"),
    ("overlay", "x11_overlay.html"),
    ("overlay", "x11_overlay.js"),
)


@router.get("/")
def root():
    return RedirectResponse(url="/ui")


def _ui_asset_version() -> str:
    resolve_asset = _routes_seam("_resolve_static_asset", _resolve_static_asset)
    stamp = 0
    for subdir, name in _UI_HASH_ASSETS:
        path = resolve_asset(subdir, name)
        try:
            if path:
                stamp = max(stamp, int(os.path.getmtime(path)))
        except OSError:
            pass
    locales_manifest = resolve_asset("locales", "manifest.json")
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


@router.get("/ui")
def ui(request: Request = None):
    html = _read_static_text("ui", "index.html")
    catalog_fn = _routes_seam("_idle_panel_catalog", _idle_panel_catalog)
    html = html.replace(
        "__IDLE_PANEL_CATALOG__",
        _inline_script_json(catalog_fn()),
    )
    asset_v = _routes_seam("_ui_asset_version", _ui_asset_version)()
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
