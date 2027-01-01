# SPDX-License-Identifier: GPL-3.0-only
import inspect
import threading
import time
import uuid
from typing import Literal
from uuid import UUID

from urllib.parse import quote

from fastapi import APIRouter, HTTPException
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from .. import player, playback_service, public_media, resolver, state
from ..integrations import iptv_service
from ..integrations.plex_client import PlexError
from ._shared import (
    _annotate_upload_item as _shared_annotate_upload_item,
    _can_preserve_closed_session as _shared_can_preserve_closed_session,
    _capture_current_playback_state as _shared_capture_current_playback_state,
    _complete_temporary_playback as _shared_complete_temporary_playback,
    _control_ack_payload as _shared_control_ack_payload,
    _control_result_or_raise as _shared_control_result_or_raise,
    _discard_interrupted_playback_state as _shared_discard_interrupted_playback_state,
    _jellyfin_emit_stopped_hint as _shared_jellyfin_emit_stopped_hint,
    _resume_paused_current_session_in_place as _shared_resume_paused_current_session_in_place,
    _routes_seam,
    _seek_absolute_result as _shared_seek_absolute_result,
    _seek_relative_result as _shared_seek_relative_result,
    _seek_to_live_result as _shared_seek_to_live_result,
    _seek_transition_hold_sec as _shared_seek_transition_hold_sec,
    _smart_item_from_url as _shared_smart_item_from_url,
    _temporary_watchdog as _shared_temporary_watchdog,
    _tv_locale_settings as _shared_tv_locale_settings,
    logger as _shared_logger,
)
from .capabilities import (
    _idle_visual_surface_enabled_for_player as _caps_idle_visual_surface_enabled_for_player,
)
from .overlay import (
    _ensure_notification_surface as _overlay_ensure_notification_surface,
    _playback_notification_display_sec as _overlay_playback_notification_display_sec,
    _push_overlay_toast as _overlay_push_overlay_toast,
    _push_queue_added_toast_async as _overlay_push_queue_added_toast_async,
)
from .queue import maybe_queue_playlist
from .realtime import _ui_event_push_queue as _realtime_ui_event_push_queue
from .settings import ordered_settings_effects
from .status import _playback_state_fast_snapshot as _status_playback_state_fast_snapshot


router = APIRouter()

_PLAY_AT_MAX_DELAY_SEC = 86400.0
_PLAY_AT_MAX_PENDING = 16
_PLAY_AT_TIMERS_LOCK = threading.Lock()
_PLAY_AT_TIMERS: dict[str, threading.Timer] = {}


def cancel_scheduled_play_at_timers() -> int:
    """Cancel and clear all pending /play_at timers."""
    with _PLAY_AT_TIMERS_LOCK:
        timers = list(_PLAY_AT_TIMERS.values())
        _PLAY_AT_TIMERS.clear()
    for timer in timers:
        try:
            timer.cancel()
        except Exception:
            pass
    return len(timers)


class VolumeReq(BaseModel):
    delta: float | None = Field(default=None, allow_inf_nan=False)
    set: float | None = Field(default=None, allow_inf_nan=False)


class MuteReq(BaseModel):
    set: bool | None = None


class SeekReq(BaseModel):
    sec: float = Field(allow_inf_nan=False)


class SeekAbsReq(BaseModel):
    sec: float | None = Field(default=None, allow_inf_nan=False)
    live: bool = False


class PlayReq(BaseModel):
    url: str
    use_ytdlp: bool = True
    cec: bool = False


class SmartPlayReq(PlayReq):
    playlist_mode: Literal["auto", "video", "playlist"] = "auto"
    request_id: UUID | None = None



class PlayNowReq(BaseModel):
    """Play immediately, optionally preserving current playback."""

    url: str
    preserve_current: bool = True
    preserve_to: str = "queue_front"
    resume_current: bool = True
    reason: str | None = None
    title: str | None = None
    thumbnail: str | None = None
    thumbnail_local: str | None = None
    channel: str | None = None
    resume_pos: float | None = Field(default=None, allow_inf_nan=False)
    history_id: str | None = None
    resolved_source_url: str | None = None
    resolved_stream: str | None = None
    resolved_audio: str | None = None
    resolved_at: float | None = Field(default=None, allow_inf_nan=False)
    playlist_mode: Literal["auto", "video", "playlist"] = "auto"
    request_id: UUID | None = None


class ShareReq(BaseModel):
    """Payload for the share target's authenticated POST."""

    url: str | None = None
    link: str | None = None
    cec: bool = True


class PlayTemporaryReq(BaseModel):
    url: str
    resume: bool = True
    # Accepted for client compatibility; only "auto" exists and any value
    # behaves like it: restore the interrupted media when there was any,
    # otherwise stop the temporary clip on timeout or cancel.
    resume_mode: str = "auto"
    timeout_sec: float | None = Field(default=15.0, allow_inf_nan=False)
    volume_override: float | None = Field(default=None, allow_inf_nan=False)


class PlayAtReq(BaseModel):
    url: str
    start_at: float = Field(allow_inf_nan=False)


def _control_ack_payload(result: dict | None) -> dict[str, object]:
    return _routes_seam("_control_ack_payload", _shared_control_ack_payload)(result)


