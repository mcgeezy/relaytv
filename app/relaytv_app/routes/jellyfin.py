# SPDX-License-Identifier: GPL-3.0-only

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .. import playback_service, state
from ..integrations import browse_service, jellyfin_receiver, jellyfin_service
from . import settings as settings_routes


router = APIRouter()


def _public_response(payload):
    if isinstance(payload, (dict, list)):
        return browse_service.public_browse_payload(payload)
    return payload


class JellyfinAudioSelectReq(BaseModel):
    index: int


class JellyfinSubtitleSelectReq(BaseModel):
    index: int


class JellyfinCommandReq(BaseModel):
    action: str | None = None
    url: str | None = None
    start_pos: float | None = None
    use_ytdlp: bool = True
    payload: dict | None = None


class JellyfinItemActionReq(BaseModel):
    item_id: str
    command: str = "play_now"  # play_now|play_next|play_last|resume
    resume_pos: float | None = None
    media_source_id: str = ""
    audio_stream_index: str = ""
    subtitle_stream_index: str = ""


class JellyfinConnectReq(BaseModel):
    server_url: str
    api_key: str | None = None
    device_name: str | None = None
    heartbeat_sec: int | None = None
    register_now: bool = False


def _ui_event_push_jellyfin(event: str, **payload) -> None:
    from . import _ui_event_push_jellyfin as push_jellyfin_event

    push_jellyfin_event(event, **payload)


def _require_jellyfin_catalog_ready() -> dict[str, object]:
    st = jellyfin_receiver.status()
    if not bool(st.get("enabled")):
        raise HTTPException(status_code=503, detail="jellyfin integration disabled")
    if not bool(st.get("running")):
        raise HTTPException(status_code=503, detail="jellyfin integration not running")
    if not str(st.get("server_url") or "").strip():
        raise HTTPException(status_code=400, detail="jellyfin server_url not configured")
    return st


def _require_jellyfin_catalog_ready_for_playback() -> dict[str, object]:
    from . import _require_jellyfin_catalog_ready as require

    return require()


def _first_nonempty_str(values: list[str]) -> str:
    from . import _first_nonempty_str as helper

    return helper(values)


def _extract_jellyfin_item_id_from_url_raw(raw_url: str | None) -> str:
    from . import _extract_jellyfin_item_id_from_url_raw as helper

    return helper(raw_url)


def _extract_jellyfin_audio_stream_index_from_url(url: str) -> str:
    from . import _extract_jellyfin_audio_stream_index_from_url as helper

    return helper(url)


def _extract_jellyfin_subtitle_stream_index_from_url(url: str) -> str:
    from . import _extract_jellyfin_subtitle_stream_index_from_url as helper

    return helper(url)


def _jellyfin_runtime_selected_audio_stream(
    audio_streams: list[dict[str, object]],
) -> tuple[int | None, str]:
    from . import _jellyfin_runtime_selected_audio_stream as helper

    return helper(audio_streams)


def _jellyfin_runtime_selected_subtitle_stream(
    subtitle_streams: list[dict[str, object]],
) -> tuple[int | None, str, bool]:
    from . import _jellyfin_runtime_selected_subtitle_stream as helper

    return helper(subtitle_streams)


def _jellyfin_command_req(**kwargs):
    from . import JellyfinCommandReq

    return JellyfinCommandReq(**kwargs)


def _jellyfin_integration_command(req, *, guard=None) -> dict[str, object]:
    from . import jellyfin_integration_command as command

    if command is not jellyfin_integration_command:
        return command(req)
    return _jellyfin_integration_command_impl(req, guard=guard)


def _jellyfin_should_suppress_duplicate_ui_action(
    command: str, item_id: str, resume_pos: float | None
) -> bool:
    from . import _jellyfin_should_suppress_duplicate_ui_action as helper

    return helper(command, item_id, resume_pos)


def _reset_jellyfin_command_state() -> None:
    from . import _reset_jellyfin_command_state as reset

    reset()


def _jellyfin_integration_command_impl(
    req: JellyfinCommandReq, *, guard=None, command_source: str = "http_api"
) -> dict[str, object]:
    from . import _jellyfin_integration_command_impl as command

    if command_source == "http_api":
        return command(req, guard=guard)
    return command(req, guard=guard, command_source=command_source)


