# SPDX-License-Identifier: GPL-3.0-only
import inspect

from fastapi.routing import APIRoute, APIWebSocketRoute

from relaytv_app import api_auth
from relaytv_app.main import create_app


EXPECTED_ROUTES = {
    ("GET", "/", "root"),
    ("POST", "/api/queue/add", "enqueue"),
    ("GET", "/app/info", "app_info"),
    ("GET", "/assets/banner.png", "relaytv_banner_png_asset"),
    ("GET", "/assets/banner.svg", "relaytv_banner_svg_asset"),
    ("GET", "/assets/logo.svg", "relaytv_logo_svg_asset"),
    ("POST", "/auth/check", "auth_check"),
    ("POST", "/browse/action", "browse_item_action"),
    ("GET", "/browse/artwork/{server_id}", "browse_artwork"),
    ("GET", "/browse/home", "browse_home"),
    ("GET", "/browse/item/{item_id}", "browse_item_detail"),
    ("GET", "/browse/item/{item_id}/adjacent", "browse_item_adjacent"),
    ("GET", "/browse/movies", "browse_movies"),
    ("GET", "/browse/search", "browse_search"),
    ("GET", "/browse/servers", "browse_servers_list"),
    ("POST", "/browse/servers", "browse_servers_upsert"),
    ("POST", "/browse/servers/probe", "browse_servers_probe"),
    ("DELETE", "/browse/servers/{server_id}", "browse_servers_delete"),
    ("GET", "/browse/status", "browse_status"),
    ("GET", "/browse/stream/{server_id}", "browse_stream"),
    ("GET", "/browse/tv/series", "browse_tv_series"),
    ("GET", "/browse/tv/series/{series_id}/episodes", "browse_tv_series_episodes"),
    ("POST", "/browse/tv/series/{series_id}/play_all", "browse_tv_series_play_all"),
    ("GET", "/browse/tv/series/{series_id}/seasons", "browse_tv_series_seasons"),
    ("POST", "/clear", "clear"),
    ("POST", "/close", "close"),
    ("GET", "/devices", "get_devices"),
    ("GET", "/discovery/status", "discovery_status"),
    ("POST", "/enqueue", "enqueue"),
    ("GET", "/favicon.ico", "favicon_ico"),
    ("GET", "/health", "health"),
    ("GET", "/history", "history"),
    ("POST", "/history/clear", "history_clear"),
    ("POST", "/history/play", "history_play"),
    ("POST", "/history/requeue", "history_requeue"),
    ("GET", "/idle", "idle_page"),
    ("GET", "/idle/weather", "get_idle_weather"),
    ("POST", "/ingest/media", "ingest_media"),
    ("POST", "/ingest/media/enqueue", "ingest_media_enqueue"),
    ("POST", "/ingest/media/play", "ingest_media_play"),
    ("GET", "/integrations/iptv/status", "iptv_status"),
    ("POST", "/integrations/plex/auth/cancel", "plex_auth_cancel"),
    ("POST", "/integrations/plex/auth/poll", "plex_auth_poll"),
    ("POST", "/integrations/plex/auth/start", "plex_auth_start"),
    ("POST", "/integrations/plex/disconnect", "plex_disconnect"),
    ("POST", "/integrations/plex/server", "plex_server_select"),
    ("GET", "/integrations/plex/status", "plex_integration_status"),
    ("POST", "/integrations/plex/test", "plex_integration_test"),
    ("GET", "/integrations/seerr/status", "seerr_integration_status"),
    ("GET", "/integrations/seerr/session", "seerr_caller_session_status"),
    ("POST", "/integrations/seerr/session/logout", "seerr_caller_session_logout"),
    ("POST", "/integrations/seerr/session/quick-connect", "seerr_quick_connect_start"),
    ("POST", "/integrations/seerr/session/quick-connect/complete", "seerr_quick_connect_complete"),
    ("POST", "/integrations/seerr/test", "seerr_integration_test"),
    ("GET", "/integrations/seerr/users", "seerr_integration_users"),
    ("POST", "/integrations/jellyfin/catalog/cache_clear", "jellyfin_catalog_cache_clear"),
    ("POST", "/integrations/jellyfin/command", "jellyfin_integration_command"),
    ("POST", "/integrations/jellyfin/connect", "jellyfin_integration_connect"),
    ("POST", "/integrations/jellyfin/disconnect", "jellyfin_integration_disconnect"),
    ("POST", "/integrations/jellyfin/heartbeat", "jellyfin_integration_heartbeat"),
    ("GET", "/integrations/jellyfin/progress_snapshot", "jellyfin_integration_progress_snapshot"),
    ("POST", "/integrations/jellyfin/push", "jellyfin_integration_push"),
    ("POST", "/integrations/jellyfin/register", "jellyfin_integration_register"),
    ("GET", "/integrations/jellyfin/status", "jellyfin_integration_status"),
    ("POST", "/integrations/jellyfin/stopped", "jellyfin_integration_stopped"),
    ("GET", "/integrations/jellyfin/stopped_snapshot", "jellyfin_integration_stopped_snapshot"),
    ("GET", "/iptv/channels", "iptv_channels"),
    ("POST", "/iptv/channels/reorder", "iptv_channel_reorder"),
    ("POST", "/iptv/channels/remove-unavailable", "iptv_channels_remove_unavailable"),
    ("POST", "/iptv/channels/visibility", "iptv_channel_visibility"),
    ("PATCH", "/iptv/channels/{channel_id}", "iptv_channel_update"),
    ("POST", "/iptv/channels/{channel_id}/action", "iptv_channel_action"),
    ("POST", "/iptv/channels/{channel_id}/check", "iptv_channel_check"),
    ("GET", "/iptv/directory", "iptv_directory"),
    ("POST", "/iptv/directory/{preset_id}/add", "iptv_directory_add"),
    ("GET", "/iptv/sources", "iptv_sources"),
    ("POST", "/iptv/sources", "iptv_source_create"),
    ("DELETE", "/iptv/sources/{source_id}", "iptv_source_delete"),
    ("PATCH", "/iptv/sources/{source_id}", "iptv_source_update"),
    ("POST", "/iptv/sources/{source_id}/refresh", "iptv_source_refresh"),
    ("POST", "/jellyfin/action", "jellyfin_item_action"),
    ("GET", "/jellyfin/audio/options", "jellyfin_audio_options"),
    ("POST", "/jellyfin/audio/select", "jellyfin_audio_select"),
    ("GET", "/jellyfin/home", "jellyfin_home"),
    ("GET", "/jellyfin/item/{item_id}", "jellyfin_item_detail"),
    ("GET", "/jellyfin/item/{item_id}/adjacent", "jellyfin_item_adjacent"),
    ("GET", "/jellyfin/movies", "jellyfin_movies"),
    ("GET", "/jellyfin/search", "jellyfin_search"),
    ("GET", "/jellyfin/subtitle/options", "jellyfin_subtitle_options"),
    ("POST", "/jellyfin/subtitle/select", "jellyfin_subtitle_select"),
    ("GET", "/jellyfin/tv/series", "jellyfin_tv_series"),
    ("GET", "/jellyfin/tv/series/{series_id}/episodes", "jellyfin_tv_series_episodes"),
    ("POST", "/jellyfin/tv/series/{series_id}/play_all", "jellyfin_tv_series_play_all"),
    ("GET", "/jellyfin/tv/series/{series_id}/seasons", "jellyfin_tv_series_seasons"),
    ("GET", "/manifest.json", "pwa_manifest"),
    ("GET", "/media/uploads/{upload_id}/{filename}", "get_uploaded_media"),
    ("POST", "/mute", "mute"),
    ("POST", "/next", "next_track"),
    ("GET", "/notifications/capabilities", "notifications_capabilities"),
    ("POST", "/notify", "notify"),
    ("POST", "/now_playing/clear", "clear_now_playing"),
    ("POST", "/overlay", "overlay"),
    ("POST", "/pause", "pause"),
    ("GET", "/peers", "peers_list"),
    ("POST", "/peers", "peers_add"),
    ("GET", "/peers/identity", "peers_identity"),
    ("POST", "/peers/probe", "peers_probe"),
    ("DELETE", "/peers/{peer_id}", "peers_remove"),
    ("PATCH", "/peers/{peer_id}", "peers_update"),
    ("POST", "/peers/{peer_id}/handoff", "peers_handoff"),
    ("POST", "/peers/{peer_id}/probe", "peers_probe_saved"),
    ("POST", "/peers/{peer_id}/send", "peers_send"),
    ("POST", "/play", "play"),
    ("POST", "/play_at", "play_at"),
    ("POST", "/play_now", "play_now"),
    ("POST", "/play_temporary", "play_temporary"),
    ("POST", "/play_temporary/cancel", "play_temporary_cancel"),
    ("POST", "/playback/live", "playback_live"),
    ("POST", "/playback/play", "playback_play"),
    ("GET", "/playback/state", "playback_state"),
    ("POST", "/playback/toggle", "playback_toggle"),
    ("GET", "/plex/artwork/{asset_id}", "plex_artwork"),
    ("GET", "/plex/home", "plex_home"),
    ("POST", "/plex/items/action", "plex_item_action"),
    ("GET", "/plex/items/{item_id}", "plex_item_detail"),
    ("GET", "/plex/items/{item_id}/children", "plex_item_children"),
    ("GET", "/plex/libraries", "plex_libraries"),
    ("GET", "/plex/libraries/{library_id}/items", "plex_library_items"),
    ("GET", "/plex/search", "plex_search"),
    ("GET", "/plex/servers", "plex_servers"),
    ("GET", "/plex/stream/{stream_id}", "plex_stream"),
    ("GET", "/postlive/{token}.mkv", "postlive_stream"),
    ("POST", "/previous", "previous"),
    ("GET", "/pwa/brand/banner.png", "pwa_brand_banner_png_asset"),
    ("GET", "/pwa/brand/banner.svg", "pwa_brand_banner_svg_asset"),
    ("GET", "/pwa/brand/logo.svg", "pwa_brand_logo_svg_asset"),
    ("GET", "/pwa/emby.svg", "pwa_emby_svg"),
    ("GET", "/pwa/icon.svg", "pwa_icon_svg"),
    ("GET", "/pwa/jellyfin.svg", "pwa_jellyfin_svg"),
    ("GET", "/pwa/splash.svg", "pwa_splash_svg"),
    ("GET", "/pwa/weather/{asset_name}", "pwa_weather_asset"),
    ("GET", "/pwa/{asset_path:path}", "pwa_static_asset"),
    ("GET", "/qr/connect.svg", "qr_connect_svg"),
    ("GET", "/queue", "queue"),
    ("GET", "/realtime/capabilities", "realtime_capabilities"),
    ("POST", "/queue/add", "enqueue"),
    ("POST", "/queue/dedupe", "queue_dedupe"),
    ("POST", "/queue/handoff", "queue_handoff"),
    ("POST", "/queue/import", "queue_import"),
    ("POST", "/queue/playlists", "queue_playlist"),
    ("DELETE", "/queue/playlists/{job_id}", "queue_playlist_cancel"),
    ("GET", "/queue/playlists/{job_id}", "queue_playlist_status"),
    ("POST", "/queue/move", "queue_move"),
    ("POST", "/queue/play", "queue_play"),
    ("POST", "/queue/remove", "queue_remove"),
    ("POST", "/resume", "resume"),
    ("POST", "/resume/clear", "clear_resumable_session"),
    ("POST", "/resume_session", "resume_session"),
    ("GET", "/runtime/capabilities", "runtime_capabilities"),
    ("GET", "/seerr/discover", "seerr_discover"),
    ("GET", "/seerr/image/{size}/{image_path:path}", "seerr_image"),
    ("GET", "/seerr/item/{media_type}/{media_id}", "seerr_item_detail"),
    ("POST", "/seerr/playback", "seerr_playback"),
    ("GET", "/seerr/requests", "seerr_requests"),
    ("POST", "/seerr/requests", "seerr_request_create"),
    ("GET", "/seerr/search", "seerr_search"),
    ("POST", "/seek", "seek"),
    ("POST", "/seek_abs", "seek_abs"),
    ("GET", "/settings", "get_settings"),
    ("POST", "/settings", "update_settings"),
    ("POST", "/settings/youtube/cookies", "upload_youtube_cookies"),
    ("POST", "/settings/youtube/cookies/clear", "clear_youtube_cookies"),
    ("GET", "/share", "share_target"),
    ("POST", "/share", "share"),
    ("POST", "/smart", "smart"),
    ("GET", "/snapshot", "snapshot"),
    ("POST", "/snapshot", "snapshot"),
    ("GET", "/snapshots/{filename}", "get_snapshot"),
    ("GET", "/status", "status"),
    ("GET", "/static/locales/{asset_name}", "locale_static_asset"),
    ("GET", "/static/ui/{asset_name}", "ui_static_asset"),
    ("POST", "/stop", "stop"),
    ("GET", "/sw.js", "pwa_sw"),
    ("GET", "/thumbs/{filename}", "thumbs"),
    ("POST", "/toast", "toast"),
    ("POST", "/toggle_pause", "toggle_pause"),
    ("POST", "/tv/command", "tv_command"),
    ("GET", "/tv/status", "tv_status"),
    ("GET", "/tv/traffic", "tv_traffic"),
    ("GET", "/ui", "ui"),
    ("GET", "/ui/events", "ui_events"),
    ("WEBSOCKET", "/ui/ws", "ui_websocket"),
    ("POST", "/v1/queue/add", "enqueue"),
    ("POST", "/volume", "volume"),
    ("GET", "/x11/host_urls", "x11_host_urls"),
    ("GET", "/x11/overlay", "x11_overlay_page"),
    ("POST", "/x11/overlay/client_state", "x11_overlay_client_state"),
    ("POST", "/x11/overlay/dismiss", "x11_overlay_dismiss"),
    ("GET", "/x11/overlay/events", "x11_overlay_events"),
    ("POST", "/x11/overlay/playback_control", "x11_overlay_playback_control"),
    ("GET", "/x11/overlay/playback_controls", "x11_overlay_playback_controls"),
    ("WEBSOCKET", "/x11/overlay/ws", "x11_overlay_websocket"),
    ("GET", "/youtube-stream/{token}", "youtube_stream_proxy"),
    ("HEAD", "/youtube-stream/{token}", "youtube_stream_proxy"),
}