def _control_result_or_raise(result: dict | None, *, action: str) -> dict[str, object]:
    return _routes_seam("_control_result_or_raise", _shared_control_result_or_raise)(
        result, action=action
    )


def _annotate_upload_item(item: object) -> object:
    return _routes_seam("_annotate_upload_item", _shared_annotate_upload_item)(item)


def _seek_transition_hold_sec() -> float:
    return _routes_seam("_seek_transition_hold_sec", _shared_seek_transition_hold_sec)()


def _seek_relative_result(delta_sec: float) -> dict[str, object]:
    return _routes_seam("_seek_relative_result", _shared_seek_relative_result)(delta_sec)


def _seek_absolute_result(target_sec: float) -> dict[str, object]:
    return _routes_seam("_seek_absolute_result", _shared_seek_absolute_result)(target_sec)


def _seek_to_live_result() -> dict[str, object]:
    return _routes_seam("_seek_to_live_result", _shared_seek_to_live_result)()


def _playback_state_fast_snapshot() -> dict[str, object]:
    return _routes_seam("_playback_state_fast_snapshot", _status_playback_state_fast_snapshot)()


def _resume_paused_current_session_in_place(*, action: str = "resume") -> dict[str, object] | None:
    return _routes_seam(
        "_resume_paused_current_session_in_place",
        _shared_resume_paused_current_session_in_place,
    )(action=action)


def _playback_notification_display_sec() -> float:
    return _routes_seam(
        "_playback_notification_display_sec", _overlay_playback_notification_display_sec
    )()


def _push_overlay_toast(**kwargs) -> None:
    _routes_seam("_push_overlay_toast", _overlay_push_overlay_toast)(**kwargs)


def _ui_event_push_queue(
    action: str,
    queue: list[object] | None = None,
    queue_length: int | None = None,
    source: str = "api",
) -> None:
    _routes_seam("_ui_event_push_queue", _realtime_ui_event_push_queue)(
        action, queue=queue, queue_length=queue_length, source=source
    )


def _preserve_current_to_queue_front() -> dict | None:
    return playback_service.preserve_current_to_queue_front()


def _rollback_play_now_preserve(preserved: dict | None) -> None:
    rolled_back = playback_service.rollback_play_now_preserve(preserved)
    if rolled_back is None:
        return
    try:
        _ui_event_push_queue(
            "play_now_rollback",
            queue=rolled_back,
            queue_length=len(rolled_back),
            source="play_now",
        )
    except Exception:
        pass


def _discard_interrupted_playback_state(reason: str) -> None:
    _routes_seam(
        "_discard_interrupted_playback_state", _shared_discard_interrupted_playback_state
    )(reason)


def _stop_current_for_idle_or_desktop() -> bool:
    keep_qt_shell = bool(
        _idle_visual_surface_enabled_for_player()
        and getattr(player, "_qt_shell_backend_enabled", lambda: False)()
    )
    if keep_qt_shell:
        stopped_in_place = bool(playback_service.stop_keep_shell())
        if stopped_in_place:
            return True
    playback_service.stop_all(restart_splash=_idle_visual_surface_enabled_for_player())
    _ensure_notification_surface(wait_for_subscriber=False)
    return False


def _can_preserve_closed_session() -> bool:
    return _routes_seam("_can_preserve_closed_session", _shared_can_preserve_closed_session)()


def _idle_visual_surface_enabled_for_player() -> bool:
    return _routes_seam(
        "_idle_visual_surface_enabled_for_player",
        _caps_idle_visual_surface_enabled_for_player,
    )()


def _ensure_notification_surface(*, wait_for_subscriber: bool = False) -> None:
    _routes_seam("_ensure_notification_surface", _overlay_ensure_notification_surface)(
        wait_for_subscriber=wait_for_subscriber
    )


def _invoke_stopped_hint(
    position_sec: float | None = None,
    duration_sec: float | None = None,
    *,
    now: dict | None = None,
    playback_intent: int | None = None,
) -> None:
    fn = _jellyfin_emit_stopped_hint
    if now is not None or playback_intent is not None:
        try:
            sig = inspect.signature(fn)
            has_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            kwargs: dict[str, object] = {}
            if now is not None and (has_var_kw or "now" in sig.parameters):
                kwargs["now"] = now
            if playback_intent is not None and (
                has_var_kw or "playback_intent" in sig.parameters
            ):
                kwargs["playback_intent"] = playback_intent
            if kwargs:
                fn(position_sec, duration_sec, **kwargs)
                return
        except (TypeError, ValueError):
            pass
    fn(position_sec, duration_sec)


def _jellyfin_emit_stopped_hint(
    position_sec: float | None = None,
    duration_sec: float | None = None,
    *,
    now: dict | None = None,
    playback_intent: int | None = None,
) -> None:
    fn = _routes_seam("_jellyfin_emit_stopped_hint", _shared_jellyfin_emit_stopped_hint)
    if now is not None or playback_intent is not None:
        try:
            sig = inspect.signature(fn)
            has_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            kwargs: dict[str, object] = {}
            if now is not None and (has_var_kw or "now" in sig.parameters):
                kwargs["now"] = now
            if playback_intent is not None and (
                has_var_kw or "playback_intent" in sig.parameters
            ):
                kwargs["playback_intent"] = playback_intent
            if kwargs:
                fn(position_sec, duration_sec, **kwargs)
                return
        except (TypeError, ValueError):
            pass
    fn(position_sec, duration_sec)