def _jellyfin_socket_command(
    action: str, payload: dict, *, guard=None, command_source: str = "http_api"
) -> dict[str, object]:
    """Execute a command that arrived over the Jellyfin control socket.

    Registered into the receiver so the socket reaches the same ingress the
    HTTP endpoint uses, rather than growing a second copy of command handling.
    """
    payload_copy = dict(payload) if isinstance(payload, dict) else {}
    start_pos = payload_copy.pop("_start_pos", None)
    use_ytdlp = bool(payload_copy.pop("_use_ytdlp", True))
    return _jellyfin_integration_command_impl(
        _jellyfin_command_req(
            action=action or None,
            start_pos=start_pos,
            use_ytdlp=use_ytdlp,
            payload=payload_copy,
        ),
        guard=guard,
        command_source=command_source,
    )


jellyfin_receiver.register_command_sink(_jellyfin_socket_command)


def _jellyfin_progress_snapshot() -> dict | None:
    from . import _jellyfin_progress_snapshot as snapshot

    return snapshot()


def _jellyfin_stopped_snapshot() -> dict | None:
    from . import _jellyfin_stopped_snapshot as snapshot

    return snapshot()


@router.get("/integrations/jellyfin/status")
def jellyfin_integration_status():
    """Jellyfin receiver integration status."""
    return jellyfin_receiver.status()


@router.post("/integrations/jellyfin/catalog/cache_clear")
def jellyfin_catalog_cache_clear():
    """Clear Jellyfin catalog cache for operator troubleshooting."""
    st = jellyfin_receiver.status()
    if not bool(st.get("enabled")):
        raise HTTPException(status_code=503, detail="jellyfin integration disabled")
    out = jellyfin_receiver.clear_catalog_cache(reason="manual_api")
    _ui_event_push_jellyfin(
        "catalog_cache_clear",
        refresh_active_tab=True,
        refresh_settings=True,
        refresh_status=True,
        reason="manual_api",
    )
    return {"ok": True, "status": out}


@router.post("/integrations/jellyfin/connect")
def jellyfin_integration_connect(req: JellyfinConnectReq):
    server_url = jellyfin_service.validate_server_url(req.server_url)
    settings_name = ""
    try:
        settings_name = str(
            (state.get_settings() if hasattr(state, "get_settings") else {}).get("device_name")
            or ""
        ).strip()
    except Exception:
        settings_name = ""
    settings_routes.clear_repointed_receiver_credentials(
        server_url,
        clear_api_key=(req.api_key is None),
    )
    out = jellyfin_receiver.connect(
        server_url=server_url,
        api_key=req.api_key,
        device_name=(req.device_name or settings_name or None),
        heartbeat_sec=req.heartbeat_sec,
    )
    if bool(req.register_now):
        out = dict(out)
        out["register"] = jellyfin_receiver.register_receiver_once()
    _reset_jellyfin_command_state()
    _ui_event_push_jellyfin(
        "connect", refresh_active_tab=True, refresh_settings=True, refresh_status=True
    )
    return out


@router.post("/integrations/jellyfin/disconnect")
def jellyfin_integration_disconnect():
    _reset_jellyfin_command_state()
    out = jellyfin_receiver.disconnect()
    _ui_event_push_jellyfin(
        "disconnect", refresh_active_tab=True, refresh_settings=True, refresh_status=True
    )
    return out


@router.post("/integrations/jellyfin/register")
def jellyfin_integration_register():
    """Force a single Jellyfin receiver registration handshake."""
    st = jellyfin_receiver.status()
    if not bool(st.get("enabled")):
        raise HTTPException(status_code=503, detail="jellyfin integration disabled")
    out = jellyfin_receiver.register_receiver_once()
    _ui_event_push_jellyfin(
        "register", refresh_active_tab=True, refresh_settings=True, refresh_status=True
    )
    if not bool(out.get("ok")):
        return JSONResponse(out, status_code=202)
    return out


@router.post("/integrations/jellyfin/push")
def jellyfin_integration_push():
    """
    Legacy Jellyfin plugin ingress retained only to emit a clear deprecation error.
    """
    raise HTTPException(
        status_code=410,
        detail="jellyfin plugin ingress deprecated; use RelayTV native Jellyfin client or /integrations/jellyfin/command",
    )


