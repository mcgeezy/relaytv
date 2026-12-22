# SPDX-License-Identifier: GPL-3.0-only
import time
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID
from typing import Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .. import media_identity, player, playback_service, public_media, resolver, state, youtube_playlist
from ..debug import get_logger
from ._shared import (
    _annotate_upload_item as _shared_annotate_upload_item,
    _canonical_jellyfin_item_id as _shared_canonical_jellyfin_item_id,
    _canonical_jellyfin_url_key as _shared_canonical_jellyfin_url_key,
    _routes_seam,
    _smart_item_from_url as _shared_smart_item_from_url,
    _tv_locale_settings as _shared_tv_locale_settings,
)
from .overlay import (
    _push_overlay_toast as _overlay_push_overlay_toast,
    _push_queue_added_toast_async as _overlay_push_queue_added_toast_async,
)
from .realtime import _ui_event_push_queue as _realtime_ui_event_push_queue


router = APIRouter()
logger = get_logger("routes.queue")

# Hints a peer may send alongside the URL. Everything else about the item is
# rebuilt locally, so a peer can never inject resolved streams or headers.
#
# Text hints outrank a lightweight local title: queue-time item building defers
# metadata lookups and falls back to a URL-derived placeholder, while the
# sender already has the real title. Artwork and duration only fill gaps —
# preferring a peer's thumbnail would make our artwork depend on that device
# staying reachable.
PEER_TEXT_HINTS = ("title", "channel")
PEER_FILL_HINTS = ("thumbnail", "duration")


class EnqueueReq(BaseModel):
    url: str
    playlist_mode: Literal["auto", "video", "playlist"] = "auto"
    request_id: UUID | None = None


class PlaylistEnqueueReq(BaseModel):
    url: str
    request_id: UUID


class QueueImportItem(BaseModel):
    url: str
    title: str = ""
    thumbnail: str = ""
    channel: str = ""
    duration: float | None = Field(default=None, allow_inf_nan=False)
    provider: str = ""


class QueueImportSender(BaseModel):
    device_id: str = ""
    name: str = ""
    base_url: str = ""


class QueueImportReq(BaseModel):
    items: list[QueueImportItem] = []
    mode: str = "append"
    # ``from`` is a Python keyword, so the wire name arrives through an alias.
    from_device: QueueImportSender | None = Field(default=None, alias="from")

    model_config = {"populate_by_name": True}


class QueueHandoffReq(BaseModel):
    now_playing: QueueImportItem
    resume_pos: float | None = Field(default=None, allow_inf_nan=False)
    items: list[QueueImportItem] = []
    from_device: QueueImportSender | None = Field(default=None, alias="from")

    model_config = {"populate_by_name": True}


class QueueRemoveReq(BaseModel):
    # Index remains for companion/API compatibility. The browser sends the
    # stable id so a delayed action cannot slide onto a different item.
    index: int | None = None
    queue_id: str | None = None


class QueueMoveReq(BaseModel):
    from_index: int | None = None
    to_index: int | None = None
    queue_id: str | None = None
    to_queue_id: str | None = None


class HistoryPlayReq(BaseModel):
    # ``history_id`` is authoritative when present; ``index`` remains for
    # older clients that only know the position they rendered.
    index: int | None = None
    history_id: str | None = None


def _history_item_for_request(req: HistoryPlayReq) -> dict:
    """Resolve a history request to a copy of the stored item, under the lock.

    A supplied ``history_id`` never falls back to ``index``: if that entry was
    evicted or cleared since the client rendered it, the answer is 409 rather
    than acting on whatever now occupies the old position.
    """
    hid = str(req.history_id or "").strip()
    with state.HISTORY_LOCK:
        if hid:
            for entry in state.HISTORY:
                if isinstance(entry, dict) and str(entry.get("history_id") or "").strip() == hid:
                    return dict(entry)
            raise HTTPException(status_code=409, detail="history item no longer exists")
        if req.index is None:
            raise HTTPException(status_code=400, detail="history_id or index required")
        idx = int(req.index)
        if idx < 0 or idx >= len(state.HISTORY):
            raise HTTPException(status_code=400, detail="index out of range")
        return dict(state.HISTORY[idx])


