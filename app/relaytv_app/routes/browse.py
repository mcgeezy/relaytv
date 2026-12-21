# SPDX-License-Identifier: GPL-3.0-only
"""Public route surface for unified multi-server Browse."""

from __future__ import annotations

from functools import wraps
import math

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator
from starlette.background import BackgroundTask

from ..debug import get_logger
from ..integrations import browse_service, jellyfin_receiver
from ..integrations.plex_client import PlexError

logger = get_logger("routes.browse")

def _public_browse_response(endpoint):
    @wraps(endpoint)
    def wrapped(*args, **kwargs):
        content = endpoint(*args, **kwargs)
        # Stay in the synchronous endpoint worker: server lookup can read the
        # configuration store or wait on an integration's lock.
        if isinstance(content, (dict, list)):
            return browse_service.public_browse_payload(content)
        return content
    return wrapped


router = APIRouter()


class BrowseServerUpsertReq(BaseModel):
    id: str | None = None
    name: str | None = None
    type: str = "jellyfin"
    server_url: str
    enabled: bool = True
    username: str | None = None
    password: str | None = None
    clear_password: bool = False
    api_key: str | None = None
    clear_api_key: bool = False
    token: str | None = None
    clear_token: bool = False
    user_id: str | None = None
    machine_id: str | None = None


class BrowseProbeReq(BaseModel):
    server_id: str | None = None


class BrowseItemActionReq(BaseModel):
    item_id: str
    command: str = "play_now"
    resume_pos: float | None = Field(default=None, allow_inf_nan=False)
    version_id: str = ""
    audio_id: str = ""
    subtitle_id: str = ""

    @field_validator("resume_pos", mode="before")
    @classmethod
    def _validate_finite_resume_pos(cls, v: object) -> object:
        if isinstance(v, float) and not math.isfinite(v):
            raise HTTPException(status_code=422, detail="Input must be a finite number")
        if isinstance(v, str) and v.strip().lower() in {
            "nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"
        }:
            raise HTTPException(status_code=422, detail="Input must be a finite number")
        return v


@router.get("/browse/status")
@_public_browse_response
def browse_status():
    return browse_service.status_summary()


@router.get("/browse/servers")
@_public_browse_response
def browse_servers_list():
    return browse_service.list_servers_public()