EXPECTED_ALIAS_GROUPS = {
    "enqueue": {
        ("POST", "/enqueue"),
        ("POST", "/queue/add"),
        ("POST", "/api/queue/add"),
        ("POST", "/v1/queue/add"),
    },
    "snapshot": {
        ("GET", "/snapshot"),
        ("POST", "/snapshot"),
    },
    "overlay_toast_notify": {
        ("POST", "/overlay"),
        ("POST", "/toast"),
        ("POST", "/notify"),
    },
}


def _collect_api_routes(routes, prefix: str = "") -> set[tuple[str, str, str]]:
    """Flatten APIRoutes across FastAPI versions.

    FastAPI >= 0.129 keeps included routers as lazy `_IncludedRouter` entries
    instead of flattening them into `app.routes`, so recurse through them.
    """
    out: set[tuple[str, str, str]] = set()
    for route in routes:
        if isinstance(route, APIRoute):
            for method in sorted(route.methods or []):
                out.add((method, prefix + route.path, route.name))
            continue
        if isinstance(route, APIWebSocketRoute):
            out.add(("WEBSOCKET", prefix + route.path, route.name))
            continue
        included = getattr(route, "original_router", None)
        if included is not None:
            context = getattr(route, "include_context", None)
            included_prefix = str(getattr(context, "prefix", "") or "")
            out |= _collect_api_routes(included.routes, prefix + included_prefix)
    return out