def _smart_item_from_url(url: str, *, lightweight: bool = False) -> dict:
    build_item = _routes_seam("_smart_item_from_url", _shared_smart_item_from_url)
    if lightweight:
        return build_item(url, lightweight=True)
    return build_item(url)


def _push_queue_added_toast_async(item: object, fallback_label: str) -> None:
    _routes_seam("_push_queue_added_toast_async", _overlay_push_queue_added_toast_async)(
        item, fallback_label
    )


def _ui_event_push_queue(
    action: str,
    queue: list[object] | None = None,
    queue_length: int | None = None,
    source: str = "api",
) -> None:
    _routes_seam("_ui_event_push_queue", _realtime_ui_event_push_queue)(
        action, queue=queue, queue_length=queue_length, source=source
    )


def _play_now_from_history(payload: dict[str, object]) -> dict:
    from .playback import PlayNowReq, play_now as default_play_now

    play_now_fn = _routes_seam("play_now", default_play_now)
    return play_now_fn(PlayNowReq(**payload))


def _play_now_queue_item(item: dict[str, object], *, resume_pos: float | None) -> dict:
    from .playback import _play_now_item as default_play_now_item

    play_now_item_fn = _routes_seam("_play_now_item", default_play_now_item)
    url = str(item.get("url") or "").strip()
    return play_now_item_fn(
        item,
        request_url=url,
        preserve_current=True,
        reason="queue_play",
        title_hint=str(item.get("title") or "").strip() or None,
        resume_pos=resume_pos,
        raise_on_superseded=True,
    )


def _annotate_upload_item(item: object) -> object:
    return _routes_seam("_annotate_upload_item", _shared_annotate_upload_item)(item)


def _annotate_upload_items(items: list[object] | None) -> list[object]:
    return [_annotate_upload_item(item) for item in list(items or [])]


def _annotate_queue_item(item: object) -> object:
    public = _annotate_upload_item(item)
    queue_id = state.queue_item_id(item)
    if queue_id and isinstance(public, dict):
        public["queue_id"] = queue_id
    return public


def _annotate_queue_items(items: list[object] | None) -> list[object]:
    return [_annotate_queue_item(item) for item in list(items or [])]


def _queue_index_locked(index: int | None, queue_id: str | None, *, label: str = "index") -> int:
    """Resolve a stable queue id, falling back to an index for legacy callers."""
    wanted = str(queue_id or "").strip().lower()
    if wanted:
        for position, item in enumerate(state.QUEUE):
            if state.queue_item_id(item) == wanted:
                return position
        raise HTTPException(status_code=409, detail="queue changed; refresh and retry")
    if index is None:
        raise HTTPException(status_code=400, detail=f"{label} or queue_id is required")
    position = int(index)
    if position < 0 or position >= len(state.QUEUE):
        raise HTTPException(status_code=400, detail=f"{label} out of range")
    return position


@router.post("/enqueue")
@router.post("/queue/add")
@router.post("/api/queue/add")
@router.post("/v1/queue/add")
def enqueue(req: EnqueueReq):
    playlist = maybe_queue_playlist(req, action="append")
    if playlist is not None:
        return playlist
    try:
        item = _smart_item_from_url(req.url or "", lightweight=True)
    except TypeError:
        # Compatibility for tests/patches that mock _smart_item_from_url(url).
        item = _smart_item_from_url(req.url or "")
    qlen, queue_snapshot = playback_service.queue_item(item)
    try:
        _push_queue_added_toast_async(
            item, public_media.sanitize_embedded_urls(req.url or "").strip() or "item"
        )
    except Exception:
        pass
    _ui_event_push_queue("add", queue=queue_snapshot, queue_length=qlen, source="enqueue")
    return {
        "status": "queued",
        "item": _annotate_queue_item(item),
        "queue_length": qlen,
        "now_playing": _annotate_upload_item(state.NOW_PLAYING),
    }


def _tv_toast_t(key: str, *, count: int | float | None = None, **variables: object) -> str:
    from .. import i18n

    tv_locale_fn = _routes_seam("_tv_locale_settings", _shared_tv_locale_settings)
    return i18n.tv_t(key, settings_payload=tv_locale_fn(), count=count, **variables)


