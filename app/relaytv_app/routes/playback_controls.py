# SPDX-License-Identifier: GPL-3.0-only
"""Private, generation-bound controls for the local Qt display."""

from contextlib import contextmanager
import math
from typing import Literal, Self

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, model_validator

from .. import api_auth, playback_service, playback_tracks, player, state


async def _require_controls(request: Request) -> None:
    # Recheck after body parsing (a shell can be replaced in the meantime).
    if api_auth.check_api_token(request.headers.get("authorization")) is True:
        return
    if not api_auth.control_request_allowed(
        request.method,
        request.scope["route"].path,
        control_token=request.headers.get(api_auth.CONTROL_TOKEN_HEADER),
        client_host=request.client.host if request.client else "",
        testing=bool(getattr(request.app.state, "testing", False)),
    ):
        raise HTTPException(
            401, "api token required", headers={"WWW-Authenticate": "Bearer", **CONTROL_CACHE_HEADERS}
        )


router = APIRouter(dependencies=[Depends(_require_controls)])
CONTROL_CACHE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
    "Expires": "0",
}


class PlaybackControlReq(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    action: Literal[
        "toggle_pause", "seek", "seek_abs", "live", "next", "select_audio", "select_subtitle"
    ]
    playback_generation: str = Field(min_length=1, pattern=r"\S")
    paused: bool | None = None
    sec: FiniteFloat | None = None
    track_id: int | None = Field(default=None, ge=0)
    off: bool = False

    @model_validator(mode="after")
    def validate_action(self) -> Self:
        if self.paused is not None and self.action != "toggle_pause":
            raise ValueError("paused requires toggle_pause")
        if self.action in {"seek", "seek_abs"}:
            if self.sec is None:
                raise ValueError("seek requires sec")
            if self.action == "seek" and abs(self.sec) > 3600:
                raise ValueError("relative seek out of range")
            if self.action == "seek_abs" and self.sec < 0:
                raise ValueError("negative seek position")
        elif self.sec is not None:
            raise ValueError("sec requires seek or seek_abs")
        if self.off and self.action != "select_subtitle":
            raise ValueError("off requires select_subtitle")
        needs_id = self.action in {"select_audio", "select_subtitle"} and not self.off
        if (self.track_id is not None) != needs_id:
            raise ValueError("track_id required only for selecting a track")
        return self


@contextmanager
def _safe_errors():
    """Service errors can contain mpv arguments, provider URLs and credentials."""
    try:
        yield
    except playback_service.QueueAdvanceEmptyError:
        raise HTTPException(409, "No next item", headers=CONTROL_CACHE_HEADERS) from None
    except player.PlaybackSupersededError:
        raise HTTPException(409, "superseded", headers=CONTROL_CACHE_HEADERS) from None
    except HTTPException as exc:
        detail = (
            "superseded"
            if exc.status_code == 409 and exc.detail == "superseded"
            else "Playback control failed"
        )
        raise HTTPException(exc.status_code, detail, headers=CONTROL_CACHE_HEADERS) from None
    except Exception:
        raise HTTPException(500, "Playback control failed", headers=CONTROL_CACHE_HEADERS) from None


def _snapshot(discover_tracks: bool) -> dict:
    intent = player.current_playback_intent()
    with state.SESSION_LOCK:
        now = dict(state.NOW_PLAYING or {})
        session = state.SESSION_STATE
    runtime = player.qt_shell_runtime_telemetry()
    available = runtime.get("available") is not False and runtime.get("alive") is not False
    generation = playback_service.sample_generation(
        intent, now, session, runtime if available else player._qt_shell_runtime_snapshot() or {},
    )
    # Check for a replacement or automatic playlist advance during acquisition.
    playback_service.require_generation(generation)
    if not available:
        runtime = {}
    tracks = playback_tracks.cached_track_snapshot(now, runtime)
    if discover_tracks and tracks["needs_discovery"]:
        playback_tracks.discover_tracks_coalesced(now, expected_generation=generation)
        # Discovery can take several seconds. Refresh both the item and the clock.
        return _snapshot(False)

    caps = playback_service.playback_seek_capabilities(now, runtime)
    playing = session in ("playing", "paused")
    paused = runtime.get("mpv_runtime_paused")
    if not isinstance(paused, bool):
        paused = session == "paused"
    if playing:
        session = "paused" if paused else "playing"
    has_video = any(
        isinstance(row, dict)
        and row.get("type") == "video"
        and row.get("selected")
        and not row.get("albumart")
        for row in runtime.get("mpv_runtime_track_list") or []
    )
    with state.QUEUE_LOCK:
        queue_length = len(state.QUEUE)
    return {
        "ok": True,
        "playback_generation": generation,
        "state": session if session in ("playing", "paused", "closed") else "idle",
        "playing": playing,
        "paused": playing and paused,
        "has_video": playing and has_video,
        "queue_length": queue_length,
        "has_next": playback_service.has_next_item(runtime),
        "position": caps["position"],
        "duration": caps["duration"],
        "clock_offset": caps["clock_offset"],
        "clock_projected": caps["clock_projected"],
        "seekable": playing and caps["seekable"],
        "live": caps["live"],
        "can_skip_relative": playing and caps["can_skip_relative"],
        "dvr": caps["dvr"],
        "audio_tracks": tracks["audio_tracks"],
        "subtitle_tracks": tracks["subtitle_tracks"],
        "audio_count": tracks["audio_count"],
        "subtitle_count": tracks["subtitle_count"],
        "subtitle_state": tracks["subtitle_state"],
        "needs_discovery": tracks["needs_discovery"],
    }


@router.get("/x11/overlay/playback_controls")
def x11_overlay_playback_controls(response: Response, discover_tracks: bool = False):
    response.headers.update(CONTROL_CACHE_HEADERS)
    with _safe_errors():
        return _snapshot(discover_tracks)


def _execute(req: PlaybackControlReq) -> dict:
    generation = req.playback_generation
    playback_service.require_generation(generation)
    match req.action:
        case "toggle_pause":
            result, target = playback_service.set_paused(req.paused, expected_generation=generation)
            return {**result, "paused": target}
        case "seek":
            return playback_service.seek_relative(req.sec, expected_generation=generation)
        case "seek_abs":
            return playback_service.seek_absolute(req.sec, expected_generation=generation)
        case "live":
            return playback_service.seek_to_live(expected_generation=generation)
        case "next":
            return playback_service.advance_queue(
                mode="next",
                prefer_playlist_next=True,
                expected_generation=generation,
            )
        case "select_audio":
            return playback_tracks.select_audio_track(
                req.track_id,
                expected_generation=generation,
                persist_preference=False,
            )
        case "select_subtitle":
            return playback_tracks.select_subtitle_track(
                req.track_id,
                off=req.off,
                expected_generation=generation,
                persist_preference=False,
            )


@router.post("/x11/overlay/playback_control")
def x11_overlay_playback_control(req: PlaybackControlReq, response: Response):
    response.headers.update(CONTROL_CACHE_HEADERS)
    with _safe_errors():
        result = _execute(req)
        if result.get("superseded"):
            raise HTTPException(409, "superseded")
        if result.get("ok") is False or result.get("error", "success") != "success":
            raise HTTPException(500, "Playback control failed")
        payload = {
            "ok": True,
            "action": req.action,
            "playback_generation": playback_service.playback_generation(),
        }
        if req.action == "toggle_pause":
            payload["paused"] = bool(result["paused"])
        position = result.get("position")
        if type(position) in (int, float) and math.isfinite(position):
            payload["position"] = position
        if isinstance(result.get("ack_observed"), bool):
            payload["ack_observed"] = result["ack_observed"]
        reason = result.get("ack_reason")
        if reason in ("control_acknowledged", "control_pending", "playback_restarted"):
            payload["ack_reason"] = reason
        return payload