def _route_inventory() -> set[tuple[str, str, str]]:
    app = create_app(testing=True)
    return _collect_api_routes(app.routes)


def test_public_route_inventory_is_stable() -> None:
    assert _route_inventory() == EXPECTED_ROUTES


def test_compatibility_aliases_are_preserved() -> None:
    routes_by_endpoint: dict[str, set[tuple[str, str]]] = {}
    for method, path, endpoint in _route_inventory():
        routes_by_endpoint.setdefault(endpoint, set()).add((method, path))

    for endpoint, expected in EXPECTED_ALIAS_GROUPS.items():
        if endpoint == "overlay_toast_notify":
            actual = {
                (method, path)
                for method, path, route_endpoint in _route_inventory()
                if route_endpoint in {"overlay", "toast", "notify"}
            }
        else:
            actual = routes_by_endpoint.get(endpoint, set())
        assert expected.issubset(actual)


# Helpers whose presence in a GET handler means the route changes server state.
# Deliberately narrow: this is a tripwire for the next mutating GET someone
# adds, not a proof of purity. A handler that mutates only through an
# indirection none of these names appear in will slip past, which is why
# api_auth.MUTATING_GET_PATHS is reviewed rather than inferred.
_MUTATING_CALL_MARKERS = (
    "play_now(",
    "play_item(",
    "mpv_command(",
    "advance_queue(",
    "stop_all(",
    "persist_queue(",
    "persist_history(",
    "persist_settings(",
    "persist_session(",
    "QUEUE.clear(",
)