def _format_playlist_import_toast(job: dict) -> str:
    status = str(job.get("status") or "")
    if status == "completed":
        added = int(job.get("added") or 0)
        skipped = int(job.get("skipped") or 0)
        outcome = str(job.get("outcome") or "")
        if outcome == "playing":
            base = _tv_toast_t("tv.toast.playlist_playing_queued", count=added)
        elif outcome == "playback_failed":
            base = _tv_toast_t("tv.toast.playlist_imported_playback_failed", count=added)
        elif outcome == "superseded":
            base = _tv_toast_t("tv.toast.playlist_imported_superseded", count=added)
        else:
            base = _tv_toast_t("tv.toast.playlist_imported", count=added)
        if skipped > 0:
            return _tv_toast_t("tv.toast.playlist_skipped_suffix", count=skipped, message=base)
        return base

    detail = str(job.get("detail") or "").strip()
    if not detail or detail == "Playlist import failed; check the queue before trying again":
        return _tv_toast_t("tv.toast.playlist_import_failed")
    return detail


def _playlist_import_completed(job: dict, snapshot: list[dict]) -> None:
    if job["status"] == "completed":
        _ui_event_push_queue(
            "add", queue=snapshot, queue_length=job["queue_length"], source="youtube_playlist"
        )
    failed = job["status"] == "failed" or job.get("outcome") == "playback_failed"
    _push_overlay_toast(
        text=_format_playlist_import_toast(job),
        level="warn" if failed else "info",
        icon="share",
    )


def maybe_queue_playlist(req, *, action: str):
    url = youtube_playlist.shared_playlist_url(req.url, req.playlist_mode)
    if url is None:
        return None
    job = youtube_playlist.imports.submit(
        url, req.request_id.hex if req.request_id else None, _playlist_import_completed,
        action=action, use_resolver=getattr(req, "use_ytdlp", True),
        cec=getattr(req, "cec", False),
        preserve_current=(
            getattr(req, "preserve_current", True)
            and getattr(req, "preserve_to", "queue_front") == "queue_front"
            and getattr(req, "resume_current", True)
        ),
    )
    return JSONResponse(job, status_code=202)


@router.post("/queue/playlists", status_code=202)
def queue_playlist(req: PlaylistEnqueueReq):
    return youtube_playlist.imports.submit(req.url, req.request_id.hex, _playlist_import_completed)


@router.get("/queue/playlists/{job_id}")
def queue_playlist_status(job_id: UUID):
    return youtube_playlist.imports.get(job_id.hex)


@router.delete("/queue/playlists/{job_id}")
def queue_playlist_cancel(job_id: UUID):
    return youtube_playlist.imports.cancel(job_id.hex)


def _push_overlay_toast(**kwargs) -> None:
    _routes_seam("_push_overlay_toast", _overlay_push_overlay_toast)(**kwargs)


def _peer_hosted_media_item(url: str, entry: QueueImportItem) -> dict:
    """Build an item for media the sending device hosts itself.

    A peer's upload URL is upload-shaped (``/media/uploads/...``), so the normal
    item build would resolve it against *this* device's upload store and report
    it as expired. The file lives on the peer, so treat it as ordinary remote
    media streamed over HTTP from that device instead. The sender declares the
    provider, which is why no host matching is needed here.
    """
    item: dict[str, object] = {
        "url": url,
        # "other" is what provider_from_url returns for any plain remote media
        # URL, which is exactly what this is once the upload shape is ignored.
        "provider": "other",
        "title": entry.title or url,
        # Keeps upload annotation off this item on every later read.
        "peer_hosted": True,
    }
    if entry.channel:
        item["channel"] = entry.channel
    if entry.thumbnail:
        item["thumbnail"] = entry.thumbnail
    if entry.duration:
        item["duration"] = entry.duration
    return item