@router.post("/integrations/jellyfin/command")
def jellyfin_integration_command(req: JellyfinCommandReq):
    """Normalized Jellyfin command ingress (v1: Play/Stop/Pause/Resume/Seek/Next)."""
    return _public_response(_jellyfin_integration_command_impl(req))


@router.post("/integrations/jellyfin/heartbeat")
def jellyfin_integration_heartbeat():
    """Force a single Jellyfin progress heartbeat (debug/validation helper)."""
    st = jellyfin_receiver.status()
    if not bool(st.get("enabled")):
        raise HTTPException(status_code=503, detail="jellyfin integration disabled")
    out = jellyfin_receiver.send_progress_once()
    if not bool(out.get("ok")):
        return JSONResponse(out, status_code=202)
    return out


@router.get("/integrations/jellyfin/progress_snapshot")
def jellyfin_integration_progress_snapshot():
    """Return the current outbound Jellyfin progress payload (debug helper)."""
    st = jellyfin_receiver.status()
    if not bool(st.get("enabled")):
        raise HTTPException(status_code=503, detail="jellyfin integration disabled")
    payload = _jellyfin_progress_snapshot()
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "reason": "no_payload"}, status_code=202)
    return {"ok": True, "payload": payload}


@router.post("/integrations/jellyfin/stopped")
def jellyfin_integration_stopped():
    """Force a single Jellyfin playback-stopped report using current snapshot."""
    st = jellyfin_receiver.status()
    if not bool(st.get("enabled")):
        raise HTTPException(status_code=503, detail="jellyfin integration disabled")
    payload = _jellyfin_stopped_snapshot()
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "reason": "no_payload"}, status_code=202)
    out = jellyfin_receiver.send_playback_stopped_once(payload)
    if not (isinstance(out, dict) and out.get("suppressed_duplicate_stopped")):
        try:
            jellyfin_service.sync_user_watch_stopped(state.NOW_PLAYING, payload)
        except Exception:
            pass
    if not bool(out.get("ok")):
        return JSONResponse(out, status_code=202)
    return {"ok": True, "payload": payload, "result": out}


@router.get("/integrations/jellyfin/stopped_snapshot")
def jellyfin_integration_stopped_snapshot():
    """Return the current outbound Jellyfin playback-stopped payload (debug helper)."""
    st = jellyfin_receiver.status()
    if not bool(st.get("enabled")):
        raise HTTPException(status_code=503, detail="jellyfin integration disabled")
    payload = _jellyfin_stopped_snapshot()
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "reason": "no_payload"}, status_code=202)
    return {"ok": True, "payload": payload}


@router.get("/jellyfin/home")
def jellyfin_home(limit: int = 24, refresh: bool = False):
    st = _require_jellyfin_catalog_ready()
    lim = max(1, min(60, int(limit)))
    try:
        payload = jellyfin_receiver.get_home_rows(limit=lim, refresh=bool(refresh))
    except Exception as e:
        jellyfin_receiver.mark_error(str(e))
        raise HTTPException(status_code=502, detail="failed to fetch jellyfin home rows")
    refreshed = jellyfin_receiver.status()
    return _public_response(
        {
            "ok": True,
            "rows": payload.get("rows") if isinstance(payload, dict) else [],
            "generated_ts": payload.get("generated_ts") if isinstance(payload, dict) else None,
            "connected": bool(refreshed.get("connected")),
            "last_error": refreshed.get("last_error"),
            "device_name": st.get("device_name"),
        }
    )


@router.get("/jellyfin/search")
def jellyfin_search(q: str = "", limit: int = 30, refresh: bool = False):
    st = _require_jellyfin_catalog_ready()
    query = str(q or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="q is required")
    lim = max(1, min(100, int(limit)))
    try:
        payload = jellyfin_receiver.search_catalog(query, limit=lim, refresh=bool(refresh))
    except Exception as e:
        jellyfin_receiver.mark_error(str(e))
        raise HTTPException(status_code=502, detail="failed to search jellyfin catalog")
    refreshed = jellyfin_receiver.status()
    return _public_response(
        {
            "ok": True,
            "query": payload.get("query") if isinstance(payload, dict) else query,
            "count": int(payload.get("count") or 0) if isinstance(payload, dict) else 0,
            "items": payload.get("items") if isinstance(payload, dict) else [],
            "connected": bool(refreshed.get("connected")),
            "last_error": refreshed.get("last_error"),
            "device_name": st.get("device_name"),
        }
    )