def _collect_get_handlers(routes, prefix: str = "") -> list[tuple[str, str, object]]:
    """Flatten GET routes with their handlers, across FastAPI versions.

    Must recurse the same way _collect_api_routes does: FastAPI >= 0.129 keeps
    included routers as lazy entries rather than flattening them into
    app.routes, so a flat scan finds nothing and every check below passes
    vacuously.
    """
    out: list[tuple[str, str, object]] = []
    for route in routes:
        if isinstance(route, APIRoute):
            if "GET" in (route.methods or set()):
                out.append((prefix + route.path, route.name, route.endpoint))
            continue
        included = getattr(route, "original_router", None)
        if included is not None:
            context = getattr(route, "include_context", None)
            included_prefix = str(getattr(context, "prefix", "") or "")
            out.extend(_collect_get_handlers(included.routes, prefix + included_prefix))
    return out


def _get_route_handlers() -> list[tuple[str, str, object]]:
    return _collect_get_handlers(create_app(testing=True).routes)


def test_get_route_scan_actually_finds_routes() -> None:
    """Guard the guard: a scan that finds nothing would pass every check."""
    paths = {path for path, _name, _fn in _get_route_handlers()}
    assert len(paths) > 40, f"GET route scan collapsed to {len(paths)} routes"
    assert "/status" in paths and "/health" in paths


def test_declared_mutating_gets_are_routes_that_exist() -> None:
    """Every classified path must still be a real GET route."""
    get_paths = {path for path, _name, _fn in _get_route_handlers()}
    assert api_auth.MUTATING_GET_PATHS <= get_paths


def test_no_undeclared_mutating_get_routes() -> None:
    """A new GET that changes state must be classified before it can ship.

    The token guard keys off the HTTP method, so an unclassified mutating GET
    is an unauthenticated control path on a token-enabled install — and a
    cross-origin-reachable one on every install, since a browser will issue a
    GET from an <img> or a prefetch without a preflight.
    """
    undeclared: list[tuple[str, str, list[str]]] = []
    for path, name, endpoint in _get_route_handlers():
        if path in api_auth.MUTATING_GET_PATHS:
            continue
        try:
            source = inspect.getsource(endpoint)
        except (OSError, TypeError):
            continue
        hits = [marker for marker in _MUTATING_CALL_MARKERS if marker in source]
        if hits:
            undeclared.append((path, name, hits))

    assert not undeclared, (
        "GET routes reach mutating helpers without being declared in "
        f"api_auth.MUTATING_GET_PATHS: {undeclared}. Prefer removing the side "
        "effect (see GET /share) over adding the path to that set."
    )