def _peer_display_item(url: str, entry: QueueImportItem) -> dict:
    """Build a queue item from the sender's metadata, without re-fetching it.

    Queue-time item building normally reaches out for a title and artwork. The
    sending device already did that work and shipped the result, so repeating it
    per item is pure latency — enough of it on a Pi (~2.5s each) to time out the
    sender while the import lands anyway. The *stream* is still resolved locally
    at play time, so nothing about the trust boundary changes.
    """
    item: dict[str, object] = {
        "url": url,
        "provider": str(entry.provider or "").strip().lower() or resolver.provider_from_url(url),
        "title": entry.title,
    }
    if entry.channel:
        item["channel"] = entry.channel
    if entry.thumbnail:
        item["thumbnail"] = entry.thumbnail
    if entry.duration:
        item["duration"] = entry.duration
    return item


def _peer_import_item(entry: QueueImportItem, sender: QueueImportSender | None) -> dict:
    """Rebuild a playable item from a peer's display-safe payload.

    The sender's item is a reference, not a recipe: only the URL and a few
    display hints cross the wire, and this device re-resolves the URL with its
    own provider configuration, cookies, and quality policy. That keeps a
    peer's expiring stream URLs and provider tokens out of our queue.
    """
    url = resolver.validate_user_url(entry.url or "")
    provider = str(entry.provider or "").strip().lower()
    if provider == "upload":
        item = _peer_hosted_media_item(url, entry)
    elif entry.title and provider != "jellyfin":
        # Jellyfin is the exception: its item build resolves server-specific ids
        # and stream parameters from *this* device's configuration.
        item = _peer_display_item(url, entry)
    else:
        item = _smart_item_from_url(url, lightweight=True)
    if not isinstance(item, dict):
        raise ValueError("item could not be built")
    placeholder_metadata = bool(item.get("_metadata_lightweight"))
    for key in PEER_TEXT_HINTS:
        hint = getattr(entry, key, None)
        if hint and (placeholder_metadata or not item.get(key)):
            item[key] = hint
    for key in PEER_FILL_HINTS:
        hint = getattr(entry, key, None)
        if hint and not item.get(key):
            item[key] = hint
    if sender is not None and (sender.device_id or sender.name):
        item["peer_origin"] = {
            "device_id": str(sender.device_id or ""),
            "name": str(sender.name or ""),
        }
    return item


def _push_peer_import_toast(sender_name: str, count: int) -> None:
    label = str(sender_name or "").strip() or _tv_toast_t("tv.toast.peer_unknown_device")
    try:
        _push_overlay_toast(
            text=_tv_toast_t("tv.toast.peer_sent", count=int(count), device=label),
            level="info",
            icon="share",
        )
    except Exception:
        pass


def _apply_peer_import(
    entries: list[QueueImportItem],
    *,
    mode: str,
    sender: QueueImportSender | None,
    announce: bool = True,
) -> dict:
    """Import peer items into the queue.

    ``announce`` is off for a handoff: that flow raises its own on-TV toast, and
    two notifications for one user action is noise.
    """
    results: list[dict] = []
    accepted_items: list[dict] = []
    for entry in entries:
        try:
            accepted_items.append(_peer_import_item(entry, sender))
            results.append({"url": entry.url, "title": entry.title, "accepted": True, "reason": ""})
        except HTTPException as exc:
            results.append(
                {
                    "url": entry.url,
                    "title": entry.title,
                    "accepted": False,
                    "reason": str(exc.detail or "rejected"),
                }
            )
        except Exception as exc:
            logger.warning("queue_import_item_failed error=%s", exc)
            results.append(
                {
                    "url": entry.url,
                    "title": entry.title,
                    "accepted": False,
                    "reason": "item could not be built",
                }
            )

    if mode == "replace":
        with state.QUEUE_LOCK:
            state.QUEUE.clear()
        state.persist_queue()

    qlen = 0
    queue_snapshot: list[object] = []
    if accepted_items:
        qlen, queue_snapshot = playback_service.queue_items(accepted_items)
    else:
        with state.QUEUE_LOCK:
            queue_snapshot = list(state.QUEUE)
            qlen = len(queue_snapshot)
        # queue_item() normally re-primes mpv's up-next; a replace that landed
        # nothing still changed the queue, so prime it here.
        try:
            player.prime_mpv_up_next_from_queue(force=True)
        except Exception:
            pass

    if accepted_items and announce:
        _push_peer_import_toast(str((sender.name if sender else "") or ""), len(accepted_items))
    _ui_event_push_queue(
        "replace" if mode == "replace" else "add",
        queue=queue_snapshot,
        queue_length=qlen,
        source="queue_import",
    )
    logger.info(
        "queue_import from=%s mode=%s received=%d accepted=%d",
        (sender.device_id if sender else "") or "unknown",
        mode,
        len(entries),
        len(accepted_items),
    )
    return {
        "status": "imported",
        "mode": mode,
        "received": len(entries),
        "accepted": len(accepted_items),
        "results": results,
        "queue_length": qlen,
        "queue": _annotate_queue_items(queue_snapshot),
        "now_playing": _annotate_upload_item(state.NOW_PLAYING),
    }