@router.get("/jellyfin/movies")
def jellyfin_movies(
    sort: str = "added",
    limit: int = 60,
    start: int = 0,
    starts_with: str = "",
    refresh: bool = False,
):
    st = _require_jellyfin_catalog_ready()
    lim = max(1, min(5000, int(limit)))
    start_index = max(0, int(start))
    try:
        payload = jellyfin_receiver.list_movies(
            sort=str(sort or "added").strip().lower(),
            limit=lim,
            start_index=start_index,
            starts_with=str(starts_with or "").strip(),
            refresh=bool(refresh),
        )
    except Exception as e:
        jellyfin_receiver.mark_error(str(e))
        raise HTTPException(status_code=502, detail="failed to fetch jellyfin movies")
    refreshed = jellyfin_receiver.status()
    return _public_response(
        {
            "ok": True,
            "sort": payload.get("sort")
            if isinstance(payload, dict)
            else str(sort or "added").strip().lower(),
            "items": payload.get("items") if isinstance(payload, dict) else [],
            "count": int(payload.get("count") or 0) if isinstance(payload, dict) else 0,
            "start_index": int(payload.get("start_index") or start_index)
            if isinstance(payload, dict)
            else start_index,
            "limit": int(payload.get("limit") or lim) if isinstance(payload, dict) else lim,
            "next_start_index": payload.get("next_start_index")
            if isinstance(payload, dict)
            else None,
            "starts_with": str(payload.get("starts_with") or "")
            if isinstance(payload, dict)
            else str(starts_with or "").strip().upper(),
            "connected": bool(refreshed.get("connected")),
            "last_error": refreshed.get("last_error"),
            "device_name": st.get("device_name"),
        }
    )


@router.get("/jellyfin/tv/series")
def jellyfin_tv_series(
    sort: str = "title_asc",
    limit: int = 60,
    start: int = 0,
    starts_with: str = "",
    refresh: bool = False,
):
    st = _require_jellyfin_catalog_ready()
    lim = max(1, min(5000, int(limit)))
    start_index = max(0, int(start))
    try:
        payload = jellyfin_receiver.list_series(
            sort=str(sort or "title_asc").strip().lower(),
            limit=lim,
            start_index=start_index,
            starts_with=str(starts_with or "").strip(),
            refresh=bool(refresh),
        )
    except Exception as e:
        jellyfin_receiver.mark_error(str(e))
        raise HTTPException(status_code=502, detail="failed to fetch jellyfin series")
    refreshed = jellyfin_receiver.status()
    return _public_response(
        {
            "ok": True,
            "sort": payload.get("sort")
            if isinstance(payload, dict)
            else str(sort or "title_asc").strip().lower(),
            "items": payload.get("items") if isinstance(payload, dict) else [],
            "count": int(payload.get("count") or 0) if isinstance(payload, dict) else 0,
            "start_index": int(payload.get("start_index") or start_index)
            if isinstance(payload, dict)
            else start_index,
            "limit": int(payload.get("limit") or lim) if isinstance(payload, dict) else lim,
            "next_start_index": payload.get("next_start_index")
            if isinstance(payload, dict)
            else None,
            "starts_with": str(payload.get("starts_with") or "")
            if isinstance(payload, dict)
            else str(starts_with or "").strip().upper(),
            "connected": bool(refreshed.get("connected")),
            "last_error": refreshed.get("last_error"),
            "device_name": st.get("device_name"),
        }
    )


@router.get("/jellyfin/tv/series/{series_id}/seasons")
def jellyfin_tv_series_seasons(series_id: str, refresh: bool = False):
    _require_jellyfin_catalog_ready()
    sid = str(series_id or "").strip()
    if not sid:
        raise HTTPException(status_code=400, detail="series_id is required")
    try:
        payload = jellyfin_receiver.list_series_seasons(sid, refresh=bool(refresh))
    except Exception as e:
        jellyfin_receiver.mark_error(str(e))
        raise HTTPException(status_code=502, detail="failed to fetch jellyfin seasons")
    refreshed = jellyfin_receiver.status()
    return _public_response(
        {
            "ok": True,
            "series_id": sid,
            "seasons": payload.get("seasons") if isinstance(payload, dict) else [],
            "count": int(payload.get("count") or 0) if isinstance(payload, dict) else 0,
            "connected": bool(refreshed.get("connected")),
            "last_error": refreshed.get("last_error"),
        }
    )