@router.post("/browse/servers")
@_public_browse_response
def browse_servers_upsert(req: BrowseServerUpsertReq):
    try:
        server = browse_service.upsert_custom_server(req.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {
        "ok": True,
        "server": server,
        "servers": browse_service.list_servers_public()["servers"],
    }


@router.delete("/browse/servers/{server_id}")
@_public_browse_response
def browse_servers_delete(server_id: str):
    removed = browse_service.delete_custom_server(server_id)
    if not removed:
        raise HTTPException(status_code=404, detail="Media server not found or not removable")
    return {
        "ok": True,
        "deleted": server_id,
        "servers": browse_service.list_servers_public()["servers"],
    }


@router.post("/browse/servers/probe")
@_public_browse_response
def browse_servers_probe(req: BrowseProbeReq | None = None):
    sid = str((req.server_id if req else "") or "").strip()
    return browse_service.probe_all_servers(server_id=sid)


@router.get("/browse/home")
@_public_browse_response
def browse_home(limit: int = 24, refresh: bool = False):
    lim = max(1, min(60, int(limit)))
    return browse_service.get_unified_home(limit=lim, refresh=bool(refresh))


@router.get("/browse/movies")
@_public_browse_response
def browse_movies(
    sort: str = "added",
    limit: int = 60,
    start: int = 0,
    starts_with: str = "",
    refresh: bool = False,
):
    return browse_service.list_unified_movies(
        sort=sort,
        limit=limit,
        start=start,
        starts_with=starts_with,
        refresh=bool(refresh),
    )


@router.get("/browse/tv/series")
@_public_browse_response
def browse_tv_series(
    sort: str = "title_asc",
    limit: int = 60,
    start: int = 0,
    starts_with: str = "",
    refresh: bool = False,
):
    return browse_service.list_unified_series(
        sort=sort,
        limit=limit,
        start=start,
        starts_with=starts_with,
        refresh=bool(refresh),
    )


@router.get("/browse/tv/series/{series_id}/seasons")
@_public_browse_response
def browse_tv_series_seasons(series_id: str, refresh: bool = False):
    sid = str(series_id or "").strip()
    if not sid:
        raise HTTPException(status_code=400, detail="series_id is required")
    return browse_service.list_unified_series_seasons(sid, refresh=bool(refresh))


@router.get("/browse/tv/series/{series_id}/episodes")
@_public_browse_response
def browse_tv_series_episodes(
    series_id: str,
    season_id: str = "",
    season_number: int | None = None,
    refresh: bool = False,
):
    sid = str(series_id or "").strip()
    if not sid:
        raise HTTPException(status_code=400, detail="series_id is required")
    return browse_service.list_unified_series_episodes(
        sid,
        season_id=season_id,
        season_number=season_number,
        refresh=bool(refresh),
    )


@router.post("/browse/tv/series/{series_id}/play_all")
@_public_browse_response
def browse_tv_series_play_all(series_id: str, refresh: bool = False):
    sid = str(series_id or "").strip()
    if not sid:
        raise HTTPException(status_code=400, detail="series_id is required")
    try:
        return browse_service.play_all_unified_series(sid, refresh=bool(refresh))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None


@router.get("/browse/search")
@_public_browse_response
def browse_search(q: str = "", limit: int = 30, refresh: bool = False):
    query = str(q or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="q is required")
    return browse_service.search_unified_catalog(query, limit=limit, refresh=bool(refresh))


@router.get("/browse/item/{item_id}")
@_public_browse_response
def browse_item_detail(item_id: str, refresh: bool = False):
    iid = str(item_id or "").strip()
    if not iid:
        raise HTTPException(status_code=400, detail="item_id is required")
    try:
        item = browse_service.get_unified_item_detail(iid, refresh=bool(refresh))
    except PlexError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
    except Exception as exc:
        logger.warning(
            "browse_item_detail_failed item_id=%s err=%s",
            iid,
            jellyfin_receiver._sanitize_error_text(exc),
        )
        raise HTTPException(
            status_code=502, detail="Failed to load media item details"
        ) from None
    st = browse_service.status_summary()
    if not item:
        return JSONResponse(
            {
                "ok": False,
                "reason": "not_found",
                "item_id": iid,
                "connected": st["connected"],
            },
            status_code=404,
        )
    return {
        "ok": True,
        "item": item,
        "connected": st["connected"],
    }


@router.get("/browse/item/{item_id}/adjacent")
@_public_browse_response
def browse_item_adjacent(item_id: str, refresh: bool = False):
    iid = str(item_id or "").strip()
    if not iid:
        raise HTTPException(status_code=400, detail="item_id is required")
    nav = browse_service.get_unified_item_adjacent(iid, refresh=bool(refresh))
    st = browse_service.status_summary()
    return {
        "ok": True,
        "item_id": iid,
        "prev": nav.get("prev"),
        "next": nav.get("next"),
        "connected": st["connected"],
    }


@router.post("/browse/action")
@_public_browse_response
def browse_item_action(req: BrowseItemActionReq):
    iid = str(req.item_id or "").strip()
    if not iid:
        raise HTTPException(status_code=400, detail="item_id is required")
    try:
        return browse_service.perform_unified_action(
            iid,
            req.command,
            resume_pos=req.resume_pos,
            version_id=req.version_id,
            audio_id=req.audio_id,
            subtitle_id=req.subtitle_id,
        )
    except HTTPException:
        raise
    except PlexError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except Exception as exc:
        logger.warning(
            "browse_item_action_failed item_id=%s command=%s err=%s",
            iid,
            req.command,
            jellyfin_receiver._sanitize_error_text(exc),
        )
        raise HTTPException(status_code=502, detail="Failed to execute media action") from None


@router.get("/browse/artwork/{server_id}")
def browse_artwork(server_id: str, path: str = ""):
    try:
        artwork = browse_service.fetch_server_artwork(server_id, path)
    except PlexError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
    return Response(
        content=artwork.body,
        media_type=artwork.content_type,
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})


def _require_loopback_client(request: Request) -> None:
    client = getattr(request, "client", None)
    host = str(client.host if client is not None else "").strip().lower()
    if host in _LOOPBACK_HOSTS:
        return
    if host == "testclient" and getattr(getattr(request.app, "state", None), "testing", False):
        return
    raise HTTPException(status_code=403, detail="Stream proxy is local-only")


@router.get("/browse/stream/{server_id}")
def browse_stream(
    server_id: str,
    request: Request,
    path: str = "",
    exp: str = "",
    sig: str = "",
):
    _require_loopback_client(request)
    try:
        stream = browse_service.open_custom_plex_stream(
            server_id,
            path,
            range_header=str(request.headers.get("range") or ""),
            exp=exp,
            sig=sig,
        )
    except PlexError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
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