@router.post("/queue/import")
def queue_import(req: QueueImportReq):
    """Receive queue items from another RelayTV device.

    Per-item results are reported instead of failing the whole request: a peer
    can hold items this device cannot play (an unconfigured provider, a URL
    scheme we reject), and the sender needs to say so honestly rather than
    claim everything landed.
    """
    entries = list(req.items or [])
    if not entries:
        raise HTTPException(status_code=400, detail="no items to import")
    mode = str(req.mode or "append").strip().lower()
    if mode not in ("append", "replace"):
        raise HTTPException(status_code=400, detail="mode must be append or replace")
    return _apply_peer_import(entries, mode=mode, sender=req.from_device)


@router.post("/queue/handoff")
def queue_handoff(req: QueueHandoffReq):
    """Continue another device's playback here, taking its queue with it.

    The sending device stops only after this returns, so a handoff that fails
    mid-flight leaves the user watching what they were already watching. What
    was playing here is preserved to the front of the queue rather than
    discarded, so a handoff never destroys the receiver's own session.
    """
    sender = req.from_device
    try:
        item = _peer_import_item(req.now_playing, sender)
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("queue_handoff_item_failed error=%s", exc)
        raise HTTPException(status_code=400, detail="item could not be built") from exc

    # Take over playback before importing the queue. If this device cannot
    # start playing, the error propagates and the sender keeps both playback and
    # its queue — importing first would leave the items stranded here as well.
    played = _play_now_from_history(
        {
            "url": str(item.get("url") or ""),
            "preserve_current": True,
            "preserve_to": "queue_front",
            "resume_current": True,
            "reason": "peer_handoff",
            "title": str(item.get("title") or "").strip() or None,
            "thumbnail": str(item.get("thumbnail") or "").strip() or None,
            "resume_pos": req.resume_pos,
        }
    )
    playing = bool(isinstance(played, dict) and played.get("status") not in ("error", "failed"))

    imported = None
    if req.items:
        imported = _apply_peer_import(list(req.items), mode="append", sender=sender, announce=False)
    if playing:
        label = (
            str((sender.name if sender else "") or "").strip()
            or _tv_toast_t("tv.toast.peer_unknown_device")
        )
        try:
            _push_overlay_toast(
                text=_tv_toast_t("tv.toast.peer_continuing", device=label),
                level="info",
                icon="share",
            )
        except Exception:
            pass
    with state.QUEUE_LOCK:
        queue_snapshot = list(state.QUEUE)
    logger.info(
        "queue_handoff from=%s resume_pos=%s items=%d playing=%s",
        (sender.device_id if sender else "") or "unknown",
        "none" if req.resume_pos is None else f"{float(req.resume_pos):.1f}",
        len(list(req.items or [])),
        playing,
    )
    return {
        "status": "handed_off",
        "playing": playing,
        "now_playing": _annotate_upload_item(state.NOW_PLAYING),
        "accepted": int((imported or {}).get("accepted") or 0),
        "results": list((imported or {}).get("results") or []),
        "queue_length": len(queue_snapshot),
        "queue": _annotate_queue_items(queue_snapshot),
    }


@router.post("/clear")
def clear():
    youtube_playlist.imports.clear_queue()
    queue_snapshot: list[object] = []
    state.persist_queue()
    try:
        player.prime_mpv_up_next_from_queue(force=True)
    except Exception:
        pass
    _ui_event_push_queue("clear", queue=queue_snapshot, queue_length=0, source="clear")
    return {"status": "cleared"}