@router.get("/jellyfin/tv/series/{series_id}/episodes")
def jellyfin_tv_series_episodes(
    series_id: str,
    season_id: str = "",
    season_number: int | None = None,
    refresh: bool = False,
):
    _require_jellyfin_catalog_ready()
    sid = str(series_id or "").strip()
    if not sid:
        raise HTTPException(status_code=400, detail="series_id is required")
    try:
        payload = jellyfin_receiver.list_series_episodes(
            sid,
            season_id=str(season_id or "").strip(),
            season_number=season_number,
            refresh=bool(refresh),
        )
    except Exception as e:
        jellyfin_receiver.mark_error(str(e))
        raise HTTPException(status_code=502, detail="failed to fetch jellyfin episodes")
    refreshed = jellyfin_receiver.status()
    return _public_response(
        {
            "ok": True,
            "series_id": sid,
            "season_id": payload.get("season_id")
            if isinstance(payload, dict)
            else str(season_id or "").strip(),
            "season_number": payload.get("season_number")
            if isinstance(payload, dict)
            else season_number,
            "episodes": payload.get("episodes") if isinstance(payload, dict) else [],
            "count": int(payload.get("count") or 0) if isinstance(payload, dict) else 0,
            "connected": bool(refreshed.get("connected")),
            "last_error": refreshed.get("last_error"),
        }
    )


@router.get("/jellyfin/item/{item_id}")
def jellyfin_item_detail(item_id: str, refresh: bool = False):
    _require_jellyfin_catalog_ready()
    iid = str(item_id or "").strip()
    if not iid:
        raise HTTPException(status_code=400, detail="item_id is required")
    try:
        item = jellyfin_receiver.get_item_detail(iid, refresh=bool(refresh))
    except Exception as e:
        jellyfin_receiver.mark_error(str(e))
        raise HTTPException(status_code=502, detail="failed to fetch jellyfin item detail")
    refreshed = jellyfin_receiver.status()
    if not item:
        return JSONResponse(
            {
                "ok": False,
                "reason": "not_found",
                "item_id": iid,
                "connected": bool(refreshed.get("connected")),
                "last_error": refreshed.get("last_error"),
            },
            status_code=404,
        )
    return _public_response(
        {
            "ok": True,
            "item": item,
            "connected": bool(refreshed.get("connected")),
            "last_error": refreshed.get("last_error"),
        }
    )


@router.get("/jellyfin/item/{item_id}/adjacent")
def jellyfin_item_adjacent(item_id: str, refresh: bool = False):
    _require_jellyfin_catalog_ready()
    iid = str(item_id or "").strip()
    if not iid:
        raise HTTPException(status_code=400, detail="item_id is required")
    try:
        nav = jellyfin_receiver.get_adjacent_episodes(iid, refresh=bool(refresh))
    except Exception as e:
        jellyfin_receiver.mark_error(str(e))
        raise HTTPException(status_code=502, detail="failed to fetch jellyfin adjacent episodes")
    refreshed = jellyfin_receiver.status()
    prev = nav.get("prev") if isinstance(nav, dict) and isinstance(nav.get("prev"), dict) else None
    nxt = nav.get("next") if isinstance(nav, dict) and isinstance(nav.get("next"), dict) else None
    return _public_response(
        {
            "ok": True,
            "item_id": iid,
            "prev": prev,
            "next": nxt,
            "connected": bool(refreshed.get("connected")),
            "last_error": refreshed.get("last_error"),
        }
    )