def _next_track() -> dict:
    return next_track()


def _temporary_playback_stack() -> list[dict]:
    return _routes_seam("_TEMP_PLAYBACK_STACK", playback_service._TEMP_PLAYBACK_STACK)


def _temporary_playback_lock():
    return _routes_seam("_TEMP_PLAYBACK_LOCK", playback_service._TEMP_PLAYBACK_LOCK)


def _capture_current_playback_state() -> dict | None:
    return _routes_seam(
        "_capture_current_playback_state", _shared_capture_current_playback_state
    )()


def _complete_temporary_playback(frame_id: str, reason: str) -> bool:
    return _routes_seam("_complete_temporary_playback", _shared_complete_temporary_playback)(
        frame_id, reason
    )


def _temporary_watchdog(frame_id: str, timeout_sec: float | None) -> None:
    _routes_seam("_temporary_watchdog", _shared_temporary_watchdog)(frame_id, timeout_sec)


def _threading_module():
    return _routes_seam("threading", threading)


def _logger():
    return _routes_seam("logger", _shared_logger)


def _smart_item_from_url(
    url: str, *, start_pos: float | None = None, lightweight: bool = False
) -> dict:
    smart_item_from_url = _routes_seam("_smart_item_from_url", _shared_smart_item_from_url)
    if start_pos is not None:
        return smart_item_from_url(url, start_pos=start_pos, lightweight=lightweight)
    if lightweight:
        return smart_item_from_url(url, lightweight=True)
    return smart_item_from_url(url)


def _push_queue_added_toast_async(item: object, fallback_label: str) -> None:
    _routes_seam("_push_queue_added_toast_async", _overlay_push_queue_added_toast_async)(
        item, fallback_label
    )


def _safe_toast_label(*candidates: object) -> str:
    for candidate in candidates:
        text = str(candidate or "").strip()
        if not text:
            continue
        sanitized = public_media.sanitize_embedded_urls(text).strip()
        if sanitized:
            return sanitized
    return ""


def _tv_toast_t(key: str, **variables: object) -> str:
    from .. import i18n

    tv_locale_fn = _routes_seam("_tv_locale_settings", _shared_tv_locale_settings)
    return i18n.tv_t(key, settings_payload=tv_locale_fn(), **variables)


def _toast_playback_failure(exc: Exception, label: str) -> None:
    """Deliver a warn toast to the TV overlay when a direct play request fails."""
    text = None
    if isinstance(exc, player.YouTubeUpcomingError):
        reason = getattr(exc, "reason", "") or _tv_toast_t("tv.toast.reason_upcoming")
        text = (
            _tv_toast_t("tv.toast.cant_play_reason_titled", reason=reason, title=label)
            if label
            else _tv_toast_t("tv.toast.cant_play_reason", reason=reason)
        )
    elif isinstance(exc, player.YouTubeBotCheckError):
        text = (
            _tv_toast_t("tv.toast.cant_play_bot_check_titled", title=label)
            if label
            else _tv_toast_t("tv.toast.cant_play_bot_check")
        )
    elif isinstance(exc, player.YouTubePostLiveProcessingError):
        text = (
            _tv_toast_t("tv.toast.cant_play_processing_replay_titled", title=label)
            if label
            else _tv_toast_t("tv.toast.cant_play_processing_replay")
        )
    if text:
        try:
            _push_overlay_toast(
                text=text,
                duration=6.0,
                level="warn",
                icon="play",
            )
        except Exception:
            pass


@router.post("/play")
def play(req: PlayReq):
    """Immediate play; clears queue."""
    playback_service.suppress_auto_next(2.0)
    item = _smart_item_from_url(req.url or "")
    start_pos = item.get("resume_pos") if isinstance(item, dict) else None
    label = item.get("title") if isinstance(item, dict) else None
    try:
        now = playback_service.play_now(
            item,
            use_resolver=req.use_ytdlp,
            cec=req.cec,
            clear_queue=True,
            mode="play",
            start_pos=(float(start_pos) if start_pos is not None else None),
        )
    except Exception as exc:
        _toast_playback_failure(exc, _safe_toast_label(label, req.url))
        raise
    return {"status": "playing", "now_playing": _annotate_upload_item(now)}


@router.post("/next")
def next_track():
    try:
        result = dict(
            playback_service.advance_queue(
                mode="next", prefer_playlist_next=True, poll_sleep=time.sleep
            )
        )
    except playback_service.QueueAdvanceEmptyError:
        raise HTTPException(status_code=400, detail="Queue is empty")
    if result.get("method") == "dequeue_play_item":
        result.pop("method", None)
    if "now_playing" in result:
        result["now_playing"] = _annotate_upload_item(result.get("now_playing"))
    return result