@router.get("/queue")
def queue():
    with state.QUEUE_LOCK:
        state.ensure_queue_item_ids(state.QUEUE)
        q = list(state.QUEUE)
    return {
        "now_playing": _annotate_upload_item(state.NOW_PLAYING),
        "queue": _annotate_queue_items(q),
        "queue_length": len(q),
    }


@router.get("/history")
def history():
    with state.HISTORY_LOCK:
        h = list(state.HISTORY)
    return {
        "history": _annotate_upload_items(h),
        "history_length": len(h),
        "limit": state.HISTORY_LIMIT,
    }


@router.post("/history/clear")
def history_clear():
    with state.HISTORY_LOCK:
        state.HISTORY.clear()
    state.persist_history()
    try:
        player.prune_history_progress_tracking()
    except Exception:
        pass
    return {"status": "cleared"}


@router.post("/history/requeue")
def history_requeue(req: HistoryPlayReq):
    """Queue an item from history by index using the server-stored URL.

    Public history payloads carry display-safe URLs with credentials
    stripped, so clients requeue by index and the server rebuilds the
    item from its unredacted copy.
    """
    it = _history_item_for_request(req)
    url = it.get("url")
    if not isinstance(url, str) or not url.strip():
        raise HTTPException(status_code=400, detail="history item missing url")

    item = _smart_item_from_url(url.strip(), lightweight=True)
    if isinstance(item, dict):
        for key in ("title", "thumbnail", "thumbnail_local", "history_id"):
            val = it.get(key)
            if val and not item.get(key):
                item[key] = val
    qlen, queue_snapshot = playback_service.queue_item(item)
    try:
        _push_queue_added_toast_async(
            item,
            public_media.sanitize_embedded_urls(str(it.get("title") or url or "item")).strip()
            or "item",
        )
    except Exception:
        pass
    _ui_event_push_queue("add", queue=queue_snapshot, queue_length=qlen, source="history_requeue")
    return {
        "status": "queued",
        "item": _annotate_upload_item(item),
        "queue_length": qlen,
        "now_playing": _annotate_upload_item(state.NOW_PLAYING),
    }


@router.post("/history/play")
def history_play(req: HistoryPlayReq):
    """Play an item from history by index while preserving current playback."""
    it = _history_item_for_request(req)
    url = it.get("url")
    if not isinstance(url, str) or not url.strip():
        raise HTTPException(status_code=400, detail="history item missing url")

    resume_pos = None
    try:
        raw_resume = it.get("resume_pos")
        resume_pos = float(raw_resume) if raw_resume is not None else None
    except Exception:
        resume_pos = None
    try:
        resolved_at = float(it.get("_resolved_at")) if it.get("_resolved_at") is not None else None
    except Exception:
        resolved_at = None
    return _play_now_from_history(
        {
            "url": url.strip(),
            "preserve_current": True,
            "reason": "history",
            "title": str(it.get("title") or "").strip() or None,
            "thumbnail": str(it.get("thumbnail") or "").strip() or None,
            "thumbnail_local": str(it.get("thumbnail_local") or "").strip() or None,
            "channel": str(it.get("channel") or "").strip() or None,
            "resume_pos": resume_pos,
            "history_id": str(it.get("history_id") or "").strip() or None,
            "resolved_source_url": str(it.get("_resolved_source_url") or "").strip() or None,
            "resolved_stream": str(it.get("_resolved_stream") or "").strip() or None,
            "resolved_audio": str(it.get("_resolved_audio") or "").strip() or None,
            "resolved_at": resolved_at,
        }
    )


@router.post("/queue/remove")
def queue_remove(req: QueueRemoveReq):
    with state.QUEUE_LOCK:
        state.ensure_queue_item_ids(state.QUEUE)
        idx = _queue_index_locked(req.index, req.queue_id)
        removed = state.QUEUE.pop(idx)
        snapshot = {"queue": list(state.QUEUE), "saved_at": int(time.time())}

    try:
        state.persist_queue_payload(snapshot)
    except Exception as e:
        logger.warning("queue_persist_failed route=queue_remove error=%s", e)
    try:
        player.prime_mpv_up_next_from_queue(force=True)
    except Exception:
        pass
    _ui_event_push_queue(
        "remove",
        queue=snapshot["queue"],
        queue_length=len(snapshot["queue"]),
        source="queue_remove",
    )

    return {
        "status": "removed",
        "removed": _annotate_upload_item(removed),
        "queue": _annotate_queue_items(snapshot["queue"]),
        "queue_length": len(snapshot["queue"]),
    }