@router.post("/jellyfin/tv/series/{series_id}/play_all")
def jellyfin_tv_series_play_all(series_id: str, refresh: bool = False):
    _require_jellyfin_catalog_ready_for_playback()
    sid = str(series_id or "").strip()
    if not sid:
        raise HTTPException(status_code=400, detail="series_id is required")
    generation = jellyfin_receiver.config_generation()

    def still_current() -> bool:
        return jellyfin_receiver.config_generation() == generation

    with playback_service.queue_import():
        try:
            payload = jellyfin_receiver.list_series_episodes(sid, refresh=bool(refresh))
        except Exception as e:
            jellyfin_receiver.mark_error(str(e))
            raise HTTPException(status_code=502, detail="failed to fetch jellyfin series episodes")
        if not still_current():
            raise HTTPException(status_code=409, detail="jellyfin series play_all cancelled")
        with playback_service.queue_commit():
            pass
        episodes = (
            payload.get("episodes")
            if isinstance(payload, dict) and isinstance(payload.get("episodes"), list)
            else []
        )
        item_ids = [
            str(ep.get("item_id") or "").strip()
            for ep in episodes
            if isinstance(ep, dict) and str(ep.get("item_id") or "").strip()
        ]
        if not item_ids:
            raise HTTPException(status_code=404, detail="no episodes available for series")
        first = next(
            (
                ep
                for ep in episodes
                if isinstance(ep, dict) and str(ep.get("item_id") or "").strip() == item_ids[0]
            ),
            {},
        )
        out = _jellyfin_integration_command(
            _jellyfin_command_req(
                action="Play",
                payload={"ItemIds": item_ids, "PlayCommand": "PlayNow"},
                play_command="PlayNow",
                use_ytdlp=False,
            ),
            guard=still_current,
        )
        if isinstance(out, dict) and out.get("reason") == "session_retired":
            raise HTTPException(status_code=409, detail="jellyfin series play_all cancelled")
        series_title = str(first.get("series_name") or first.get("title") or "").strip()
        if isinstance(out, dict) and bool(out.get("cancelled")):
            return _public_response(
                {
                    "ok": True,
                    "cancelled": True,
                    "series_id": sid,
                    "series_title": series_title,
                    "queued_count": 0,
                    "started_item_id": item_ids[0],
                    "play_result": out,
                }
            )
        return _public_response(
            {
                "ok": bool(out.get("ok", True)) if isinstance(out, dict) else True,
                "series_id": sid,
                "series_title": series_title,
                "queued_count": max(0, len(item_ids) - 1),
                "started_item_id": item_ids[0],
                "play_result": out,
            }
        )


@router.post("/jellyfin/action")
def jellyfin_item_action(req: JellyfinItemActionReq):
    _require_jellyfin_catalog_ready_for_playback()
    item_id = str(req.item_id or "").strip()
    if not item_id:
        raise HTTPException(status_code=400, detail="item_id is required")
    command = str(req.command or "play_now").strip().lower()
    if command not in {"play_now", "play_next", "play_last", "resume"}:
        raise HTTPException(status_code=400, detail="unsupported command")

    payload: dict[str, object] = {"ItemId": item_id, "PlayCommand": "PlayNow"}
    if command == "play_next":
        payload["PlayCommand"] = "PlayNext"
    elif command == "play_last":
        payload["PlayCommand"] = "PlayLast"
    elif command == "resume":
        payload["PlayCommand"] = "Resume"
    mid = str(req.media_source_id or "").strip()
    if mid:
        payload["MediaSourceId"] = mid
    aidx = str(req.audio_stream_index or "").strip()
    if aidx:
        payload["AudioStreamIndex"] = aidx
    sidx = str(req.subtitle_stream_index or "").strip()
    if sidx:
        if sidx.lower() in {"off", "none", "disabled", "no"}:
            sidx = "-1"
        payload["SubtitleStreamIndex"] = sidx

    start_pos: float | None = None
    if command == "resume":
        if req.resume_pos is not None:
            try:
                rp = float(req.resume_pos)
                if rp > 0:
                    start_pos = rp
            except Exception:
                start_pos = None
        if start_pos is None:
            try:
                meta = jellyfin_service._get_item_detail_for_source(item_id, media_source_id=mid)
                rp2 = (
                    float(meta.get("resume_pos"))
                    if isinstance(meta, dict) and meta.get("resume_pos") is not None
                    else None
                )
                if rp2 is not None and rp2 > 0:
                    start_pos = rp2
            except Exception:
                start_pos = None

    if _jellyfin_should_suppress_duplicate_ui_action(command, item_id, start_pos):
        return {
            "ok": True,
            "action": "ui_suppressed",
            "suppressed_duplicate_ui_action": True,
            "ui_command": command,
            "item_id": item_id,
            "resolved_resume_pos": start_pos,
        }

    out = _jellyfin_integration_command(
        _jellyfin_command_req(
            action="Play",
            start_pos=start_pos,
            use_ytdlp=True,
            payload=payload,
        )
    )
    if isinstance(out, dict):
        out = dict(out)
        out["ui_command"] = command
        out["item_id"] = item_id
        out["resolved_resume_pos"] = start_pos
    return _public_response(out)