def _play_now_item(
    item_or_text: dict[str, object] | str,
    *,
    request_url: str,
    preserve_current: bool = True,
    preserve_to: str = "queue_front",
    resume_current: bool = True,
    reason: str | None = None,
    title_hint: str | None = None,
    resume_pos: float | None = None,
    raise_on_superseded: bool = False,
    use_resolver: bool = True,
) -> dict:
    """Run the play-now transition without flattening an existing item.

    Public ``PlayNowReq`` callers intentionally expose only generic media
    fields. Internal callers such as queue playback already own a trusted,
    server-built item and must retain provider metadata needed for play-time
    resolution (for example IPTV catalog references).
    """
    playback_service.suppress_auto_next(2.0)

    preserved = None
    if (
        preserve_current
        and preserve_to == "queue_front"
        and resume_current
        and not playback_service.same_playback_item(
            state.NOW_PLAYING, item_or_text, right_url=request_url
        )
    ):
        preserved = _preserve_current_to_queue_front()

    player.clear_last_play_superseded()
    try:
        strict_options = {"raise_on_superseded": True} if raise_on_superseded else {}
        now = playback_service.play_now(
            item_or_text,
            use_resolver=use_resolver,
            cec=False,
            clear_queue=False,
            mode=(reason or "play_now"),
            start_pos=resume_pos,
            **strict_options,
        )
    except Exception as exc:
        if isinstance(exc, player.YouTubePostLiveProcessingError):
            playback_service.settle_play_now_preserve(preserved)
            _toast_playback_failure(exc, _safe_toast_label(title_hint, request_url))
            try:
                handoff = playback_service.advance_queue(
                    mode="play_next",
                    prefer_playlist_next=False,
                )
                now = handoff.get("now_playing") if isinstance(handoff, dict) else None
            except playback_service.QueueAdvanceEmptyError:
                player._handle_playback_idle_no_queue()
                now = None
            with state.QUEUE_LOCK:
                qlen = len(state.QUEUE)
                queue_snapshot = list(state.QUEUE)
            _ui_event_push_queue(
                "play_now",
                queue=queue_snapshot,
                queue_length=qlen,
                source="post_live_skip",
            )
            return {
                "ok": True,
                "action": "skipped_post_live_processing",
                "now_playing": _annotate_upload_item(now),
                "preserved": _annotate_upload_item(preserved),
                "queue_length": qlen,
            }
        _rollback_play_now_preserve(preserved)
        _toast_playback_failure(exc, _safe_toast_label(title_hint, request_url))
        raise
    if player.last_play_superseded():
        _rollback_play_now_preserve(preserved)
        with state.QUEUE_LOCK:
            qlen = len(state.QUEUE)
        return {
            "ok": True,
            "action": "superseded",
            "now_playing": _annotate_upload_item(now),
            "preserved": None,
            "queue_length": qlen,
        }
    removed_redundant = playback_service.settle_play_now_preserve(preserved, now)
    if removed_redundant:
        preserved = None
    try:
        title = now.get("title") if isinstance(now, dict) else None
        _push_overlay_toast(
            text=_tv_toast_t(
                "tv.toast.playing_now",
                title=_safe_toast_label(title, title_hint, request_url),
            ),
            duration=_playback_notification_display_sec(),
            level="success",
            icon="play",
            media_item=now,
            image_url=(now.get("thumbnail_local") or now.get("thumbnail"))
            if isinstance(now, dict)
            else None,
        )
    except Exception:
        pass
    with state.QUEUE_LOCK:
        qlen = len(state.QUEUE)
        queue_snapshot = list(state.QUEUE)
    if preserved is not None or removed_redundant or qlen:
        _ui_event_push_queue("play_now", queue=queue_snapshot, queue_length=qlen, source="play_now")
    return {
        "ok": True,
        "action": "played",
        "now_playing": _annotate_upload_item(now),
        "preserved": _annotate_upload_item(preserved),
        "queue_length": qlen,
    }


@router.post("/play_now")
def play_now(req: PlayNowReq):
    """Play immediately, optionally preserving the currently playing item."""
    playlist = maybe_queue_playlist(req, action="play_now")
    if playlist is not None:
        return playlist
    item_or_text: dict[str, object] | str = req.url
    if (
        req.title
        or req.thumbnail
        or req.thumbnail_local
        or req.channel
        or req.resume_pos is not None
        or req.history_id
        or req.resolved_stream
    ):
        item: dict[str, object] = {"url": req.url}
        if req.title:
            item["title"] = req.title
        if req.thumbnail:
            item["thumbnail"] = req.thumbnail
        if req.thumbnail_local:
            item["thumbnail_local"] = req.thumbnail_local
        if req.channel:
            item["channel"] = req.channel
        if req.history_id:
            item["history_id"] = req.history_id
        if req.resolved_stream:
            validated_stream = resolver.validate_resolved_stream_url(req.resolved_stream)
            validated_audio = (
                resolver.validate_resolved_stream_url(req.resolved_audio)
                if req.resolved_audio and req.resolved_audio.strip()
                else ""
            )
            if req.resolved_at is not None:
                resolved_at = float(req.resolved_at)
                if resolved_at <= 0.0 or resolved_at > (time.time() + 1.0):
                    raise HTTPException(status_code=400, detail="Invalid resolved_at timestamp")
            item["_resolved_source_url"] = (req.resolved_source_url or req.url or "").strip()
            item["_resolved_stream"] = validated_stream
            if validated_audio:
                item["_resolved_audio"] = validated_audio
            if req.resolved_at is not None:
                item["_resolved_at"] = float(req.resolved_at)
        item_or_text = item
    return _play_now_item(
        item_or_text,
        request_url=req.url,
        preserve_current=req.preserve_current,
        preserve_to=req.preserve_to,
        resume_current=req.resume_current,
        reason=req.reason,
        title_hint=req.title,
        resume_pos=req.resume_pos,
    )


