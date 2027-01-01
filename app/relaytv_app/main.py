# SPDX-License-Identifier: GPL-3.0-only
import os
import time
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from starlette._utils import get_route_path
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from starlette.responses import JSONResponse, Response

from .player import (
    ensure_qt_shell_idle,
    qt_shell_backend_enabled,
    start_autoplay_worker,
    start_cec_monitor,
    start_qt_audio_watchdog_worker,
    start_qt_shell_supervisor_worker,
    start_session_tracker_worker,
    start_splash_screen,
    stop_cec_monitor,
    stop_mpv,
    stop_splash_screen,
)
from .x11_overlay import start_overlay as start_x11_overlay, stop_overlay as stop_x11_overlay
from . import api_auth
from .config import runtime_config, warn_subtitle_no_means_norwegian
from .routes import router, start_realtime_runtime, stop_realtime_runtime
from .routes.playback import cancel_scheduled_play_at_timers
from .routes.playback_controls import CONTROL_CACHE_HEADERS
from .settings_registry import sync_runtime_config_from_settings
from .state import get_settings, load_state_from_disk
from .thumb_cache import THUMB_DIR, start_worker as start_thumb_worker
from .integrations import iptv_service, jellyfin_receiver, plex_service, seerr_sessions
from . import discovery_mdns
from . import postlive_relay
from . import video_profile
from . import upload_store
from . import ytdlp_update
from . import youtube_playlist
from . import player
from . import thumb_cache
from .debug import (
    configure_logging,
    get_logger,
    slow_request_threshold_ms,
    skip_slow_request_logging,
)


def _infer_http_error_code(status_code: int, detail: object) -> str | None:
    """Map high-frequency HTTPException responses to stable i18n error codes."""
    if not isinstance(detail, str):
        return None
    low = detail.strip().lower()
    if not low:
        return None
    if status_code == 413 or "exceeds configured storage size limit" in low:
        return "upload_too_large"
    if status_code == 415 or low.startswith("unsupported media type"):
        return "unsupported_media"
    if status_code == 400 and (
        low in {"missing url or link", "missing url or link query parameter"}
        or "valid http" in low
        or "invalid url" in low
    ):
        return "invalid_url"
    return None