@router.post("/queue/play")
def queue_play(req: QueueRemoveReq):
    """Play a queued item immediately by stable id or legacy index.

    Like ``history_play``, the index refers to the server's unredacted copy:
    public queue payloads carry display-safe URLs, so a client cannot simply
    repost what it rendered. The item leaves the queue only for a play the
    server accepts — a failed play restores it at its original position,
    matching the rollback pattern of ``advance_queue_playback``.
    """
    with state.QUEUE_LOCK:
        state.ensure_queue_item_ids(state.QUEUE)
        idx = _queue_index_locked(req.index, req.queue_id)
        item = state.QUEUE.pop(idx)
        dequeued_revision = state.queue_revision()
        snapshot = {"queue": list(state.QUEUE), "saved_at": int(time.time())}
    try:
        state.persist_queue_payload(snapshot)
    except Exception as e:
        logger.warning("queue_persist_failed route=queue_play error=%s", e)

    def _restore(*, owned_mutations: int = 0) -> list[object] | None:
        with state.QUEUE_LOCK:
            if state.queue_revision() != (dequeued_revision + owned_mutations):
                logger.info(
                    "queue_play_restore_skipped reason=queue_changed queue_id=%s",
                    state.queue_item_id(item),
                )
                return None
            state.QUEUE.insert(min(idx, len(state.QUEUE)), item)
            rollback = {"queue": list(state.QUEUE), "saved_at": int(time.time())}
        try:
            state.persist_queue_payload(rollback)
        except Exception as e:
            logger.warning("queue_persist_failed route=queue_play_restore error=%s", e)
        return list(rollback["queue"])

    if not isinstance(item, dict):
        _restore()
        raise HTTPException(status_code=400, detail="queue item is not playable")
    url = item.get("url")
    if not isinstance(url, str) or not url.strip():
        _restore()
        raise HTTPException(status_code=400, detail="queue item missing url")

    resume_pos = None
    try:
        raw_resume = item.get("resume_pos")
        resume_pos = float(raw_resume) if raw_resume is not None else None
    except Exception:
        resume_pos = None
    play_scope = state.queue_mutation_scope()
    try:
        playable_item = dict(item)
        playable_item.pop(state.QUEUE_ITEM_ID_KEY, None)
        with play_scope:
            result = _play_now_queue_item(playable_item, resume_pos=resume_pos)
    except Exception as exc:
        restored = _restore(owned_mutations=play_scope.mutations)
        if restored is not None:
            _ui_event_push_queue(
                "add", queue=restored, queue_length=len(restored), source="queue_play_restore"
            )
        if isinstance(exc, player.PlaybackSupersededError):
            raise HTTPException(
                status_code=409, detail="playback superseded by a newer action"
            ) from exc
        raise

    try:
        player.prime_mpv_up_next_from_queue(force=True)
    except Exception:
        pass
    with state.QUEUE_LOCK:
        queue_snapshot = list(state.QUEUE)
    # play_now only pushes its queue event when something was preserved or the
    # queue is non-empty; the pop must be announced either way.
    _ui_event_push_queue(
        "remove", queue=queue_snapshot, queue_length=len(queue_snapshot), source="queue_play"
    )
    if isinstance(result, dict):
        return {
            **result,
            "queue": _annotate_queue_items(queue_snapshot),
            "queue_length": len(queue_snapshot),
        }
    return {
        "status": "playing",
        "queue": _annotate_queue_items(queue_snapshot),
        "queue_length": len(queue_snapshot),
    }