@router.post("/play_temporary")
def play_temporary(req: PlayTemporaryReq):
    playback_service.suppress_auto_next(2.0)
    # The frame owns playback only under its own generation; any later
    # command claims a newer one and retires the frame instead of being
    # restored over. The claim is conditional on nothing having taken
    # playback while the snapshot was read.
    try:
        frame = playback_service.begin_temporary_playback(
            _capture_current_playback_state, resume=bool(req.resume)
        )
    except playback_service.TemporaryPlaybackConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    frame_id = str(frame["id"])
    intent = int(frame["intent"])

    if req.volume_override is not None:
        try:
            player.mpv_set("volume", max(0.0, min(200.0, float(req.volume_override) * 100.0)))
        except Exception:
            pass

    stack = _temporary_playback_stack()

    try:
        now = playback_service.play_now(
            req.url,
            use_resolver=True,
            cec=False,
            clear_queue=False,
            mode="play_temporary",
            playback_intent=intent,
        )
    except Exception as exc:
        with _temporary_playback_lock():
            if stack and stack[-1].get("id") == frame_id:
                stack.pop()
        _toast_playback_failure(exc, _safe_toast_label(req.url))
        raise
    try:
        title = now.get("title") if isinstance(now, dict) else None
        _push_overlay_toast(
            text=_tv_toast_t(
                "tv.toast.temporary_playback",
                title=_safe_toast_label(title, req.url),
            ),
            duration=_playback_notification_display_sec(),
            level="warn",
            icon="play",
            media_item=now,
            image_url=(now.get("thumbnail_local") or now.get("thumbnail"))
            if isinstance(now, dict)
            else None,
        )
    except Exception:
        pass
    timeout = (
        float(req.timeout_sec) if req.timeout_sec is not None and req.timeout_sec > 0 else None
    )
    _threading_module().Thread(
        target=_temporary_watchdog, args=(frame_id, timeout), daemon=True
    ).start()
    return {
        "ok": True,
        "temporary_id": frame_id,
        "now_playing": _annotate_upload_item(now),
        "stack_depth": len(stack),
    }


@router.post("/play_temporary/cancel")
def play_temporary_cancel():
    stack = _temporary_playback_stack()
    # Frames a newer command already superseded are not cancellable: there is
    # nothing left to restore over the user's later choice.
    frame_id = playback_service.active_temporary_frame_id()
    if not frame_id:
        raise HTTPException(status_code=400, detail="No temporary playback in progress")
    restored = _complete_temporary_playback(frame_id, reason="cancel")
    return {"ok": restored, "stack_depth": len(stack)}


@router.post("/play_at")
def play_at(req: PlayAtReq):
    validated_url = resolver.validate_user_url(req.url or "")
    delay = float(req.start_at) - time.time()
    if delay > _PLAY_AT_MAX_DELAY_SEC:
        raise HTTPException(
            status_code=400,
            detail=f"start_at cannot be more than {int(_PLAY_AT_MAX_DELAY_SEC)} seconds in the future",
        )
    delay = max(0.0, delay)
    timer_id = uuid.uuid4().hex

    def _delayed_play() -> None:
        with _PLAY_AT_TIMERS_LOCK:
            if _PLAY_AT_TIMERS.pop(timer_id, None) is None:
                return
        try:
            playback_service.play_now(
                validated_url, use_resolver=True, cec=False, clear_queue=False, mode="play_at"
            )
        except Exception as e:
            _logger().warning("play_at_failed start_at=%s error=%s", req.start_at, e)

    timer = _threading_module().Timer(delay, _delayed_play)
    timer.daemon = True
    with _PLAY_AT_TIMERS_LOCK:
        if len(_PLAY_AT_TIMERS) >= _PLAY_AT_MAX_PENDING:
            raise HTTPException(
                status_code=429,
                detail="Too many scheduled play_at requests",
            )
        _PLAY_AT_TIMERS[timer_id] = timer
    try:
        timer.start()
    except Exception:
        with _PLAY_AT_TIMERS_LOCK:
            _PLAY_AT_TIMERS.pop(timer_id, None)
        raise
    return {
        "ok": True,
        "url": public_media.sanitize_public_url(validated_url),
        "start_at": req.start_at,
    }