@router.get("/jellyfin/audio/options")
def jellyfin_audio_options(refresh: bool = False):
    _require_jellyfin_catalog_ready_for_playback()
    now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
    if not isinstance(now, dict) or not now:
        raise HTTPException(status_code=409, detail="no active now_playing item")
    provider = str(now.get("provider") or "").strip().lower()
    item_id = str(now.get("jellyfin_item_id") or "").strip()
    if not item_id:
        item_id = _extract_jellyfin_item_id_from_url_raw(str(now.get("url") or ""))
    if provider != "jellyfin" and not item_id:
        raise HTTPException(status_code=409, detail="now_playing is not a jellyfin item")
    if not item_id:
        raise HTTPException(status_code=409, detail="missing jellyfin item_id for current playback")
    media_source_id = _first_nonempty_str(
        [
            str(now.get("jellyfin_media_source_id") or "").strip(),
            jellyfin_service.extract_media_source_id_from_url(str(now.get("url") or "")),
        ]
    )
    try:
        detail = jellyfin_service._get_item_detail_for_source(
            item_id, media_source_id=media_source_id, refresh=bool(refresh)
        )
    except Exception as e:
        jellyfin_receiver.mark_error(str(e))
        raise HTTPException(status_code=502, detail="failed to fetch jellyfin stream options")

    audio_streams = (
        detail.get("audio_streams")
        if isinstance(detail, dict) and isinstance(detail.get("audio_streams"), list)
        else []
    )
    current_idx = _first_nonempty_str(
        [
            str(now.get("jellyfin_audio_stream_index") or "").strip(),
            _extract_jellyfin_audio_stream_index_from_url(str(now.get("url") or "")),
        ]
    )
    runtime_idx, runtime_lang = _jellyfin_runtime_selected_audio_stream(audio_streams)
    if runtime_idx is not None:
        current_idx = str(runtime_idx)
    selected_numeric: int | None = None
    try:
        if current_idx != "":
            selected_numeric = int(current_idx)
    except Exception:
        selected_numeric = None

    options: list[dict[str, object]] = []
    current_opt: dict[str, object] | None = None
    fallback_default: dict[str, object] | None = None
    fallback_first: dict[str, object] | None = None
    for row in audio_streams:
        if not isinstance(row, dict):
            continue
        try:
            idx_int = int(row.get("index"))
        except Exception:
            continue
        opt = {
            "index": idx_int,
            "language": str(row.get("language") or "").strip(),
            "display": str(row.get("display") or "").strip(),
            "is_default": bool(row.get("is_default")),
            "is_current": False,
        }
        if fallback_first is None:
            fallback_first = opt
        if bool(opt["is_default"]) and fallback_default is None:
            fallback_default = opt
        if selected_numeric is not None and idx_int == selected_numeric:
            opt["is_current"] = True
            current_opt = opt
        options.append(opt)

    if current_opt is None and fallback_default is not None:
        for opt in options:
            if int(opt.get("index")) == int(fallback_default.get("index")):
                opt["is_current"] = True
                current_opt = opt
                break
    if current_opt is None and fallback_first is not None:
        for opt in options:
            if int(opt.get("index")) == int(fallback_first.get("index")):
                opt["is_current"] = True
                current_opt = opt
                break

    current_lang = _first_nonempty_str(
        [
            str((current_opt or {}).get("language") or "").strip(),
            runtime_lang,
            str(now.get("jellyfin_audio_language") or "").strip(),
            str(now.get("audio_language") or "").strip(),
            str(detail.get("audio_language") if isinstance(detail, dict) else "").strip(),
        ]
    )
    return {
        "ok": True,
        "item_id": item_id,
        "current_audio_stream_index": (current_opt or {}).get("index"),
        "current_audio_language": current_lang,
        "options": options,
    }


