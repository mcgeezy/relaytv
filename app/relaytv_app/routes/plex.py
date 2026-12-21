# SPDX-License-Identifier: GPL-3.0-only
"""Public RelayTV route surface for Plex account and server setup."""

from __future__ import annotations

import secrets

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict
from starlette.background import BackgroundTask

from ..integrations import plex_auth, plex_service
from ..integrations.plex_client import PlexError


router = APIRouter()
LINK_COOKIE = "relaytv_plex_link"


class PlexLinkFlowReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    flow_id: str


class PlexServerSelectReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    machine_id: str


class PlexItemActionReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_id: str
    command: str = "play_now"
    version_id: str = ""
    audio_id: str = ""
    subtitle_id: str = ""


def _http_error(exc: PlexError) -> HTTPException:
    return HTTPException(
        status_code=exc.status_code,
        detail={"code": exc.code, "message": exc.message},
    )


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


_LOOPBACK_STREAM_HOSTS = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}


def _require_loopback_client(request: Request) -> None:
    client = getattr(request, "client", None)
    host = str(getattr(client, "host", "") or "").strip().lower()
    if host in _LOOPBACK_STREAM_HOSTS:
        return
    if host == "testclient" and getattr(getattr(request.app, "state", None), "testing", False):
        return
    raise HTTPException(status_code=403, detail="Stream proxy is local-only")


def _active_playback_error(action: str) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={
            "code": "plex_playback_active",
            "message": f"Stop Plex playback before {action}",
        },
    )


@router.get("/integrations/plex/status")
def plex_integration_status(response: Response):
    _no_store(response)
    try:
        return plex_auth.auth_manager.status()
    except PlexError as exc:
        raise _http_error(exc) from None


@router.post("/integrations/plex/auth/start")
def plex_auth_start(request: Request, response: Response):
    _no_store(response)
    browser_secret = secrets.token_urlsafe(32)
    try:
        result = plex_auth.auth_manager.start_link(browser_secret)
    except PlexError as exc:
        raise _http_error(exc) from None
    response.set_cookie(
        key=LINK_COOKIE,
        value=browser_secret,
        max_age=plex_auth.FLOW_MAX_AGE_SEC,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="strict",
        path="/integrations/plex/auth",
    )
    return result


@router.post("/integrations/plex/auth/poll")
def plex_auth_poll(req: PlexLinkFlowReq, request: Request, response: Response):
    _no_store(response)
    try:
        result = plex_auth.auth_manager.poll_link(
            req.flow_id,
            str(request.cookies.get(LINK_COOKIE) or ""),
        )
    except PlexError as exc:
        raise _http_error(exc) from None
    if bool(result.get("linked")):
        response.delete_cookie(
            LINK_COOKIE,
            httponly=True,
            secure=request.url.scheme == "https",
            samesite="strict",
            path="/integrations/plex/auth",
        )
    return result


@router.post("/integrations/plex/auth/cancel")
def plex_auth_cancel(req: PlexLinkFlowReq, request: Request, response: Response):
    _no_store(response)
    try:
        result = plex_auth.auth_manager.cancel_link(
            req.flow_id,
            str(request.cookies.get(LINK_COOKIE) or ""),
        )
    except PlexError as exc:
        raise _http_error(exc) from None
    response.delete_cookie(
        LINK_COOKIE,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="strict",
        path="/integrations/plex/auth",
    )
    return result


@router.post("/integrations/plex/disconnect")
def plex_disconnect(request: Request, response: Response):
    _no_store(response)
    try:
        with plex_auth.PLEX_LIFECYCLE_LOCK:
            if plex_auth.playback_active():
                raise _active_playback_error("unlinking the account")
            result = plex_auth.auth_manager.disconnect()
    except PlexError as exc:
        raise _http_error(exc) from None
    response.delete_cookie(
        LINK_COOKIE,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="strict",
        path="/integrations/plex/auth",
    )
    return result


@router.get("/plex/servers")
def plex_servers(response: Response):
    _no_store(response)
    try:
        return {"servers": plex_auth.auth_manager.list_servers()}
    except PlexError as exc:
        raise _http_error(exc) from None


@router.get("/plex/home")
def plex_home(response: Response, limit: int = 20):
    _no_store(response)
    try:
        return plex_service.catalog_service.home(limit=max(1, min(50, int(limit))))
    except PlexError as exc:
        raise _http_error(exc) from None