@router.post("/previous")
def previous():
    """Back button semantics."""
    if player.is_playing():
        try:
            with player.MPV_LOCK:
                pos = player.mpv_get("time-pos")
            if pos is not None and float(pos) > 5.0:
                with player.seek_command():
                    player.mpv_command(["seek", 0.0, "absolute"])
                    player.note_playback_seek(0.0)
                return {"ok": True, "action": "restart"}
        except Exception:
            pass

    cur_now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
    cur_url = None
    if isinstance(cur_now, dict):
        u = cur_now.get("url")
        if isinstance(u, str) and u.strip():
            cur_url = u.strip()

    chosen = None
    chosen_idx = 0
    with state.HISTORY_LOCK:
        for i, it in enumerate(state.HISTORY):
            if not isinstance(it, dict):
                continue
            u = it.get("url")
            has_url = isinstance(u, str) and bool(u.strip())
            has_catalog_ref = bool(it.get("plex_item_id")) or (
                bool(it.get("iptv_source_id")) and bool(it.get("iptv_channel_id"))
            )
            if not has_url and not has_catalog_ref:
                continue
            if cur_now is not None and playback_service.same_playback_item(
                cur_now, it, left_url=cur_url, right_url=(u.strip() if has_url else None)
            ):
                continue
            chosen = dict(it)
            chosen_idx = i
            state.HISTORY.pop(i)
            break
    if chosen is None:
        raise HTTPException(status_code=400, detail="No previous history item")
    try:
        state.persist_history()
    except Exception:
        pass

    def _restore_history_entry() -> None:
        with state.HISTORY_LOCK:
            state.HISTORY.insert(min(chosen_idx, len(state.HISTORY)), chosen)
        try:
            state.persist_history()
        except Exception:
            pass

    resume_pos = None
    try:
        raw_resume = chosen.get("resume_pos")
        resume_pos = float(raw_resume) if raw_resume is not None else None
    except Exception:
        resume_pos = None

    if chosen.get("iptv_source_id") and chosen.get("iptv_channel_id"):
        try:
            iptv_item = iptv_service.resolve_queue_item({**chosen, "provider": "iptv"})
            return _play_now_item(
                iptv_item,
                request_url=str(iptv_item.get("url") or ""),
                preserve_current=True,
                reason="previous",
                title_hint=str(iptv_item.get("title") or "").strip() or None,
                resume_pos=resume_pos,
                use_resolver=False,
            )
        except Exception:
            _restore_history_entry()
            raise

    if chosen.get("plex_item_id"):
        plex_item = {
            **chosen,
            "provider": "plex",
            "url": str(chosen.get("url") or "https://plex.invalid/item").strip()
            or "https://plex.invalid/item",
        }
        try:
            return _play_now_item(
                plex_item,
                request_url=str(plex_item.get("url") or "https://plex.invalid/item"),
                preserve_current=True,
                reason="previous",
                title_hint=str(plex_item.get("title") or "").strip() or None,
                resume_pos=resume_pos,
                use_resolver=False,
            )
        except PlexError as exc:
            _restore_history_entry()
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        except Exception:
            _restore_history_entry()
            raise

    try:
        return play_now(
            PlayNowReq(
                url=str(chosen.get("url") or "").strip(),
                preserve_current=True,
                reason="previous",
                title=str(chosen.get("title") or "").strip() or None,
                thumbnail=str(chosen.get("thumbnail") or "").strip() or None,
                thumbnail_local=str(chosen.get("thumbnail_local") or "").strip() or None,
                channel=str(chosen.get("channel") or "").strip() or None,
                resume_pos=resume_pos,
                history_id=str(chosen.get("history_id") or "").strip() or None,
            )
        )
    except Exception:
        _restore_history_entry()
        raise


@router.post("/share")
def share(req: ShareReq):
    """Play a shared link immediately, clearing the queue.

    The share target itself is the GET below; this is the endpoint it hands
    off to, and the one API clients should call.
    """
    shared = (req.url or req.link or "").strip()
    if not shared:
        raise HTTPException(status_code=400, detail="Missing url or link")
    item = _smart_item_from_url(shared)
    start_pos = item.get("resume_pos") if isinstance(item, dict) else None
    try:
        now = playback_service.play_now(
            item,
            use_resolver=True,
            cec=req.cec,
            clear_queue=True,
            mode="share",
            start_pos=(float(start_pos) if start_pos is not None else None),
        )
    except Exception as exc:
        label = item.get("title") if isinstance(item, dict) else None
        _toast_playback_failure(exc, _safe_toast_label(label, shared))
        raise
    return {
        "status": "playing",
        "now_playing": _annotate_upload_item(now),
        "source": "share_target",
    }


@router.get("/share")
def share_target(url: str | None = None, link: str | None = None, cec: bool = True):
    """Hand a shared link to the UI instead of playing it.

    This is the PWA share target (``routes/assets.py``, web app manifest),
    which the Web Share Target API can only declare as a GET and which reaches
    us as a plain browser navigation carrying no ``Authorization`` header.

    It used to clear the queue and start playback directly. That made every
    install — token or not — drivable by any page the operator visited, since
    an ``<img src>`` or a prefetch issues the GET and the side effect lands
    even though the browser discards the response. Authenticating the route
    would not have helped: the share target cannot send a header, so it would
    simply have stopped working.

    Redirecting keeps the share target intact and moves the side effect onto
    the UI's authenticated JSON POST, which a cross-origin page cannot forge
    without a CORS preflight this app never answers. ``cec`` is accepted for
    URL compatibility; callers that need it should POST.
    """
    shared = (url or link or "").strip()
    if not shared:
        raise HTTPException(status_code=400, detail="Missing url or link query parameter")
    # 303 so the redirect is a GET regardless of how the share target arrived.
    return RedirectResponse(f"/ui?share={quote(shared, safe='')}", status_code=303)