@router.get("/jellyfin/subtitle/options")
def jellyfin_subtitle_options(refresh: bool = False):
    _require_jellyfin_catalog_ready_for_playback()
    now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
    if not isinstance(now, dict) or not now:
        raise HTTPException(status_code=409, detail="no active now_playing item")
    provider = str(now.get("provider") or "").strip().lower()
    item_id = str(now.get("jellyfin_item_id") or "").strip()
    if not item_id:
        item_id = _extract_jellyfin_item_id_from_url_raw(str(now.get("url") or ""))
    if provider != "jellyfin" and not item_id:
        raise HTTPException(status_code=409, detail="now_playing is not a jellyfin item")
    if not item_id:
        raise HTTPException(status_code=409, detail="missing jellyfin item_id for current playback")
    media_source_id = _first_nonempty_str(
        [
            str(now.get("jellyfin_media_source_id") or "").strip(),
            jellyfin_service.extract_media_source_id_from_url(str(now.get("url") or "")),
        ]
    )
    try:
        detail = jellyfin_service._get_item_detail_for_source(
            item_id, media_source_id=media_source_id, refresh=bool(refresh)
        )
    except Exception as e:
        jellyfin_receiver.mark_error(str(e))
        raise HTTPException(status_code=502, detail="failed to fetch jellyfin subtitle options")

    subtitle_streams = (
        detail.get("subtitle_streams")
        if isinstance(detail, dict) and isinstance(detail.get("subtitle_streams"), list)
        else []
    )
    current_idx = _first_nonempty_str(
        [
            str(now.get("jellyfin_subtitle_stream_index") or "").strip(),
            _extract_jellyfin_subtitle_stream_index_from_url(str(now.get("url") or "")),
        ]
    )
    runtime_idx, runtime_lang, runtime_off = _jellyfin_runtime_selected_subtitle_stream(
        subtitle_streams
    )
    if runtime_off:
        current_idx = "-1"
    elif runtime_idx is not None:
        current_idx = str(runtime_idx)
    current_is_off = current_idx == "-1"
    selected_numeric: int | None = None
    try:
        if not current_is_off and current_idx != "":
            selected_numeric = int(current_idx)
    except Exception:
        selected_numeric = None

    options: list[dict[str, object]] = [
        {
            "index": -1,
            "language": "",
            "display": "Off",
            "is_default": False,
            "is_current": current_is_off,
            "is_off": True,
        }
    ]
    current_opt: dict[str, object] | None = options[0] if current_is_off else None
    fallback_default: dict[str, object] | None = None
    fallback_first: dict[str, object] | None = None
    for row in subtitle_streams:
        if not isinstance(row, dict):
            continue
        try:
            idx_int = int(row.get("index"))
        except Exception:
            continue
        opt = {
            "index": idx_int,
            "language": str(row.get("language") or "").strip(),
            "display": str(row.get("display") or "").strip(),
            "is_default": bool(row.get("is_default")),
            "is_current": False,
            "is_off": False,
        }
        if fallback_first is None:
            fallback_first = opt
        if bool(opt["is_default"]) and fallback_default is None:
            fallback_default = opt
        if selected_numeric is not None and idx_int == selected_numeric:
            opt["is_current"] = True
            current_opt = opt
        options.append(opt)

    if current_opt is None and fallback_default is not None:
        for opt in options:
            if int(opt.get("index")) == int(fallback_default.get("index")):
                opt["is_current"] = True
                current_opt = opt
                break
    if current_opt is None and fallback_first is not None:
        for opt in options:
            if int(opt.get("index")) == int(fallback_first.get("index")):
                opt["is_current"] = True
                current_opt = opt
                break

    current_lang = (
        "off"
        if current_is_off
        else _first_nonempty_str(
            [
                str((current_opt or {}).get("language") or "").strip(),
                runtime_lang,
                str(now.get("jellyfin_subtitle_language") or "").strip(),
                str(now.get("subtitle_language") or "").strip(),
                str(detail.get("subtitle_language") if isinstance(detail, dict) else "").strip(),
            ]
        )
    )
    return {
        "ok": True,
        "item_id": item_id,
        "current_subtitle_stream_index": -1 if current_is_off else (current_opt or {}).get("index"),
        "current_subtitle_language": current_lang,
        "current_subtitle_off": current_is_off,
        "options": options,
    }


@router.post("/jellyfin/audio/select")
def jellyfin_audio_select(req: JellyfinAudioSelectReq):
    st = _require_jellyfin_catalog_ready_for_playback()
    return _public_response(jellyfin_service.switch_audio_track(req.index, server_status=st))


@router.post("/jellyfin/subtitle/select")
def jellyfin_subtitle_select(req: JellyfinSubtitleSelectReq):
    st = _require_jellyfin_catalog_ready_for_playback()
    return _public_response(jellyfin_service.switch_subtitle_track(req.index, server_status=st))