def _jellyfin_dedupe_scope(item: dict, url: str) -> tuple[str, str]:
    """Return (normalized server identity, media source id) for dedupe keys."""
    server = str(item.get("browse_server_id") or "").strip().lower()
    media_source = str(item.get("jellyfin_media_source_id") or "").strip().lower()
    parsed = None
    try:
        parsed = media_identity.parse_jellyfin_sentinel_url(url)
    except Exception:
        parsed = None
    if parsed:
        server = server or str(parsed.get("server_id") or "").strip().lower()
        media_source = media_source or str(parsed.get("media_source_id") or "").strip().lower()
    elif url:
        try:
            parts = urlsplit(url)
            if not server:
                server = (parts.netloc.rpartition("@")[2] or "").lower()
            if not media_source:
                q = dict(parse_qsl(parts.query, keep_blank_values=True))
                media_source = str(q.get("mediaSourceId") or q.get("MediaSourceId") or "").strip().lower()
        except Exception:
            pass
    return server, media_source


def _queue_item_dedupe_key(item: object) -> tuple[str, str]:
    if not isinstance(item, dict):
        return ("raw", str(item))
    provider = str(item.get("provider") or "").strip().lower()
    url = str(item.get("url") or "").strip()
    if provider == "jellyfin":
        iid = _routes_seam(
            "_canonical_jellyfin_item_id", _shared_canonical_jellyfin_item_id
        )(item.get("jellyfin_item_id"))
        server, media_source = _jellyfin_dedupe_scope(item, url)
        if iid:
            # Raw Jellyfin ids are only unique within one server, and distinct
            # media sources are distinct playable versions: keep both apart.
            return ("jellyfin_id", f"{server}|{iid}|{media_source}")
        ukey = _routes_seam(
            "_canonical_jellyfin_url_key", _shared_canonical_jellyfin_url_key
        )(url)
        if ukey:
            return ("jellyfin_url", f"{server}|{ukey}")
    if url:
        return ("url", url)
    title = str(item.get("title") or "").strip()
    return ("title", f"{provider}|{title}")


@router.post("/queue/dedupe")
def queue_dedupe():
    with state.QUEUE_LOCK:
        state.ensure_queue_item_ids(state.QUEUE)
        original = list(state.QUEUE)
        seen: set[tuple[str, str]] = set()
        deduped: list[object] = []
        removed = 0
        for entry in original:
            key = _queue_item_dedupe_key(entry)
            if key in seen:
                removed += 1
                continue
            seen.add(key)
            deduped.append(entry)
        changed = len(deduped) != len(original)
        if changed:
            state.QUEUE[:] = deduped
            state.ensure_queue_item_ids(state.QUEUE)
        queue_snapshot = list(state.QUEUE)
        if changed:
            snapshot = {"queue": list(queue_snapshot), "saved_at": int(time.time())}
    if changed:
        try:
            state.persist_queue_payload(snapshot)
        except Exception as e:
            logger.warning("queue_persist_failed route=queue_dedupe error=%s", e)
    try:
        player.prime_mpv_up_next_from_queue(force=True)
    except Exception:
        pass
    if changed:
        _ui_event_push_queue(
            "dedupe", queue=queue_snapshot, queue_length=len(queue_snapshot), source="queue_dedupe"
        )
    return {
        "status": "deduped",
        "changed": changed,
        "removed_count": removed,
        "queue_length": len(queue_snapshot),
        "queue": _annotate_queue_items(queue_snapshot),
    }


@router.post("/queue/move")
def queue_move(req: QueueMoveReq):
    with state.QUEUE_LOCK:
        state.ensure_queue_item_ids(state.QUEUE)
        n = len(state.QUEUE)
        if n == 0:
            raise HTTPException(status_code=400, detail="queue is empty")
        frm = _queue_index_locked(req.from_index, req.queue_id, label="from_index")
        to = _queue_index_locked(req.to_index, req.to_queue_id, label="to_index")
        item = state.QUEUE.pop(frm)
        state.QUEUE.insert(to, item)
        snapshot = {"queue": list(state.QUEUE), "saved_at": int(time.time())}

    try:
        state.persist_queue_payload(snapshot)
    except Exception as e:
        logger.warning("queue_persist_failed route=queue_move error=%s", e)
    try:
        player.prime_mpv_up_next_from_queue(force=True)
    except Exception:
        pass
    _ui_event_push_queue(
        "move", queue=snapshot["queue"], queue_length=len(snapshot["queue"]), source="queue_move"
    )

    return {
        "status": "moved",
        "queue": _annotate_queue_items(snapshot["queue"]),
        "queue_length": len(snapshot["queue"]),
    }