@router.post("/smart")
def smart(req: SmartPlayReq):
    playlist = maybe_queue_playlist(req, action="smart")
    if playlist is not None:
        return playlist
    playback_service.suppress_auto_next(2.0)
    if player.is_playing():
        item = _smart_item_from_url(req.url or "", lightweight=True)
        qlen, _queue_snapshot = playback_service.queue_item(item)
        try:
            _push_queue_added_toast_async(item, _safe_toast_label(req.url) or "item")
        except Exception:
            pass
        return {
            "status": "queued",
            "item": _annotate_upload_item(item),
            "queue_length": qlen,
            "now_playing": _annotate_upload_item(state.NOW_PLAYING),
        }

    item = _smart_item_from_url(req.url or "")
    start_pos = item.get("resume_pos") if isinstance(item, dict) else None
    now = playback_service.play_now(
        item,
        use_resolver=req.use_ytdlp,
        cec=req.cec,
        clear_queue=True,
        mode="smart_play",
        start_pos=(float(start_pos) if start_pos is not None else None),
    )
    return {"status": "playing", "now_playing": _annotate_upload_item(now)}


@router.post("/now_playing/clear")
def clear_now_playing():
    """Discard current now-playing item; advance queue or return to idle/desktop."""
    _discard_interrupted_playback_state("now_playing_clear")
    with state.QUEUE_LOCK:
        has_queue = bool(state.QUEUE)
    if has_queue:
        return _next_track()

    playback_service.suppress_auto_next(3600 * 24)
    with player.MPV_LOCK:
        stopped_in_place = _stop_current_for_idle_or_desktop()
    playback_service.clear_session()
    return {
        "status": "cleared",
        "resume_available": False,
        "kept_player_shell": bool(stopped_in_place),
    }


@router.post("/close")
def close():
    """Close the player but keep session resumable (queue preserved)."""
    with ordered_settings_effects({"idle_dashboard_enabled"}):
        intent = player.current_playback_intent()
        result = _close_with_notifications(
            idle_surface_enabled=_idle_visual_surface_enabled_for_player(),
            keep_shell_allowed=player.qt_shell_backend_enabled(),
            expected_intent=intent,
        )
    return {
        "status": "superseded" if result["superseded"] else ("closed" if result["preserve_resume"] else "idle"),
        "resume_available": result["preserve_resume"],
        "position": result["position"],
        "kept_player_shell": bool(result["stopped_in_place"]),
    }


def _close_with_notifications(
    *, idle_surface_enabled: bool, keep_shell_allowed: bool, expected_intent: int,
) -> dict:
    result = playback_service.close_current(
        idle_surface_enabled=idle_surface_enabled,
        keep_shell_allowed=keep_shell_allowed,
        expected_intent=expected_intent,
    )
    if not result["closed_playback"]:
        return result
    if not result["stopped_in_place"] and player.playback_intent_current(result["stopped_intent"]):
        _ensure_notification_surface(wait_for_subscriber=False)
    if result["preserve_resume"] and result["stopped_now"] is not None:
        _invoke_stopped_hint(
            result["position"],
            result["duration"],
            now=result.get("stopped_now"),
            playback_intent=result.get("stopped_intent"),
        )
    return result


@router.post("/resume/clear")
def clear_resumable_session():
    """Clear retained now-playing/resume state and return to idle."""
    playback_service.suppress_auto_next(3600 * 24)
    _discard_interrupted_playback_state("resume_clear")
    with player.MPV_LOCK:
        # Keep an already-idle dashboard shell alive; no queue advancement here.
        _stop_current_for_idle_or_desktop()
    playback_service.clear_session()
    return {"status": "cleared", "resume_available": False}


@router.post("/resume_session")
def resume_session():
    """Resume a previously closed session (best-effort)."""
    if getattr(state, "SESSION_STATE", "idle") != "closed":
        raise HTTPException(status_code=400, detail="No closed session to resume")
    if not state.NOW_PLAYING:
        raise HTTPException(status_code=400, detail="No item to resume")

    _resumed, resume_result = playback_service.resume_session()
    return {
        "status": "resumed",
        "now_playing": _annotate_upload_item(state.NOW_PLAYING),
        **_control_ack_payload(resume_result),
    }


@router.post("/stop")
def stop():
    """User stop with resume support; always return to idle visuals."""
    stop_hint_now = state.NOW_PLAYING if isinstance(state.NOW_PLAYING, dict) else None
    emit_stopped_hint = isinstance(stop_hint_now, dict) and bool(
        stop_hint_now.get("jellyfin_item_id")
    )

    result = playback_service.stop_current()
    pos = result["position"]
    stopped_now = result.get("stopped_now") or stop_hint_now
    stopped_intent = result.get("stopped_intent")
    if result["preserve_resume"]:
        _invoke_stopped_hint(
            pos,
            result["duration"],
            now=stopped_now,
            playback_intent=stopped_intent,
        )
        return {"status": "stopped", "resume_available": bool(state.NOW_PLAYING), "position": pos}

    if emit_stopped_hint:
        _invoke_stopped_hint(
            pos,
            result["duration"],
            now=stopped_now,
            playback_intent=stopped_intent,
        )
    return {
        "status": ("stopped" if emit_stopped_hint else "idle"),
        "resume_available": False,
        "position": pos,
    }


@router.post("/pause")
def pause():
    result, _target = playback_service.set_paused(True)
    result = _control_result_or_raise(result, action="pause")
    return {"ok": True, "paused": True, **_control_ack_payload(result)}


@router.post("/resume")
def resume():
    result, _target = playback_service.set_paused(False)
    result = _control_result_or_raise(result, action="resume")
    return {"ok": True, "paused": False, **_control_ack_payload(result)}