def create_app(*, testing: bool = False) -> FastAPI:
    configure_logging()
    http_logger = get_logger("http")

    def _sync_jellyfin_env_from_settings() -> None:
        """Sync the runtime config snapshot from persisted settings."""
        try:
            s = get_settings() if callable(get_settings) else {}
        except Exception:
            s = {}
        if not isinstance(s, dict):
            return
        sync_runtime_config_from_settings(s)

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        # Serve normalized thumbnails (persisted via ./data:/data)
        try:
            os.makedirs(THUMB_DIR, exist_ok=True)
        except Exception:
            pass
        load_state_from_disk()
        # Capture operator-provided settings-bus env as defaults, then let the
        # persisted settings sync overwrite its subset in the snapshot.
        runtime_config.refresh_from_env()
        _sync_jellyfin_env_from_settings()
        warn_subtitle_no_means_norwegian(get_settings() if callable(get_settings) else {})
        upload_store.cleanup_uploads(get_settings() if callable(get_settings) else {})
        # Spool files from a previous process are unreachable (sessions and
        # the completed-spool registry are process-local) — reclaim the disk.
        postlive_relay.sweep_spool_root()
        if not testing:
            video_profile.warm_profile()
        await start_realtime_runtime()
        youtube_playlist.imports.start()
        workers_enabled = not (
            testing
            or os.getenv("RELAYTV_DISABLE_WORKERS", "0").strip() in ("1", "true", "yes", "on")
        )
        if workers_enabled:
            # Initialize Jellyfin receiver state before autoplay starts so
            # startup session restore never observes an uninitialized receiver.
            jellyfin_receiver.start()
            start_autoplay_worker()
            start_session_tracker_worker()
            start_qt_audio_watchdog_worker()
            start_qt_shell_supervisor_worker()
            start_cec_monitor()
            start_thumb_worker()
            upload_store.start_cleanup_worker()
            ytdlp_update.start_worker()
            start_x11_overlay()
            iptv_service.start_worker()
            discovery_mdns.start_async()
            discovery_mdns.start_browse_async()
            if qt_shell_backend_enabled():
                ensure_qt_shell_idle()
            else:
                start_splash_screen()
        try:
            yield
        finally:
            cancel_scheduled_play_at_timers()
            try:
                stop_cec_monitor()
            except Exception:
                pass
            stop_player_workers = getattr(player, "stop_background_workers", None)
            if callable(stop_player_workers):
                try:
                    stop_player_workers()
                except Exception:
                    pass
            youtube_playlist.imports.stop()
            seerr_sessions.retire_all()
            await stop_realtime_runtime()
            jellyfin_receiver.stop()
            iptv_service.stop_worker()
            ytdlp_update.stop_worker()
            thumb_cache.stop_worker()
            upload_store.stop_cleanup_worker()
            discovery_mdns.stop()
            try:
                stop_mpv(restart_splash=False)
            except Exception:
                pass
            stop_x11_overlay()
            stop_splash_screen()
            postlive_relay.close_all(reason="server shutdown")
            plex_service.stop_all_transcodes()

    app = FastAPI(lifespan=_lifespan)
    app.state.testing = bool(testing)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError):
        if api_auth.is_control_request(request.method, get_route_path(request.scope)):
            # Even rejected fields can contain private file names or credentials.
            return JSONResponse({"detail": "Invalid playback control request"}, status_code=422)
        # JSONResponse cannot echo a rejected NaN or Infinity. Keep the field
        # locations and error types, omitting the non-JSON inputs.
        errors = exc.errors()
        if any(error["type"] == "finite_number" for error in errors):
            detail = [{k: e[k] for k in ("loc", "msg", "type")} for e in errors]
            return JSONResponse({"detail": detail}, status_code=422)
        return await request_validation_exception_handler(request, exc)

    @app.exception_handler(StarletteHTTPException)
    async def _http_exception_handler(_request: Request, exc: StarletteHTTPException):
        headers = getattr(exc, "headers", None)
        if exc.status_code in {204, 304} or exc.status_code < 200:
            return Response(status_code=exc.status_code, headers=headers)
        body: dict[str, object] = {"detail": exc.detail}
        error_code = _infer_http_error_code(exc.status_code, exc.detail)
        if error_code:
            body["error_code"] = error_code
        return JSONResponse(body, status_code=exc.status_code, headers=headers)

    # Registered before the slow-request logger so the logger middleware sits
    # outermost and rejected writes still show up in request logging.
    def _api_token_guard(app: ASGIApp) -> ASGIApp:
        async def guard(scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] != "http":
                return await app(scope, receive, send)
            path = get_route_path(scope)
            controls = api_auth.is_control_request(scope["method"], path)
            # Cover auth failures, validation errors and method mismatches
            # as well as successful route responses.
            if api_auth.is_control_request("GET", path) or api_auth.is_control_request("POST", path):
                downstream = send

                async def send_uncached(message: Message) -> None:
                    if message["type"] == "http.response.start":
                        MutableHeaders(scope=message).update(CONTROL_CACHE_HEADERS)
                    await downstream(message)

                send = send_uncached
            if not controls and not api_auth.is_write_request(scope["method"], path):
                return await app(scope, receive, send)
            request = Request(scope)
            headers = request.headers
            authorization = headers.get("authorization")
            if api_auth.cross_site_write_request(
                request.method, path,
                sec_fetch_site=headers.get("sec-fetch-site"),
                origin=headers.get("origin"),
                referer=headers.get("referer"),
                host=headers.get("host"),
                scheme=scope.get("scheme", "http"),
            ) and (controls or api_auth.check_api_token(authorization) is not True):
                response = JSONResponse(
                    {"detail": "cross-site write request rejected", "error_code": "not_authorized"},
                    status_code=403,
                )
            elif not api_auth.write_request_allowed(
                request.method, authorization, path=path,
                control_token=headers.get(api_auth.CONTROL_TOKEN_HEADER),
                overlay_token=headers.get(api_auth.OVERLAY_TOKEN_HEADER),
                dismiss_token=headers.get(api_auth.DISMISS_TOKEN_HEADER),
                client_host=request.client.host if request.client else "",
                testing=bool(getattr(request.app.state, "testing", False)),
            ):
                response = JSONResponse(
                    {"detail": "api token required"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
            else:
                return await app(scope, receive, send)
            await response(scope, receive, send)

        return guard

    def _log_slow_requests(app: ASGIApp) -> ASGIApp:
        async def log(scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] != "http" or skip_slow_request_logging(scope["path"]):
                return await app(scope, receive, send)
            start_ts = time.monotonic()

            async def send_response(message: Message) -> None:
                if message["type"] == "http.response.start":
                    latency_ms = int((time.monotonic() - start_ts) * 1000)
                    status = message["status"]
                    if status >= 400 or latency_ms >= slow_request_threshold_ms():
                        http_logger.log(
                            logging.WARNING if status >= 500 else logging.INFO,
                            "request method=%s path=%s status=%d latency_ms=%d",
                            scope["method"], scope["path"], status, latency_ms,
                        )
                await send(message)

            try:
                await app(scope, receive, send_response)
            except Exception:
                http_logger.exception(
                    "request_error method=%s path=%s latency_ms=%d",
                    scope["method"], scope["path"], int((time.monotonic() - start_ts) * 1000),
                )
                raise

        return log

    app.add_middleware(_api_token_guard)
    app.add_middleware(_log_slow_requests)

    app.include_router(router)

    return app


app = create_app()