@router.get("/plex/libraries")
def plex_libraries(response: Response):
    _no_store(response)
    try:
        return plex_service.catalog_service.libraries()
    except PlexError as exc:
        raise _http_error(exc) from None


@router.get("/plex/libraries/{library_id}/items")
def plex_library_items(
    library_id: str,
    response: Response,
    start: int = 0,
    limit: int = 60,
    sort: str = "title",
):
    _no_store(response)
    try:
        return plex_service.catalog_service.library_items(
            library_id,
            start=max(0, int(start)),
            limit=max(1, min(100, int(limit))),
            sort=str(sort or "title"),
        )
    except PlexError as exc:
        raise _http_error(exc) from None


@router.get("/plex/search")
def plex_search(response: Response, q: str = "", limit: int = 40):
    _no_store(response)
    query = str(q or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="q is required")
    if len(query) > 200:
        raise HTTPException(status_code=400, detail="q is too long")
    try:
        return plex_service.catalog_service.search(
            query,
            limit=max(1, min(100, int(limit))),
        )
    except PlexError as exc:
        raise _http_error(exc) from None


@router.get("/plex/items/{item_id}")
def plex_item_detail(item_id: str, response: Response):
    _no_store(response)
    try:
        return plex_service.catalog_service.item_detail(item_id)
    except PlexError as exc:
        raise _http_error(exc) from None


@router.get("/plex/items/{item_id}/children")
def plex_item_children(
    item_id: str,
    response: Response,
    start: int = 0,
    limit: int = 60,
):
    _no_store(response)
    try:
        return plex_service.catalog_service.children(
            item_id,
            start=max(0, int(start)),
            limit=max(1, min(100, int(limit))),
        )
    except PlexError as exc:
        raise _http_error(exc) from None


@router.get("/plex/artwork/{asset_id}")
def plex_artwork(asset_id: str):
    try:
        artwork = plex_service.catalog_service.artwork(asset_id)
    except PlexError as exc:
        raise _http_error(exc) from None
    return Response(
        content=artwork.body,
        media_type=artwork.content_type,
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/plex/stream/{stream_id}")
def plex_stream(stream_id: str, request: Request):
    _require_loopback_client(request)
    try:
        stream = plex_service.catalog_service.media_stream(
            stream_id,
            range_header=str(request.headers.get("range") or ""),
        )
    except PlexError as exc:
        raise _http_error(exc) from None
    try:
        headers = dict(stream.headers)
        headers["Cache-Control"] = "private, no-store"
        headers["X-Content-Type-Options"] = "nosniff"
        return StreamingResponse(
            stream.iter_bytes(),
            status_code=stream.status_code,
            headers=headers,
            background=BackgroundTask(stream.close),
        )
    except Exception:
        stream.close()
        raise


@router.post("/plex/items/action")
def plex_item_action(req: PlexItemActionReq, response: Response):
    _no_store(response)
    item_id = str(req.item_id or "").strip()
    if not item_id:
        raise HTTPException(status_code=400, detail="item_id is required")
    try:
        return plex_service.catalog_service.action(
            item_id,
            req.command,
            version_id=str(req.version_id or "").strip(),
            audio_id=str(req.audio_id or "").strip(),
            subtitle_id=str(req.subtitle_id or "").strip(),
        )
    except PlexError as exc:
        raise _http_error(exc) from None


@router.post("/integrations/plex/server")
def plex_server_select(req: PlexServerSelectReq, response: Response):
    _no_store(response)
    requested = str(req.machine_id or "").strip()
    try:
        with plex_auth.PLEX_LIFECYCLE_LOCK:
            status = plex_auth.auth_manager.status()
            selected = status.get("server") if isinstance(status.get("server"), dict) else {}
            selected_machine_id = str(selected.get("machine_id") or "").strip()
            if plex_auth.playback_active():
                if requested and requested == selected_machine_id:
                    return {"server": selected}
                raise _active_playback_error("changing the selected server")
            return {"server": plex_auth.auth_manager.select_server(requested)}
    except PlexError as exc:
        raise _http_error(exc) from None


@router.post("/integrations/plex/test")
def plex_integration_test(response: Response):
    _no_store(response)
    try:
        return plex_auth.auth_manager.test_selected_server()
    except PlexError as exc:
        raise _http_error(exc) from None