@router.post("/toggle_pause")
def toggle_pause():
    result, target = playback_service.set_paused()
    result = _control_result_or_raise(result, action="toggle_pause")
    return {"ok": True, "paused": target, **_control_ack_payload(result)}


@router.post("/playback/play")
def playback_play():
    """
    User-facing Play semantics:
      - If mpv is running: toggle pause/resume
      - Else if current session is resumable and NOW_PLAYING exists: resume at saved position
      - Else: play next item from queue (if any)
    """
    # If already playing, behave as play/pause for stale clients that still call
    # /playback/play instead of /playback/toggle.
    if player.is_playing():
        result, target = playback_service.set_paused()
        result = _control_result_or_raise(result, action="playback_play")
        return {
            "ok": True,
            "action": ("pause" if target else "resume"),
            "paused": target,
            "now_playing": _annotate_upload_item(state.NOW_PLAYING),
            **_control_ack_payload(result),
        }

    paused_resume = _resume_paused_current_session_in_place(action="resume")
    if paused_resume is not None:
        return paused_resume

    # If runtime dropped out but app state still has a resumable current item,
    # prefer resuming that item over consuming the queue.
    sess = str(getattr(state, "SESSION_STATE", "idle") or "idle").strip().lower()
    if sess in {"closed", "paused", "playing"} and state.NOW_PLAYING:
        resumed, resume_result = playback_service.resume_session()
        return {
            "ok": True,
            "action": "resume_session",
            "now_playing": _annotate_upload_item(state.NOW_PLAYING or resumed),
            **(_control_ack_payload(resume_result) if resume_result else {}),
        }

    # Else: play next queue item.
    try:
        handoff = playback_service.advance_queue(mode="play_next", prefer_playlist_next=False)
    except playback_service.QueueAdvanceEmptyError:
        raise HTTPException(status_code=400, detail="Queue is empty")
    return {
        "ok": True,
        "action": "play_next",
        "now_playing": _annotate_upload_item(handoff.get("now_playing")),
    }


@router.post("/playback/toggle")
def playback_toggle():
    """
    Single button behavior:
      - If playing: toggle pause
      - If not playing: behave like /playback/play
    """
    if player.is_playing():
        result, target = playback_service.set_paused()
        result = _control_result_or_raise(result, action="toggle_pause")
        return {
            "ok": True,
            "action": "toggle_pause",
            "paused": target,
            **_control_ack_payload(result),
        }
    return playback_play()


@router.post("/seek")
def seek(req: SeekReq):
    hold_sec = _seek_transition_hold_sec()
    playback_service.suppress_auto_next(hold_sec, extend_only=True)
    try:
        player._mark_playback_transition(hold_sec)
    except Exception:
        pass
    result = _seek_relative_result(float(req.sec))
    extra = {"action": "live"} if (isinstance(result, dict) and result.get("action") == "live") else {}
    return {"ok": True, "seeked": req.sec, **extra, **_control_ack_payload(result)}


@router.post("/seek_abs")
def seek_abs(req: SeekAbsReq):
    hold_sec = _seek_transition_hold_sec()
    playback_service.suppress_auto_next(hold_sec, extend_only=True)
    try:
        player._mark_playback_transition(hold_sec)
    except Exception:
        pass
    if req.live or req.sec is None:
        result = _seek_to_live_result()
        return {"ok": True, "action": "live", **_control_ack_payload(result)}
    result = _seek_absolute_result(float(req.sec))
    return {"ok": True, "seeked_to": req.sec, **_control_ack_payload(result)}


@router.post("/playback/live")
def playback_live():
    if not player.is_playing():
        raise HTTPException(status_code=409, detail="Not playing")
    hold_sec = _seek_transition_hold_sec()
    playback_service.suppress_auto_next(hold_sec, extend_only=True)
    try:
        player._mark_playback_transition(hold_sec)
    except Exception:
        pass
    result = _seek_to_live_result()
    return {"ok": True, "action": "live", **_control_ack_payload(result)}


@router.post("/volume")
def volume(req: VolumeReq):
    if req.set is not None:
        v = max(0.0, min(200.0, float(req.set)))
        result = _control_result_or_raise(player.mpv_set_result("volume", v), action="volume")
        state.update_settings({"volume": v})
        return {"ok": True, "volume": v, **_control_ack_payload(result)}
    if req.delta is not None:
        cur = float(player.mpv_get("volume") or 0.0)
        v = max(0.0, min(200.0, cur + float(req.delta)))
        result = _control_result_or_raise(player.mpv_set_result("volume", v), action="volume")
        state.update_settings({"volume": v})
        return {"ok": True, "volume": v, **_control_ack_payload(result)}
    raise HTTPException(status_code=400, detail="Provide delta or set")


@router.post("/mute")
def mute(req: MuteReq):
    """Toggle mute or explicitly set it using mpv's native mute property."""
    try:
        cur = bool(player.mpv_get("mute"))
    except Exception:
        cur = False
    target = (not cur) if req.set is None else bool(req.set)
    try:
        result = _control_result_or_raise(player.mpv_set_result("mute", target), action="mute")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"mute failed: {e}") from e
    return {"ok": True, "mute": target, **_control_ack_payload(result)}


@router.get("/playback/state")
def playback_state():
    """Lightweight playback state for overlay/browser polling."""
    return _playback_state_fast_snapshot()
